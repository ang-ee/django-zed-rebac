"""An external oracle. No Django or rebac code participates in its answers."""

from itertools import batched
from uuid import uuid4

from authzed.api import v1
from authzed.api.v1.permission_service_pb2 import LOOKUP_PERMISSIONSHIP_HAS_PERMISSION
from google.protobuf.timestamp_pb2 import Timestamp

from spec.scenarios.data import Scenario, Subject
from spec.surfaces.audience import Audience

# One pin for the external fixture and future CI provisioning. The caller owns
# the running server; this suite never starts/stops a container or substitutes an oracle.
SPICEDB_IMAGE = (
    "authzed/spicedb:v1.57.1@"
    "sha256:9ea6df2d3cca23ed63aa7205639cf6babaaf1dc9a264ffb1f50c6455658fd6ba"
)
RPC_TIMEOUT = 10


def object_ref(type_: str, id_: str):
    return v1.ObjectReference(object_type=type_, object_id=id_)


def subject_ref(subject: Subject):
    return v1.SubjectReference(
        object=object_ref(subject.type, subject.id), optional_relation=subject.relation
    )


def expiration(instant):
    if instant is None:
        return None
    value = Timestamp()
    value.FromDatetime(instant)
    return value


class SpiceDB:
    def __init__(self, channel):
        self.check_answers = {}
        self.schema = v1.SchemaServiceStub(channel)
        self.permissions = v1.PermissionsServiceStub(channel)
        # serve-testing isolates every bearer token, including shrink invocations.
        self.rpc = {
            "metadata": (("authorization", f"Bearer spec-{uuid4().hex}"),),
            "timeout": RPC_TIMEOUT,
        }

    def materialize(self, scenario: Scenario) -> None:
        self.schema.WriteSchema(v1.WriteSchemaRequest(schema=scenario.zed), **self.rpc)
        self.write((*scenario.facts, *scenario.projected_facts), operation="CREATE")

    def write(self, facts, *, operation="TOUCH"):
        """Apply the same committed mutation as the library, then observe afresh."""
        self.check_answers.clear()
        for batch in batched(facts, 1000, strict=False):
            self.permissions.WriteRelationships(
                v1.WriteRelationshipsRequest(
                    updates=[
                        v1.RelationshipUpdate(
                            operation=getattr(v1.RelationshipUpdate, f"OPERATION_{operation}"),
                            relationship=v1.Relationship(
                                resource=object_ref(fact.type, fact.id),
                                relation=fact.relation,
                                subject=subject_ref(fact.subject),
                                optional_caveat=(
                                    v1.ContextualizedCaveat(
                                        caveat_name=fact.caveat, context=dict(fact.context)
                                    )
                                    if fact.caveat
                                    else None
                                ),
                                optional_expires_at=expiration(fact.expires_at),
                            ),
                        )
                        for fact in batch
                    ]
                ),
                **self.rpc,
            )

    def bulk(self, questions):
        """Normalize the public CheckBulkPermissions RPC, preserving input order."""
        requests = [
            v1.CheckBulkPermissionsRequestItem(
                subject=subject_ref(actor),
                permission=permission,
                resource=object_ref(type_, id_),
                # SpiceDB omits empty Structs in the echoed request pairs.
                context=context or None,
            )
            for actor, permission, type_, id_, context in questions
        ]
        response = self.permissions.CheckBulkPermissions(
            v1.CheckBulkPermissionsRequest(
                consistency=v1.Consistency(fully_consistent=True), items=requests
            ),
            **self.rpc,
        )
        results = {}
        assert len(response.pairs) == len(requests)
        for pair in response.pairs:
            assert not pair.HasField("error"), pair.error
            results[pair.request.SerializeToString(deterministic=True)] = (
                v1.CheckPermissionResponse.Permissionship.Name(
                    pair.item.permissionship
                ).removeprefix("PERMISSIONSHIP_"),
                tuple(sorted(pair.item.partial_caveat_info.missing_required_context)),
            )
        return [results[request.SerializeToString(deterministic=True)] for request in requests]

    def check(self, actor: Subject, permission: str, resource_type: str, resource_id: str) -> bool:
        # The scenario is immutable after materialization. This shares only RPC
        # results between liveness probes and observations, never policy logic.
        key = (actor, permission, resource_type, resource_id)
        if key in self.check_answers:
            return self.check_answers[key]
        result, missing = self.decision(actor, permission, resource_type, resource_id)
        assert result != "CONDITIONAL_PERMISSION", missing
        answer = result == "HAS_PERMISSION"
        self.check_answers[key] = answer
        return answer

    def decision(self, actor, permission, resource_type, resource_id, context=None):
        response = self.permissions.CheckPermission(
            v1.CheckPermissionRequest(
                consistency=v1.Consistency(fully_consistent=True),
                subject=subject_ref(actor),
                permission=permission,
                resource=object_ref(resource_type, resource_id),
                context=context,
            ),
            **self.rpc,
        )
        return (
            v1.CheckPermissionResponse.Permissionship.Name(response.permissionship).removeprefix(
                "PERMISSIONSHIP_"
            ),
            tuple(sorted(response.partial_caveat_info.missing_required_context)),
        )

    def resources(
        self, actor: Subject, permission: str, resource_type: str, context=None
    ) -> set[str]:
        responses = self.permissions.LookupResources(
            v1.LookupResourcesRequest(
                consistency=v1.Consistency(fully_consistent=True),
                subject=subject_ref(actor),
                permission=permission,
                resource_object_type=resource_type,
                context=context,
            ),
            **self.rpc,
        )
        ids = set()
        for response in responses:
            if response.permissionship == LOOKUP_PERMISSIONSHIP_HAS_PERMISSION:
                ids.add(response.resource_object_id)
        return ids

    def subjects(
        self,
        permission: str,
        resource_type: str,
        resource_id: str,
        subject_type: str,
        subject_relation: str = "",
        context=None,
    ):
        """Preserve wildcard classes and their exclusions in the symbolic answer."""
        responses = self.permissions.LookupSubjects(
            v1.LookupSubjectsRequest(
                consistency=v1.Consistency(fully_consistent=True),
                resource=object_ref(resource_type, resource_id),
                permission=permission,
                subject_object_type=subject_type,
                optional_subject_relation=subject_relation,
                context=context,
                wildcard_option=v1.LookupSubjectsRequest.WILDCARD_OPTION_INCLUDE_WILDCARDS,
            ),
            **self.rpc,
        )
        concrete, wildcard_exclusions, wildcards = set(), set(), set()
        for response in responses:
            if response.subject.permissionship != LOOKUP_PERMISSIONSHIP_HAS_PERMISSION:
                continue
            id_ = response.subject.subject_object_id
            if id_ == "*":
                wildcards.add(subject_type)
                for excluded in response.excluded_subjects:
                    wildcard_exclusions.add(
                        Subject(subject_type, excluded.subject_object_id, subject_relation)
                    )
            else:
                assert not response.excluded_subjects, response
                concrete.add(Subject(subject_type, id_, subject_relation))
        return Audience(
            frozenset(concrete), frozenset(wildcard_exclusions), frozenset(wildcards)
        ).normalized()


