"""Size observations describe the actual decision, including a kept refusal."""

import json
import sqlite3
from contextlib import ExitStack
from string import ascii_letters, digits
from sys import maxsize
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection, connections
from django.db.models import Exists, Q
from django.test import override_settings

from rebac import backend, rowscope, testing
from rebac.compile import ctes, read
from spec.app.models import Doc, FlagRow, Folder
from spec.row_keys import USER, capture, compare, rows
from spec.scenarios.library import materialize
from spec.security import security_world
from spec.test_row_keys import policy, stored_world, wide
from spec.test_row_keys_delegation import FORMS, LINKED, LINKS, events, statement
from spec.test_row_keys_shapes import compiler_for

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.contract("KEYS.size-record")]


@pytest.mark.contract("KEYS.structure", "KEYS.fallback")
def test_flat_union_at_structural_limit():
    if connection.vendor != "sqlite":
        pytest.skip("SQLite expression limits")
    maximum = rowscope._Keys.limits("default").selects
    assert maximum == 512
    for form in ("or", "aliases"):
        with (
            security_world(wide(maximum, form)),
            override_settings(REBAC_ACTOR_PROFILES=False),
            patch.object(rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")),
            capture(),
        ):
            kept, reason, _ = statement()
            assert reason == "size"
            assert kept.description["selects"] == maximum
            assert kept.description["refused_by"] == "height"
            assert kept.description["compound_terms"] == 0
            control = statement(mode="")[0]
            assert (kept.body, kept.definitions, kept.params) == (
                control.body,
                control.definitions,
                control.params,
            )
            # The literal flat control itself has 512 UNION terms. The two
            # aliases give the identical flat keys OR and a runnable control.
            if form == "aliases":
                compare("size")


@pytest.mark.contract("KEYS.structure", "KEYS.fallback", "KEYS.delegated-target")
@pytest.mark.parametrize("family", ["or", "and", "mixed", "exists", "delegated", "compound"])
def test_sqlite_preparation_boundary(family, monkeypatch, tmp_path):
    if connection.vendor != "sqlite":
        pytest.skip("SQLite preparation")
    connection.ensure_connection()
    raw = connection.connection
    compound = family == "compound"
    quantity = "compound_terms" if compound else "height"
    category = sqlite3.SQLITE_LIMIT_COMPOUND_SELECT if compound else sqlite3.SQLITE_LIMIT_EXPR_DEPTH
    ceiling = raw.getlimit(category)
    error = "too many terms" if compound else "Expression tree is too large"
    if family == "exists":
        # Reach the engine's expression boundary independently of the
        # structural depth refusal exercised by test_expanded_limits.
        row = rowscope._KEY_LIMITS["sqlite"]
        monkeypatch.setitem(rowscope._KEY_LIMITS, "sqlite", row._replace(depth=maxsize))
    limits = rowscope._Keys.limits("default")
    assert getattr(limits, quantity) == ceiling
    lifted = limits._replace(**{quantity: maxsize})
    evidence = []
    n = 8
    for side in ("seed", "at", "over"):
        with ExitStack() as stack:
            stack.enter_context(override_settings(REBAC_ACTOR_PROFILES=False, DEBUG=False))
            if family in ("or", "and", "mixed"):
                text = wide(n, family)
            elif family == "exists":
                text = policy(
                    "relation fixed: spec/doc // rebac:const=1\n"
                    "permission yes = authenticated\npermission read = fixed->yes"
                )
                query = Doc._base_manager.filter(pk=1)
                for _ in range(n - 1):
                    query = Doc._base_manager.filter(Exists(query))
                stack.enter_context(
                    patch.object(read.Compiler, "constant_target", return_value=Q(Exists(query)))
                )
            else:
                text = LINKS

                def target(compiler, *args, count=n):
                    source = Folder._base_manager.order_by().values("pk")
                    if compound:
                        return compiler._ids(source.union(*([source] * (count - 1)), all=True))
                    return compiler._ids(source.filter(*(Q(pk__gte=i) for i in range(count))))

                stack.enter_context(patch.object(read.Compiler, "_target_ids", target))
            stack.enter_context(security_world(text))
            counts, _ = stack.enter_context(capture())
            if side == "over":
                with patch.object(
                    rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")
                ):
                    kept, reason, _ = statement()
            else:
                kept, reason, _ = statement()
            size = kept.description[quantity]
            if side == "seed":
                # One extra connector on the row counts at parse and again
                # at resolution. A named body enters only at resolution.
                # An extra EXISTS also resolves the new enclosing WHERE.
                while True:
                    step = (
                        n + 5
                        if family == "exists"
                        else 1
                        if family == "delegated" or compound
                        else 2
                    )
                    if size + step > ceiling:
                        break
                    size += step
                    n += 1
                continue
            evidence.append([n, size, reason or "lowered"])
            if side == "at":
                assert not reason and size <= ceiling
                try:
                    raw.setlimit(category, size)
                    assert list(rows()) == []
                    assert events(counts)[-1]["outcome"] == "lowered"
                    # Recheck a kept success on this same raw connection.
                    raw.setlimit(category, size - 1)
                    with patch.object(
                        rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")
                    ):
                        fallback, refused, _ = statement()
                    assert refused == "size" and fallback.description["refused_by"] == quantity
                    # Change only ordering so sqlite3 cannot reuse its
                    # prepared statement at the smaller limit.
                    with (
                        patch.object(rowscope._Keys, "limits", return_value=lifted),
                        pytest.raises(OperationalError, match=error),
                    ):
                        list(rows().order_by("-pk"))
                finally:
                    raw.setlimit(category, ceiling)
                n += 1
            else:
                assert reason == "size" and kept.description["refused_by"] == quantity
                assert size > ceiling
                with (
                    patch.object(rowscope._Keys, "limits", return_value=lifted),
                    pytest.raises(OperationalError, match=error),
                ):
                    list(rows())
    (tmp_path / f"{family}-boundary.json").write_text(json.dumps(evidence) + "\n")


@pytest.mark.contract("KEYS.structure", "KEYS.fallback", "KEYS.delegated-target")
@pytest.mark.parametrize(
    ("family", "action", "last", "copies", "refusal"),
    [
        ("chain", "direct", 19, False, "depth"),
        ("chain", "delegated", 80, False, "height"),
        ("json", "direct", 484, False, "height"),
        # One lower than direct: the generic pointer compares its content type
        # as a scalar subquery, one level deeper in SQLite than IN.
        ("json", "delegated", 483, False, "height"),
        ("width16", "direct", 85, False, "selects"),
        ("width16", "delegated", 31, False, "compound_terms"),
        ("diamond", "direct", 16, False, "selects"),
        ("diamond", "delegated", 15, False, None),
        ("named", "delegated", 15, False, None),
        ("diamond", "direct", 9, True, "selects"),
        ("diamond", "delegated", 9, True, "placed"),
        ("named", "delegated", 9, True, "placed"),
    ],
)
def test_sqlite_adversarial_sizes(family, action, last, copies, refusal, settings, tmp_path):
    """Replay the adjacent sizes from the original lifted SQLite measurements."""
    if connection.vendor != "sqlite":
        pytest.skip("SQLite preparation")
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = False
    settings.DEBUG = False
    evidence = []
    for n in (last, last + 1):
        model = Doc
        targets = []
        arms = [
            "relation previous: spec/doc // rebac:field=parent",
            "relation blocked: auth/user",
            "permission inside = (direct - blocked)",
            "permission delegated = previous->inside",
        ]
        if family == "chain":
            arms += [
                "relation alink: spec/doc",
                "relation viewer: auth/user",
                "permission stage0 = viewer",
                *(f"permission stage{i} = alink->stage{i - 1}" for i in range(1, n + 1)),
                f"permission direct = stage{n}",
            ]
        elif family == "diamond":
            chars = ascii_letters + digits + "-_"
            arms += [
                "relation alink: spec/doc",
                "relation blink: spec/doc",
                'relation marker: spec/doc // rebac:const={"target_id":"1","filters":{"label__in":"'
                + chars
                + '"}}',
                "permission yes = authenticated",
                "permission stage0 = marker->yes",
                *(
                    f"permission stage{i} = (alink->stage{i - 1} + blink->stage{i - 1})"
                    for i in range(1, n)
                ),
                f"permission direct = stage{n - 1}",
            ]
        elif family == "width16":
            types = (
                "spec/folder tree/scope tree/node tree/nullable spec/fieldlink spec/fieldcollection "
                "spec/flag_row spec/genericedge generic/target spec/codedfolder spec/coderef "
                "spec/looseref writes/folder writes/post writes/task writes/round"
            ).split()
            actions = "\n".join(
                f"relation viewer{i}: auth/user\npermission see{i} = viewer{i}" for i in range(n)
            )
            targets = [f"definition {kind} {{\n{actions}\n}}" for kind in types]
            arms += [
                "relation target: "
                + " | ".join(types)
                + ' // rebac:field={"path":"generic_parent","generic":true}',
                "permission direct = " + " + ".join(f"target->see{i}" for i in range(n)),
            ]
        elif family == "json":
            if action == "direct":
                model = FlagRow
            filters = json.dumps({f"data__key{i}": True for i in range(n)}, sort_keys=True)
            targets = [
                """
                definition spec/flag_row {
                    relation viewer: auth/user
                    relation blocked: auth/user
                    relation flag: spec/flag_row // rebac:const={"target_id":"1","filters":FILTERS}
                    permission yes = authenticated
                    permission direct = (viewer - flag->yes)
                    permission access = (direct - blocked)
                }
            """.replace("FILTERS", filters)
            ]
            arms = [
                "relation flag: spec/flag_row // rebac:field=generic_parent",
                "permission delegated = flag->access",
            ]
        with ExitStack() as stack:
            if family == "named":

                def diamond(compiler, *args, levels=n):
                    source = Folder._base_manager.order_by()
                    ids = compiler._ids(source.filter(pk__in=range(64)).values("pk"))
                    for _ in range(levels - 1):
                        member = source.filter(pk__in=ids).values("pk")
                        ids = compiler._ids(member.union(member, all=True))
                    return ids

                stack.enter_context(patch.object(read.Compiler, "_target_ids", diamond))
                text, action = LINKS, "read"
            else:
                text = policy("\n".join(arms), *targets)
            stack.enter_context(security_world(text))
            stack.enter_context(patch.object(ctes, "counts_cte_copies", return_value=copies))
            stack.enter_context(capture())
            limits = rowscope._Keys.limits("default")
            kept, reason, _ = statement(action, model=model, allow_keep=False)
            cost = kept.description
            refused = cost["refused_by"]
            evidence.append([n, reason or "lowered", cost])
            assert reason == ("size" if refused else "")
            if n > last or refusal in ("selects", "depth", None):
                assert refused == refusal, cost
            elif settings.SPEC_LAYOUT == "denormalized":
                assert not refused, cost
            if family == "width16" and action == "direct":
                assert (cost["binds"] > limits.binds) == (n > last)
            if family == "width16" and action == "delegated":
                assert cost["compound_terms"] == 16 * n
            if family in ("chain", "json") or refusal == "compound_terms":
                # The archived frontiers were denormalized. Registry joins
                # also enter resolution and can move the boundary earlier.
                metric = "compound_terms" if refusal == "compound_terms" else "height"
                exceeds = cost[metric] > getattr(limits, metric)
                if settings.SPEC_LAYOUT == "denormalized":
                    assert exceeds == (n > last), cost
                lifted = limits._replace(height=maxsize, compound_terms=maxsize, depth=maxsize)
                with patch.object(rowscope._Keys, "limits", return_value=lifted):
                    if exceeds:
                        error = (
                            "too many terms"
                            if metric == "compound_terms"
                            else "Expression tree is too large"
                        )
                        with pytest.raises(OperationalError, match=error):
                            list(rows(action=action, model=model))
                    else:
                        assert list(rows(action=action, model=model)) == []
    (tmp_path / f"{family}-adversarial.json").write_text(
        json.dumps(evidence, sort_keys=True) + "\n"
    )


@pytest.mark.parametrize("copies", [False, True])
def test_delegations_prepare_at_recorded_height(copies):
    if connection.vendor != "sqlite":
        pytest.skip("SQLite preparation")
    with (
        materialize(LINKED),
        override_settings(REBAC_ACTOR_PROFILES=False, DEBUG=False),
        patch.object(ctes, "counts_cte_copies", return_value=copies),
    ):
        raw = connection.connection
        category = sqlite3.SQLITE_LIMIT_EXPR_DEPTH
        for action in FORMS:
            kept = statement(action)[0]
            size = kept.row_size
            if action == "recurse":
                # A self FK uses the compiler's ancestor joins, even though
                # the schema recurses. A stored arrow below uses UNION.
                assert " UNION " not in kept.sql and size.compound_terms == 0
            original = raw.setlimit(category, size.height)
            try:
                with capture() as (counts, _):
                    list(rows(action=action))
                assert events(counts)[-1]["outcome"].startswith("lowered"), action
            finally:
                raw.setlimit(category, original)
    with (
        security_world(LINKS.replace(" // rebac:field=parent", "")),
        override_settings(REBAC_ACTOR_PROFILES=False, DEBUG=False),
        patch.object(ctes, "counts_cte_copies", return_value=copies),
        capture(),
    ):
        kept = statement("recurse")[0]
        assert " UNION " in kept.sql and kept.row_size.compound_terms == 2
        original = raw.setlimit(category, kept.row_size.height)
        try:
            assert list(rows(action="recurse")) == []
        finally:
            raw.setlimit(category, original)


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
            assert kept.row_size.height > 0
            if connection.vendor != "sqlite":
                limits = rowscope._Keys.limits("default")
                assert limits.height == limits.compound_terms == maxsize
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
