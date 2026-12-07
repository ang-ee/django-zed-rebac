"""Answers and audit identities preserved by the registry cost corrections."""

import pytest

from rebac import ObjectRef, RelationshipTuple, SubjectRef, write_relationships
from rebac.models import PermissionAuditEvent, active_relationship_model
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.security import security_world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.spicedb
@pytest.mark.contract("SEM.direct-relation", "WRITE.registry-wire-names")
def test_complete_identity_reads_keep_missing_and_mismatched_pairs_closed(oracle_channel):
    scenario = world(
        """
        definition spec/person {}
        definition spec/doc {
            relation reader: spec/person
            permission read = reader
        }
        """,
        [
            edge("spec/doc:1#reader@spec/person:alice"),
            edge("spec/doc:2#reader@spec/person:bob"),
        ],
        [Row("spec/doc", "1"), Row("spec/doc", "2")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for person, resource, allowed in (
            ("alice", "1", True),
            ("alice", "999", False),
            ("missing", "1", False),
            ("bob", "1", False),
            ("alice", "2", False),
            ("bob", "2", True),
        ):
            actor = subject(f"spec/person:{person}")
            expected = ("HAS_PERMISSION" if allowed else "NO_PERMISSION", ())
            assert (
                library.decision(actor, "read", "spec/doc", resource)
                == oracle.decision(actor, "read", "spec/doc", resource)
                == expected
            )
        for person, expected in (("alice", {"1"}), ("bob", {"2"}), ("missing", set())):
            actor = subject(f"spec/person:{person}")
            assert (
                library.resources(actor, "read", "spec/doc")
                == oracle.resources(actor, "read", "spec/doc")
                == expected
            )


@pytest.mark.spicedb
@pytest.mark.contract(
    "SEM.nested-groups", "SEM.caveat-through-hops", "SEM.caveat-missing-conditional"
)
def test_single_relation_closures_keep_other_types_and_relations_out(oracle_channel):
    scenario = world(
        """
        caveat flag(on bool) { on }
        definition auth/user {}
        definition spec/group {
            relation member: auth/user with flag | spec/group#member
            relation other: auth/user | spec/group#other
        }
        definition spec/team {
            relation member: auth/user | spec/team#member
        }
        definition spec/doc {
            relation reader: spec/group#member | spec/group#other | spec/team#member
            permission read = reader
        }
        """,
        [
            edge("spec/group:leaf#member@auth/user:1", caveat="flag"),
            edge("spec/group:root#member@spec/group:leaf#member"),
            edge("spec/group:leaf#other@auth/user:2"),
            edge("spec/group:root#other@spec/group:leaf#other"),
            edge("spec/team:leaf#member@auth/user:2"),
            edge("spec/team:root#member@spec/team:leaf#member"),
            edge("spec/doc:1#reader@spec/group:root#member"),
            edge("spec/doc:2#reader@spec/group:root#other"),
            edge("spec/doc:3#reader@spec/team:root#member"),
        ],
        [Row("spec/doc", str(i)) for i in range(1, 4)],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for actor_id in ("1", "2"):
            actor = subject(f"auth/user:{actor_id}")
            for context in (None, {"on": True}, {"on": False}):
                for doc_id in ("1", "2", "3"):
                    expected = ("NO_PERMISSION", ())
                    if actor_id == "1" and doc_id == "1":
                        expected = (
                            ("CONDITIONAL_PERMISSION", ("on",))
                            if context is None
                            else ("HAS_PERMISSION" if context["on"] else "NO_PERMISSION", ())
                        )
                    elif actor_id == "2" and doc_id != "1":
                        expected = ("HAS_PERMISSION", ())
                    assert (
                        library.decision(actor, "read", "spec/doc", doc_id, context)
                        == oracle.decision(actor, "read", "spec/doc", doc_id, context)
                        == expected
                    )
            assert library.resources(actor, "read", "spec/doc") == (
                set() if actor_id == "1" else {"2", "3"}
            )


@pytest.mark.contract("WRITE.duplicate-write", "AUDIT.tier3-mutation")
def test_batch_snapshots_match_whole_identities():
    zed = """
        caveat flag(on bool) { on }
        definition spec/person {}
        definition spec/group {
            relation member: spec/person
            relation other: spec/person
        }
        definition spec/doc {
            relation viewer: spec/person with flag | spec/group#member with flag | spec/group#other with flag
            relation editor: spec/person with flag
        }
        definition spec/item { relation viewer: spec/person with flag }
    """
    identities = [
        ("spec/doc", "1", "viewer", "spec/person", "1", ""),
        ("spec/doc", "1", "viewer", "spec/person", "2", ""),
        ("spec/doc", "2", "viewer", "spec/person", "1", ""),
        ("spec/doc", "2", "viewer", "spec/person", "2", ""),
        ("spec/doc", "1", "editor", "spec/person", "1", ""),
        ("spec/doc", "1", "viewer", "spec/group", "1", "member"),
        ("spec/doc", "1", "viewer", "spec/group", "1", "other"),
        ("spec/item", "1", "viewer", "spec/person", "1", ""),
    ]

    def tuples(indices, on):
        return [
            RelationshipTuple(
                ObjectRef(type_, id_),
                relation,
                SubjectRef.of(subject_type, subject_id, qualifier),
                caveat_name="flag",
                caveat_context={"on": on},
            )
            for index in indices
            for type_, id_, relation, subject_type, subject_id, qualifier in [identities[index]]
        ]

    with security_world(zed):
        write_relationships(tuples(range(len(identities)), True))
        selected = [0, 1, 3, 5]
        writes = tuples(selected, False)
        write_relationships(reversed(writes))
        assert active_relationship_model().objects.count() == len(identities)
        assert active_relationship_model().objects.filter(caveat_context={"on": False}).count() == 4
        events = PermissionAuditEvent.objects.filter(kind="rel.grant", before__isnull=False)
        assert set(events.values_list("target_repr", flat=True)) == {str(tup) for tup in writes}
        assert events.count() == len(selected)
        for event in events:
            assert event.before == {
                "caveat_name": "flag",
                "caveat_context": {"on": True},
                "expires_at": None,
            }
            assert event.after == {
                "caveat_name": "flag",
                "caveat_context": {"on": False},
                "expires_at": None,
            }


@pytest.mark.contract("WRITE.registry-wire-names")
def test_wire_filter_missing_endpoint_negation_and_expression_namespace():
    from django.db.models import F, Q

    zed = """
        definition spec/person {}
        definition spec/doc { relation viewer: spec/person }
    """
    with security_world(zed):
        write_relationships(
            [
                RelationshipTuple(
                    ObjectRef("spec/doc", "1"), "viewer", SubjectRef.of("spec/person", person)
                )
                for person in ("viewer", "other")
            ]
        )
        rows = active_relationship_model().objects
        missing = Q(subject_type="spec/person", subject_id="missing")
        assert rows.filter(missing).count() == 0
        assert rows.filter(~missing).count() == 2
        assert rows.exclude(subject_type="spec/person", subject_id="missing").count() == 2
        assert rows.exclude(subject_type="spec/person", subject_id="viewer").count() == 1
        assert rows.filter(missing | Q(subject_id="viewer")).count() == 1
        assert rows.filter(subject_type="spec/person", subject_id=F("relation")).count() == 1
