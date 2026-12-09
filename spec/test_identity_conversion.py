"""Opaque wire identities never coerce to model rows in compiled reads."""

import re
from dataclasses import replace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from rebac import SubjectRef, app_settings, backend, system_context
from rebac.models import active_relationship_model
from spec.app.models import Doc, Folder
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.security import security_world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.spicedb]
ACTOR = SubjectRef.of("auth/user", "1")
USER = subject("auth/user:1")
ZED = """
definition auth/user {}
definition spec/folder {
    relation reader: auth/user
    relation parent: spec/folder // rebac:field=parent
    permission read = parent->reader
}
definition spec/doc {
    relation viewer: auth/user
    relation universe: auth/user
    relation target: spec/folder
    relation banned: spec/folder
    permission read = (viewer + target->read)
    permission intersection = (universe & read)
    permission exclusion = (universe - banned->read)
    permission even = (universe - (universe - read))
}
"""


def store_unvalidated(facts):
    # The documented low-level relationship manager represents pre-validation
    # storage. Public writes deliberately refuse these noncanonical identities.
    for fact in facts:
        active_relationship_model().objects.create(
            resource_type=fact.type,
            resource_id=fact.id,
            relation=fact.relation,
            subject_type=fact.subject.type,
            subject_id=fact.subject.id,
            optional_subject_relation=fact.subject.relation,
        )


