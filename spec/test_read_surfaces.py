"""All documented read entry points observe each generated world together."""

from contextlib import ExitStack
from dataclasses import replace

import pytest
from django.conf import settings
from hypothesis import given, note

from rebac import CheckItem, ObjectRef, PermissionDepthExceeded, SubjectRef, backend, check_new
from spec.app.models import Doc
from spec.conftest import pr_budget
from spec.scenarios.data import Row, Subject
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, world
from spec.scenarios.surfaces import read_worlds
from spec.surfaces import library
from spec.surfaces.all_reads import lazy_projections, observe_all
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True, databases="__all__"),
    pytest.mark.spicedb,
    pytest.mark.contract(
        "SURF.has-access",
        "SURF.bulk-equals-check",
        "SURF.held-equals-check",
        "SURF.held-many",
        "SURF.queryset-equals-accessible",
        "SURF.queryset-row-equals-check",
        "SURF.queryset-no-context",
        "SURF.accessible-universe",
        "SURF.accessible-definite-only",
        "SURF.accessible-context",
        "SURF.lookup-subjects-equals-check",
        "SURF.lookup-subjects-definite-only",
        "SURF.model-level-check",
        "SURF.field-visibility-held",
        "SURF.field-visibility-instance-context",
        "SURF.readable-equals-redaction",
        "SURF.permission-expression-equals-scope",
        "SURF.permission-expression-explicit-actor",
        "SURF.subject-identity",
        "SURF.check-new-equals-persisted",
        "SURF.check-new-arrow-conditional",
        "SURF.check-new-subject-set-candidate",
        "SURF.instance-loaded",
        "ROUTE.second-database-suite",
    ),
]


@pytest.fixture
def initialized_caveats():
    # The CEL runtime sets Python's recursion limit on first use. Initialize
    # through a public caveated check before Hypothesis owns that limit; do not
    # suppress Hypothesis warnings or change the library/runtime configuration.
    scenario = world(
        "caveat flag(on bool) { on }\n"
        "definition auth/user {}\n"
        "definition spec/doc { relation viewer: auth/user with flag permission read = viewer }",
        [edge("spec/doc:1#viewer@auth/user:1", caveat="flag")],
    )
    with materialize(scenario):
        library.decision(Subject("auth/user", "1"), "read", "spec/doc", "1", {"on": True})


@pytest.mark.slow
@pytest.mark.parametrize(
    "using", ["default", "second"] if settings.SPEC_SECOND_DATABASE != "none" else ["default"]
)
@pr_budget(486)
@given(read_worlds())
def test_all_read_surfaces(oracle_channel, initialized_caveats, using, read_world):
    note(read_world.describe())
    # Built before installing this example's policy; construction cannot read it.
    projections = lazy_projections(using=using)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(read_world.scenario)
    with ExitStack() as stack:
        if using == "second":
            # The default store contains the same model rows but no tuple grants.
            # Accidentally querying it cannot supply the second store's answers.
            stack.enter_context(materialize(replace(read_world.scenario, facts=())))
        stack.enter_context(materialize(read_world.scenario, using=using))
        with library.observation_scope():
            differences = observe_all(read_world, oracle, using=using, projections=projections)
        assert not differences, "\n".join(differences) + "\n" + read_world.describe()