class BuiltinSpiceDB(SpiceDB):
    """Translate only the documented built-in shape, then make ordinary RPCs."""

    def materialize(self, scenario):
        from spec.scenarios.builtins import translated

        super().materialize(translated(scenario))

    @staticmethod
    def actor(actor):
        from spec.scenarios.builtins import ANONYMOUS, SPICE_ANONYMOUS

        assert not actor.relation
        return SPICE_ANONYMOUS if actor == ANONYMOUS else actor

    def check(self, actor, permission, resource_type, resource_id):
        return super().check(self.actor(actor), permission, resource_type, resource_id)

    def resources(self, actor, permission, resource_type):
        return super().resources(self.actor(actor), permission, resource_type)

    def subjects(self, permission, resource_type, resource_id, subject_type, subject_relation=""):
        from spec.scenarios.builtins import ANONYMOUS, SPICE_ANONYMOUS

        answer = super().subjects(
            permission, resource_type, resource_id, subject_type, subject_relation
        )
        return Audience(
            frozenset(
                ANONYMOUS if subject == SPICE_ANONYMOUS else subject for subject in answer.members
            ),
            frozenset(
                ANONYMOUS if subject == SPICE_ANONYMOUS else subject
                for subject in answer.exclusions
            ),
            answer.wildcards,
        ).normalized()
