"""Writes during a request/emission: library invalidation and the staleness bound."""

import pytest
from django.apps import apps
from django.db.migrations.state import ProjectState

from rebac import (
    ObjectRef,
    RelationshipTuple,
    backend,
    current_evaluator,
    write_relationships,
)
from rebac.models import active_relationship_model
from spec.app.models import Doc
from spec.scenarios.data import Row, Subject
from spec.scenarios.library import materialize
from spec.scenarios.review import FLAG, edge, world
from spec.scenarios.surfaces import ReadWorld
from spec.surfaces import library
from spec.surfaces.all_reads import observe_all, ref
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.contract(
        "CONS.evaluator-library-write-invalidates", "CONS.scope-narrow-after-writes"
    ),
]

SCHEMA = (
    FLAG
    + """
definition auth/user {}
definition spec/folder {
    relation viewer: auth/user
    permission read = viewer
}
definition spec/doc {
    relation viewer: auth/user
    relation blocked: auth/user
    relation keeper: auth/user | auth/user with flag
    relation folder: spec/folder
    relation global: spec/folder // rebac:const=1
    permission read = ((viewer + global->read) - blocked)
    permission create = ((viewer + global->read) - blocked)
    permission read__label = keeper
}
"""
)


def tuple_(fact):
    return RelationshipTuple(
        ObjectRef(fact.type, fact.id),
        fact.relation,
        ref(fact.subject),
        caveat_name=fact.caveat,
        caveat_context=dict(fact.context),
    )


def consistency_world():
    candidate = (edge("spec/doc:999#viewer@auth/user:2"), edge("spec/doc:999#folder@spec/folder:1"))
    scenario = world(
        SCHEMA,
        [
            edge("spec/folder:1#viewer@auth/user:1"),
            edge("spec/doc:1#viewer@auth/user:1"),
            edge("spec/doc:1#keeper@auth/user:1"),
            edge("spec/doc:2#keeper@auth/user:2"),
            edge("spec/doc:8#keeper@auth/user:2"),
            *candidate,
        ],
        [
            Row("spec/folder", "1"),
            Row("spec/folder", "2"),
            *(Row("spec/doc", id_, folder="1") for id_ in ("1", "2", "999")),
        ],
        projected=[edge(f"spec/doc:{id_}#global@spec/folder:1") for id_ in ("1", "2", "8", "999")],
    )
    return ReadWorld(scenario, candidate)


@pytest.mark.slow
def test_all_reads_after_library_writes(oracle_channel):
    read_world = consistency_world()
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(read_world.scenario)
    differences = []
    with materialize(read_world.scenario):
        with library.observation_scope():
            differences.extend(observe_all(read_world, oracle))
            changes = [
                ("DELETE", edge("spec/folder:1#viewer@auth/user:1")),
                ("TOUCH", edge("spec/folder:1#viewer@auth/user:2")),
                ("TOUCH", edge("spec/doc:1#keeper@auth/user:1", caveat="flag")),
            ]
            for operation, fact in changes:
                if operation == "DELETE":
                    backend().delete_relationship(tuple_(fact))
                else:
                    write_relationships([tuple_(fact)])
                oracle.write([fact], operation=operation)
                differences.extend(
                    f"after {operation} {fact.wire()}: {difference}"
                    for difference in observe_all(read_world, oracle, after_write=True)
                )
        # End of one request or subscription emission, not process restart.
        with library.observation_scope():
            differences.extend(
                f"fresh scope: {difference}" for difference in observe_all(read_world, oracle)
            )
    assert not differences, "\n".join(differences) + "\n" + read_world.describe()


@pytest.mark.contract(
    "CONS.evaluator-out-of-band-stale",
    "CONS.evaluator-invalidate",
    "CONS.evaluator-explicit-consistency",
)
@pytest.mark.parametrize("boundary", ["invalidate", "scope-exit"])
@pytest.mark.parametrize("mutation", ["grant", "revoke"])
def test_out_of_band_write_is_stale_at_most_one_scope(oracle_channel, boundary, mutation, request):
    from rebac import Consistency

    read_world = consistency_world()
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(read_world.scenario)
    actor = Subject("auth/user", "1")
    fact = edge("spec/doc:1#keeper@auth/user:1")
    with materialize(read_world.scenario):
        # Historical Django models are the public migration API. Their writes
        # have no runtime library hooks, like a migration/another process. No
        # raw SQL, engine patch or internal cache access simulates the write.
        model = active_relationship_model()
        stored = model.objects.get(
            resource_type="spec/doc",
            resource_id="1",
            relation="keeper",
            subject_type="auth/user",
            subject_id="1",
        )
        historical = ProjectState.from_apps(apps).apps.get_model(
            model._meta.app_label, model._meta.model_name
        )
        values = {
            field.attname: getattr(stored, field.attname) for field in model._meta.concrete_fields
        }
        if mutation == "grant":
            backend().delete_relationship(tuple_(fact))
            oracle.write([fact], operation="DELETE")
        before = mutation == "revoke"
        after = not before

        def final_answers():
            answer = library.decision(actor, "read__label", "spec/doc", "1")[0] == "HAS_PERMISSION"
            field = Doc.objects.with_actor(ref(actor)).on_field_deny("redact").get(pk=1).label
            return answer, field == "doc-1"

        with library.observation_scope():
            assert final_answers() == (before, before)
            if mutation == "grant":
                historical.objects.create(**values)
                oracle.write([fact])
            else:
                historical.objects.filter(pk=stored.pk).delete()
                oracle.write([fact], operation="DELETE")
            assert oracle.decision(actor, "read__label", "spec/doc", "1")[0] == (
                "HAS_PERMISSION" if after else "NO_PERMISSION"
            )
            # The staleness bound allows a cached result from this emission, or an already
            # refreshed result. It does not require caching as an optimization.
            observed = final_answers()
            request.node.user_properties.append(
                (
                    "spec.od2",
                    f"{mutation}: before={(before, before)}, during={observed}, boundary={boundary}, required_after={(after, after)}",
                )
            )
            evaluator = current_evaluator()
            if evaluator is None:
                assert observed == (after, after)
            else:
                assert (
                    evaluator.check(
                        backend(),
                        subject=ref(actor),
                        action="read__label",
                        resource=ObjectRef("spec/doc", "1"),
                        consistency=Consistency.FULLY_CONSISTENT,
                    ).allowed
                    is after
                )
                if boundary == "invalidate":
                    evaluator.invalidate()
                    assert final_answers() == (after, after)
        with library.observation_scope():
            assert final_answers() == (after, after)