@pytest.mark.contract("SURF.held-depth-uncertain", "SURF.bulk-raises")
def test_depth_uncertain_surface_agreement(oracle_channel):
    # No depth setting changes: construct a chain beyond the run's public bound.
    from rebac import app_settings, permission_expression

    depth = app_settings.REBAC_DEPTH_LIMIT + 3
    scenario = world(
        """
        definition auth/user {}
        definition spec/folder {
            relation viewer: auth/user
            relation parent: spec/folder // rebac:field=parent
            permission read = (viewer + parent->read)
        }
        definition spec/doc {
            relation folder: spec/folder // rebac:field=folder
            permission read = folder->read
            permission create = folder->read
            permission read__folder = folder->read
        }
        """,
        [edge(f"spec/folder:{depth}#viewer@auth/user:1")],
        [
            *(
                Row("spec/folder", str(i), parent=str(i + 1) if i < depth else None)
                for i in range(1, depth + 1)
            ),
            Row("spec/doc", "1", folder="1"),
            Row("spec/doc", "2", folder=str(depth)),
        ],
        projected=[
            *(edge(f"spec/folder:{i}#parent@spec/folder:{i + 1}") for i in range(1, depth)),
            edge("spec/doc:1#folder@spec/folder:1"),
            edge(f"spec/doc:2#folder@spec/folder:{depth}"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = SubjectRef.of("auth/user", "1")
    with materialize(scenario), library.observation_scope():
        local = backend()
        for id_ in ("1", "2"):
            assert (
                oracle.decision(Subject("auth/user", "1"), "read", "spec/doc", id_)[0]
                == "HAS_PERMISSION"
            )
        with pytest.raises(PermissionDepthExceeded):
            local.check_access(subject=actor, action="read", resource=ObjectRef("spec/doc", "1"))
        with pytest.raises(PermissionDepthExceeded):
            local.check_bulk_permissions(
                [
                    CheckItem(actor, "read", ObjectRef("spec/doc", "2")),
                    CheckItem(actor, "read", ObjectRef("spec/doc", "1")),
                ]
            )
        assert local.held(
            subject=actor, action="read", resource_type="spec/doc", ids=["1", "2"]
        ) == {"2"}
        assert local.held_many(
            subject=actor,
            actions=["read", "read__folder"],
            resource_type="spec/doc",
            ids=["1", "2"],
        ) == {"read": {"2"}, "read__folder": {"2"}}
        assert set(local.accessible(subject=actor, action="read", resource_type="spec/doc")) == {
            "2"
        }
        assert list(Doc.objects.with_actor(actor).values_list("pk", flat=True)) == [2]
        assert dict(
            Doc.objects.system_context(reason="depth projection")
            .annotate(allowed=permission_expression(Doc, "read", actor=actor))
            .values_list("pk", "allowed")
        ) == {1: False, 2: True}
        with pytest.raises(PermissionDepthExceeded):
            check_new(
                subject=actor,
                action="create",
                resource_type="spec/doc",
                relationships={"folder": [SubjectRef.of("spec/folder", "1")]},
            )


@pytest.mark.contract(
    "SURF.check-new-unknown-denies",
    "SURF.check-new-unknown-not-conditional",
    "SURF.check-new-empty",
    "SURF.check-new-virtual-uncaveated",
)
def test_virtual_unknown_empty_and_caveated_only_are_distinct(oracle_channel):
    scenario = world(
        "caveat flag(on bool) { on }\n"
        + """
        definition auth/user {}
        definition spec/doc {
            relation viewer: auth/user
            relation blocked: auth/user
            relation guarded: auth/user with flag
            permission create = (viewer - blocked)
            permission read = guarded
        }
        """,
        [edge("spec/doc:1#viewer@auth/user:1")],
        [Row("spec/doc", "1"), Row("spec/doc", "2")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = SubjectRef.of("auth/user", "1")
    with materialize(scenario), library.observation_scope():

        def candidate(action, relationships, context=None):
            result = check_new(
                subject=actor,
                action=action,
                resource_type="spec/doc",
                relationships=relationships,
                context=context,
            )
            return result.result.value, tuple(result.conditional_on)

        granted = oracle.decision(Subject("auth/user", "1"), "create", "spec/doc", "1")
        denied = oracle.decision(Subject("auth/user", "1"), "create", "spec/doc", "2")
        assert candidate("create", {"viewer": [actor]}) == granted
        assert candidate("create", {"viewer": [actor], "blocked": []}) == granted
        assert candidate("create", {"viewer": [actor], "blocked": None}) == denied
        assert candidate("create", {"viewer": [actor], "guarded": None}) == granted
        assert candidate("create", {}) == candidate("create", {"viewer": []}) == denied
        assert candidate("create", {"viewer": None}) == denied
        # Virtual facts cannot stand in for required caveat payloads, even if
        # request context would satisfy the stored caveat.
        assert candidate("read", {"guarded": [actor]}, {"on": True}) == denied