@pytest.mark.contract(
    "IDENT.non-canonical-wire-id",
    "SEM.exclusion",
    "SEM.intersection",
    "SURF.held-many",
)
@pytest.mark.parametrize(
    "wire",
    ["01", " 1", "+1", "-0", "1\n", "9223372036854775808", "-9223372036854775809"],
)
def test_noncanonical_resource_and_subject_endpoints(oracle_channel, wire):
    facts = [
        edge(f"spec/doc:{wire}#viewer@auth/user:1"),
        edge("spec/doc:2#viewer@auth/user:1"),
        edge("spec/folder:2#reader@auth/user:1"),
        *(edge(f"spec/doc:{id_}#universe@auth/user:1") for id_ in (1, 2)),
        *(edge(f"spec/doc:1#{name}@spec/folder:{wire}") for name in ("target", "banned")),
        *(edge(f"spec/doc:2#{name}@spec/folder:1") for name in ("target", "banned")),
    ]
    # SpiceDB object ids forbid whitespace. Give only those opaque identities
    # a distinct legal name; this bijection preserves every equality and edge,
    # and never maps one to the native identity '1'. Other ids go unchanged.
    oracle_wire = "noncanonical_whitespace" if any(c.isspace() for c in wire) else wire
    oracle_facts = [
        replace(
            fact,
            id=oracle_wire if fact.id == wire else fact.id,
            subject=replace(
                fact.subject,
                id=oracle_wire if fact.subject.id == wire else fact.subject.id,
            ),
        )
        for fact in facts
    ]
    scenario = world(
        ZED,
        oracle_facts,
        projected=[
            edge("spec/folder:1#parent@spec/folder:2"),
            edge("spec/folder:0#parent@spec/folder:2"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    expected = {"read": {"2"}, "intersection": {"2"}, "exclusion": {"1"}, "even": {"2"}}
    with security_world(ZED):
        with system_context(reason="canonical identity rows"):
            Folder.objects.create(pk=2)
            Folder.objects.create(pk=1, parent_id=2)
            Folder.objects.create(pk=0, parent_id=2)
            Doc.objects.bulk_create([Doc(pk=0), Doc(pk=1), Doc(pk=2)])
        store_unvalidated(facts)
        with library.observation_scope():
            for permission, ids in expected.items():
                # Tuple-only opaque objects are not native model rows. Compare
                # list membership on precisely the three rows the caller owns.
                assert oracle.resources(USER, permission, "spec/doc") & {"0", "1", "2"} == ids
                assert library.resources(USER, permission, "spec/doc") == ids
                for id_ in ("0", "1", "2"):
                    assert (
                        library.decision(USER, permission, "spec/doc", id_)
                        == (oracle.decision(USER, permission, "spec/doc", id_))
                        == ("HAS_PERMISSION" if id_ in ids else "NO_PERMISSION", ())
                    )
                    assert library.subjects(permission, "spec/doc", id_, "auth/user") == (
                        oracle.subjects(permission, "spec/doc", id_, "auth/user")
                    )
            assert (
                backend().held_many(
                    subject=ACTOR,
                    actions=tuple(expected),
                    resource_type="spec/doc",
                    ids=("0", "1", "2"),
                )
                == expected
            )


@pytest.mark.contract("IDENT.non-canonical-wire-id", "SEM.direct-relation", "SURF.held-many")
@pytest.mark.parametrize("wire", ["0", "-1", "9223372036854775807", "-9223372036854775808"])
def test_canonical_signed_boundaries_remain_accessible(oracle_channel, wire):
    scenario = world(
        """
        definition auth/user {}
        definition spec/doc {
            relation viewer: auth/user
            permission read = viewer
        }
        """,
        [edge(f"spec/doc:{wire}#viewer@auth/user:1")],
        [Row("spec/doc", wire)],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        assert (
            library.resources(USER, "read", "spec/doc")
            == oracle.resources(USER, "read", "spec/doc")
            == {wire}
        )
        assert (
            library.decision(USER, "read", "spec/doc", wire)
            == oracle.decision(USER, "read", "spec/doc", wire)
            == ("HAS_PERMISSION", ())
        )
        assert backend().held_many(
            subject=ACTOR, actions=("read",), resource_type="spec/doc", ids=(wire,)
        ) == {"read": {wire}}
        assert library.subjects("read", "spec/doc", wire, "auth/user") == oracle.subjects(
            "read", "spec/doc", wire, "auth/user"
        )


@pytest.mark.contract("COST.converted-id-set", "COST.pg-wire-id-once", "SEM.direct-relation")
def test_resource_conversion_reads_joined_wire_column_once(oracle_channel):
    scenario = world(
        """
        definition auth/user {}
        definition spec/doc {
            relation viewer: auth/user
            permission read = viewer
        }
        """,
        [edge("spec/doc:1#viewer@auth/user:1")],
        [Row("spec/doc", "1"), Row("spec/doc", "2")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        with CaptureQueriesContext(connection) as captured:
            found = library.resources(USER, "read", "spec/doc")
        assert found == oracle.resources(USER, "read", "spec/doc") == {"1"}
        with CaptureQueriesContext(connection) as point_queries:
            assert library.decision(USER, "read", "spec/doc", "1") == oracle.decision(
                USER, "read", "spec/doc", "1"
            )
        if connection.vendor == "postgresql" and not app_settings.REBAC_ROW_SCOPE:
            sql = captured[-1]["sql"]
            assert sql.count("CASE WHEN") == 1  # One guard, no duplicate NULL test.
            assert re.search(r'"rebac_ids_[^"]+" AS MATERIALIZED \(', sql)
            assert not re.search(
                r'\(SELECT "?\w+"?\."resource_(?:id|type)"(?: AS "[^"]+")? '
                r'FROM "rebac_rebacresource"',
                sql,
            )
            if (
                app_settings.REBAC_LOCAL_BACKEND_STORAGE == "registry"
                and not app_settings.REBAC_BOUNDED_WALK
            ):
                # A typed resource point bounds its tuple rows first. Unknown
                # subject metadata uses scalar PK probes, avoiding an endpoint
                # index scan even when PostgreSQL has zero table statistics.
                point_sql = point_queries[-1]["sql"]
                assert point_sql.count('JOIN "rebac_rebacresource"') == 0
                assert re.search(
                    r'SELECT "?\w+"?\."resource_(?:id|type)"(?: AS "[^"]+")? '
                    r'FROM "rebac_rebacresource" "?\w+"? WHERE "?\w+"?\."id" = ',
                    point_sql,
                )
