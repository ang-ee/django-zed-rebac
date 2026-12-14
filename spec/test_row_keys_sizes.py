"""Size observations describe the actual decision, including a kept refusal."""

import json
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections
from django.test import override_settings

from rebac import backend, rowscope, testing
from rebac.compile import ctes, read
from spec.app.models import Doc
from spec.row_keys import USER, capture, rows
from spec.scenarios.library import materialize
from spec.security import security_world
from spec.test_row_keys import stored_world
from spec.test_row_keys_delegation import LINKED, events, statement
from spec.test_row_keys_shapes import compiler_for

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.contract("KEYS.size-record")]


def test_complete_refusal_and_kept_control(monkeypatch):
    with materialize(stored_world()), override_settings(REBAC_ACTOR_PROFILES=False):
        # A refusal kept before any observer ran can have stopped at the first select.
        limits = rowscope._KEY_LIMITS[connection.vendor]
        monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=0))
        with override_settings(REBAC_ROW_SCOPE="keys"):
            expected = list(rows(action="shared"))
        with capture() as (counts, sent):
            assert list(rows(action="shared")) == expected
            with patch.object(rowscope._Keys, "too_large", side_effect=AssertionError):
                assert list(rows(action="shared")) == expected
        first, second = events(counts)
        assert first == second
        assert first["outcome"] == "compiled:size"
        assert first["sql_bytes"] == len(sent[-1][0].encode())
        assert first["binds"] == sent[-1][1]
        description = first["size"]["description"]
        assert description["selects"] == 4 and description["distinct"] == 3
        assert description["refused_by"] == "selects"
        with capture(False) as (control, _):
            assert list(rows(action="shared")) == expected
        assert events(control)[0]["size"] == {**first["size"], "description": None}


@pytest.mark.parametrize("vendor", ["native", "postgresql"])
def test_both_placements_match_the_assembler(vendor):
    with materialize(LINKED), override_settings(REBAC_ACTOR_PROFILES=False):
        op = read._Operation.begin(backend(), USER, "default", use_profile=False)
        with compiler_for(connection.vendor if vendor == "native" else vendor):
            kept = statement("shared", op=op)[0]
            with patch.object(ctes, "_placed", side_effect=AssertionError("expanded to count")):
                figures = kept.figures()
            assert figures["description"]["delegated_definitions"] == 1
            assert figures["description"]["delegated_references"] == 2
            definitions, body = kept._bind(kept.params)
            for key, result in (
                ("placed", ctes.assemble(body, definitions, connection)),
                (
                    "in_place",
                    ctes._in_place(
                        body, definitions, ctes._texts(body, definitions, connection.ops.quote_name)
                    )[0],
                ),
            ):
                sql, params = result
                assert figures[key] == {
                    "bytes": len(sql.encode()),
                    "binds": len(params),
                    "selects": sql.count("SELECT "),
                    "cursors": len(ctes._FROM_ITEM.findall(sql)),
                    "nesting": ctes._levels(sql, [])[0],
                }


def test_lift_is_local_and_answers_match(monkeypatch):
    with materialize(LINKED), override_settings(REBAC_ACTOR_PROFILES=False):
        structural = rowscope._KEY_LIMITS[connection.vendor]
        monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, structural._replace(selects=0))
        limits = rowscope._Keys.limits("default")
        records = list(
            testing.scope_sizes([Doc], [USER], actions={Doc: ["read"]}, lift_limits=True)
        )
        assert len(records) == 40 and all(r["equal"] and not r["issues"] for r in records)
        assert rowscope._Keys.limits("default") == limits
        assert {r["mechanisms"] for r in records} == {"keys", "keys-reach"}
        assert {r["row_flag"] for r in records} == {True, False}
        assert {r["pruned"] for r in records} == {True, False}
        assert {(r["origin"], r["slots"]) for r in records} == {
            ("root", 0),
            ("embedded", 0),
            ("candidates", 1),
            ("candidates", 16),
            ("candidates", 256),
        }
        for record in records:
            assert record["control"]["outcome"] == "compiled:mode"
            assert record["current"]["outcome"] == "compiled:size"
            assert record["candidate"]["outcome"] == "lowered"
            for key in ("control", "candidate", "current"):
                side = record[key]
                assert side["ran"] and side["prepared"] and side["binds"] >= record["slots"]
                assert side["prepare_ms"] >= 0 and side["execute_ms"] >= 0
                if connection.vendor == "postgresql":
                    assert side["plan"]["planning_ms"] >= 0 and side["plan"]["shape"]
            assert record["current"]["size"]["description"]["refused_by"] == "selects"
        with capture() as (counts, _):
            list(rows())
        assert events(counts)[0]["outcome"] == "compiled:size"


def test_command_selects_non_field_actions_and_redacts(tmp_path, settings):
    settings.DEBUG = False
    path = tmp_path / "sizes.jsonl"
    args = [
        "rebac",
        "scope-sizes",
        "--model",
        Doc._meta.label,
        "--reader",
        "auth/user:private-reader",
        "--output",
        str(path),
        "--lift-limits",
    ]
    with security_world("""
        definition auth/user {}
        definition spec/doc {
            relation viewer: auth/user
            permission read = viewer
            permission read__label = viewer
            permission write__label = viewer
        }
    """):
        with pytest.raises(CommandError, match="DEBUG"):
            call_command(*args)
        call_command(*args, "--i-know-this-resets-kept-statements")
    text = path.read_text()
    records = list(map(json.loads, text.splitlines()))
    assert len(records) == 40
    assert all(r["action"] == "read" and r["reader"] == 0 and r["equal"] for r in records)
    assert "private-reader" not in text and "SELECT " not in text


def test_error_class_only_and_no_lift_after_failure():
    with materialize(LINKED):
        limits = rowscope._Keys.limits("default")
        with patch.object(read, "scope_expression", side_effect=ValueError("sensitive")):
            it = testing.scope_sizes([Doc], [USER], actions={Doc: ["read"]}, lift_limits=True)
            failed = next(it)
            it.close()
        assert failed["candidate"]["error"] == "ValueError"
        assert not failed["equal"] and "sensitive" not in json.dumps(failed)
        assert rowscope._Keys.limits("default") == limits


def test_plan_shape_drops_literals(monkeypatch):
    query = Doc._base_manager.all()
    monkeypatch.setattr(connections["default"], "get_database_version", lambda: (17, 0))

    def explain(**options):
        assert options["memory"] and options["analyze"] and options["format"] == "json"
        return json.dumps(
            [
                {
                    "Planning Time": 0.5,
                    "Execution Time": 0.1,
                    "Planning Memory": {"Memory Used": 300},
                    "Plan": {
                        "Node Type": "Hash Join",
                        "Plans": [{"Node Type": "Seq Scan", "Filter": "private"}],
                    },
                }
            ]
        )

    monkeypatch.setattr(query, "explain", explain)
    assert testing._plan_numbers(query) == {
        "planning_ms": 0.5,
        "execution_ms": 0.1,
        "memory_kb": {"Memory Used": 300},
        "shape": [[0, "Hash Join"], [1, "Seq Scan"]],
    }


def test_false_fragment_has_a_size_but_an_empty_root_has_no_dispatch():
    with security_world("""
        definition auth/user {}
        definition spec/doc { permission read = nil }
    """):
        for record in testing.scope_sizes([Doc], [USER]):
            assert record["equal"]
            metrics = record["candidate"]
            if record["origin"] == "root":
                assert metrics["outcome"] == "empty" and not metrics["ran"]
                continue
            assert metrics["ran"] and metrics["outcome"] == "lowered"
            assert metrics["size"]["description"]["selects"] == 0
            assert metrics["size"]["description"]["distinct"] == 0
            for side in (metrics, record["control"]):
                size = side["size"]
                assert size["definitions"] == 0
                assert size["placed"] == size["named"] == size["in_place"]
                assert 0 < size["placed"]["bytes"] < side["sql_bytes"]
                assert size["placed"]["selects"] == size["placed"]["binds"] == 0
