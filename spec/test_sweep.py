"""Plant faults in live reads. The sweep must fail and identify their cell."""

import json
from collections import Counter
from io import StringIO
from itertools import pairwise

import pytest
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import router
from django.db.models import Value

from rebac import (
    CheckResult,
    ObjectRef,
    RebacQuerySet,
    RelationshipTuple,
    SubjectRef,
    app_settings,
    backend,
    current_evaluator,
    system_context,
    testing,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.schema import parse_zed
from rebac.testing import install_schema, sweep
from spec.app.models import CodedFolder, Doc, Folder, FolderProfile
from spec.databases import route_to

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.contract("TEST.sweep-detects")]

SCHEMA = """
use typechecking
definition spec/person {}
definition spec/doc {
    relation viewer: spec/person
    relation editor: spec/person
    permission read = viewer
    permission write = editor
    permission read__label = editor
    permission write__label = editor
}
definition spec/folder {
    relation viewer: spec/person
    permission read = viewer
}
definition spec/folderprofile {
    relation viewer: spec/person
    permission read = viewer
    permission read__direct = viewer
    permission read__folder_id = viewer
    permission write__folder = viewer
    permission write__folder_id = viewer
}
"""
A, B, C, D = (SubjectRef.of("spec/person", name) for name in ("a", "b", "c", "d"))
CONTROL = {"REBAC_ROW_SCOPE": False}
CANDIDATE = {"REBAC_ROW_SCOPE": True}


@pytest.fixture(autouse=True)
def fixture(request, settings, tmp_path, monkeypatch):
    settings.REBAC_ROW_SCOPE = False
    reset_backend()
    try:
        if getattr(request, "param", None) == "stored":
            source = tmp_path / "permissions.zed"
            source.write_text(SCHEMA)
            monkeypatch.setattr(
                apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False
            )
            call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        else:
            install_schema(SCHEMA)
        with system_context(reason="sweep fixture"):
            for pk in (11, 22, 33):
                Doc.objects.create(
                    pk=pk, label="never include this field", parent_id=None if pk == 11 else 11
                )
            Folder.objects.create(pk=1)
        write_relationships(
            [
                RelationshipTuple(ObjectRef("spec/doc", "11"), "viewer", A),
                RelationshipTuple(ObjectRef("spec/doc", "22"), "viewer", B),
                RelationshipTuple(ObjectRef("spec/doc", "99"), "viewer", A),
                RelationshipTuple(ObjectRef("spec/doc", "11"), "viewer", D),
                RelationshipTuple(ObjectRef("spec/doc", "33"), "viewer", D),
                RelationshipTuple(ObjectRef("spec/folder", "1"), "viewer", A),
            ]
        )
        yield
    finally:
        reset_backend()


@pytest.mark.contract("SET.schema-invalidation")
@pytest.mark.parametrize("fixture", ["stored"], indirect=True)
def test_synced_schema_reuses_statements_across_mechanism_switches(fixture):
    report = sweep([Doc], [A, B], actions={Doc: ["read"]}, control=CONTROL, candidate=CANDIDATE)
    assert report["policy_revision"] == report["policy_revision_end"]
    assert report["policy_revision"]
    for cell in report["cells"]:
        assert cell["equal"] and cell["control"]["warm"]["prior_hits"] > 0
    assert report["interleaved_totals"]["prior_hits"] > 0
    assert report["interleaved"] == "exercised" and report["equal"], report["issues"]


@pytest.mark.contract("SET.schema-invalidation")
@pytest.mark.parametrize("fixture", ["stored"], indirect=True)
def test_synced_schema_invalidates_on_identity_switch(fixture):
    # On Doc, id and pk name the same column. Answers can agree even when
    # every switch correctly retires the previous policy's statements.
    report = sweep(
        [Doc],
        [A, B],
        actions={Doc: ["read"]},
        control={},
        candidate={"REBAC_RESOURCE_ID_ATTR": "id"},
    )
    assert report["policy_revision"] == report["policy_revision_end"]
    assert all(cell["equal"] for cell in report["cells"])
    assert report["interleaved_totals"]["compiles"] > 0
    assert report["interleaved_totals"]["hits"] > 0
    assert report["interleaved_totals"]["prior_hits"] == 0
    assert report["interleaved"] == "not exercised" and not report["equal"]
    assert report["issues"] == ["interleaved reuse not exercised"]


@pytest.mark.parametrize("side", ["control", "candidate"])
@pytest.mark.parametrize(
    "bad,reason",
    [
        ({"REBAC_MISSPELLED": True}, "Unknown REBAC setting"),
        ({"DEBUG": False}, "Unknown REBAC setting"),
        ({"REBAC_ROW_SCOPE": "sometimes"}, "REBAC_ROW_SCOPE requires"),
        ({"REBAC_ACTOR_PROFILES": 1}, "REBAC_ACTOR_PROFILES requires"),
    ],
)
def test_sweep_rejects_settings_before_running(side, bad, reason):
    sides = {"control": CONTROL, "candidate": CANDIDATE, side: bad}
    with pytest.raises(ValueError, match=reason):
        sweep([Doc], [A], **sides)
    assert app_settings.REBAC_ROW_SCOPE is False


def test_sweep_compares_effective_settings(settings):
    settings.REBAC_ACTOR_PROFILES = False
    with pytest.raises(ValueError, match="identical") as error:
        sweep([Doc], [A], control=CONTROL, candidate={"REBAC_ACTOR_PROFILES": False})
    assert str(error.value).splitlines()[1:] == [
        "REBAC_ACTOR_PROFILES: control default -> False, candidate False -> False",
        "REBAC_ROW_SCOPE: control False -> False, candidate default -> False",
    ]
    with pytest.raises(ValueError, match="Neither side overrides a setting"):
        sweep([Doc], [A], control={}, candidate={})
    report = sweep([Doc], [A], control={"REBAC_ACTOR_PROFILES": True}, candidate=CANDIDATE)
    assert report["settings"] == {
        "control": {**CONTROL, "REBAC_ACTOR_PROFILES": True},
        "candidate": {**CANDIDATE, "REBAC_ACTOR_PROFILES": False},
    }
    assert app_settings.REBAC_ACTOR_PROFILES is False


@pytest.mark.parametrize(
    "enabled,control,candidate,disabled",
    [
        (True, {"REBAC_ENABLED": False}, {}, "control"),
        (True, {}, {"REBAC_ENABLED": False}, "candidate"),
        (False, {}, {"REBAC_ENABLED": True}, "control"),
        (False, CONTROL, CANDIDATE, "control and candidate"),
        (False, {}, {}, "control and candidate"),
    ],
)
def test_sweep_refuses_unenforced_reads_before_queries(
    settings, django_assert_num_queries, enabled, control, candidate, disabled
):
    settings.REBAC_ENABLED = enabled
    with django_assert_num_queries(0), pytest.raises(ValueError) as error:
        sweep([Doc], [A], control=control, candidate=candidate)
    assert f"REBAC_ENABLED=False on {disabled}." in str(error.value)
    assert app_settings.REBAC_ENABLED is enabled


def test_typed_models_cannot_disappear():
    report = sweep(readers=[A], control=CONTROL, candidate=CANDIDATE)
    targets = {model["label"]: model for model in report["models"]}
    assert not report["equal"] and targets[CodedFolder._meta.label]["actions"] == []
    assert f"{CodedFolder._meta.label} has no definition" in report["issues"]
    assert targets[Doc._meta.label] == {
        "label": Doc._meta.label,
        "resource_type": "spec/doc",
        "actions": ["read", "write"],
        "database": "default",
    }
    report = sweep([Doc, Folder], [A], actions={Doc: []}, control=CONTROL, candidate=CANDIDATE)
    assert not report["equal"] and f"{Doc._meta.label} has no cells" in report["issues"]
    assert [cell["model"] for cell in report["cells"]] == [Folder._meta.label]


@pytest.mark.parametrize("change", ["relationship", "policy"])
def test_changed_fixture_fails_even_if_answers_agree(monkeypatch, change):
    original = RebacQuerySet.count
    changed = False

    def count(qs):
        nonlocal changed
        if not changed:
            changed = True
            if change == "relationship":
                write_relationships([RelationshipTuple(ObjectRef("spec/folder", "1"), "viewer", C)])
            else:
                backend().set_schema(parse_zed(SCHEMA + "\ndefinition spec/other {}"))
        return original(qs)

    monkeypatch.setattr(RebacQuerySet, "count", count)
    report = sweep([Doc], [A], actions={Doc: ["read"]}, control=CONTROL, candidate=CANDIDATE)
    field = "relationship_generation" if change == "relationship" else "policy_revision"
    assert report[field] != report[f"{field}_end"]
    assert f"{field.replace('_', ' ')} changed" in report["issues"]
    assert all(cell["equal"] for cell in report["cells"]) and not report["equal"]


@pytest.mark.second_database
@pytest.mark.django_db(transaction=True, databases=["default", "second"])
def test_model_rows_use_their_own_read_alias(monkeypatch):
    install_schema(SCHEMA, using="second")
    with route_to("second"), system_context(reason="second resource store"):
        Doc.objects.create(pk=55)
        write_relationships([RelationshipTuple(ObjectRef("spec/doc", "55"), "viewer", A)])
    original = router.db_for_read

    def routed(model, **hints):
        return "second" if model is Doc else original(model, **hints)

    monkeypatch.setattr(router, "db_for_read", routed)
    report = sweep([Doc], [A], actions={Doc: ["read"]}, control=CONTROL, candidate=CANDIDATE)
    assert report["equal"] and report["database"] == "default"
    [model] = report["models"]
    assert model["database"] == "second"
    [cell] = report["cells"]
    assert cell["control"]["cold"]["rows"] == 1
    assert cell["strata"]["outside_result"] == "absent"
    assert len(cell["strata"]["no_row"]) == 4


def test_clean_sweep():
    report = sweep([Doc, Folder, FolderProfile], [A], control=CONTROL, candidate=CANDIDATE)
    assert report["equal"], report
    cells = {(cell["model"], cell["action"]): cell for cell in report["cells"]}
    assert set(cells) == {
        (Doc._meta.label, "read"),
        (Doc._meta.label, "write"),
        (Folder._meta.label, "read"),
        (FolderProfile._meta.label, "read"),
        (FolderProfile._meta.label, "read__direct"),  # no field named direct
        (FolderProfile._meta.label, "write__folder_id"),  # writes use the field name
    }
    doc = cells[Doc._meta.label, "read"]
    assert doc["reader"] == str(A)
    assert {name: len(ids) for name, ids in doc["strata"].items()} == {
        "in_result": 1,
        "outside_result": 2,
        "no_row": 1,
        "synthetic": 1,
    }
    assert cells[Doc._meta.label, "write"]["strata"]["in_result"] == "absent"
    assert cells[Folder._meta.label, "read"]["strata"]["outside_result"] == "absent"
    assert cells[FolderProfile._meta.label, "read"]["strata"]["no_row"] == "absent"
    for side in ("control", "candidate"):
        assert set(doc[side]) == {"cold", "warm", "interleaved"}
        for reading in doc[side].values():
            assert reading["rows"] == reading["distinct"] == reading["count"] == 1
            assert reading["statements"] > 0 and reading["sql_bytes"] > 0
        assert doc[side]["cold"]["compiles"] > 0
        assert doc[side]["cold"]["prior_hits"] == 0
        assert doc[side]["warm"]["prior_hits"] > 0
    assert report["interleaved"] == "exercised" and report["interleaved_totals"]["prior_hits"] > 0
    assert report["relationship_generation"] == report["relationship_generation_end"]
    for name, value in report["totals"].items():
        assert value == sum(cell["totals"][name] for cell in report["cells"])
        assert doc["totals"][name] == sum(
            reading[name] for side in ("control", "candidate") for reading in doc[side].values()
        )
    assert "never include this field" not in json.dumps(report)
    assert app_settings.REBAC_ROW_SCOPE is False
    assert current_evaluator() is None


def test_cost_capture_measures_sql_in_utf8_bytes():
    rows = Doc._base_manager.annotate(résumé=Value(1)).values_list("résumé", flat=True)
    sql, _ = rows.query.sql_with_params()
    assert len(sql.encode("utf-8")) > len(sql)
    [cost] = testing.compare_mechanisms(
        lambda: list(rows.all()), {"REBAC_ROW_SCOPE": [False]}, repeats=1
    )
    assert cost["statements"] == 1 and cost["sql_bytes"] == len(sql.encode("utf-8"))
    assert "sql_bytes" in testing.format_mechanisms([cost])


def test_replay_and_coverage():
    def replay(seed):
        report = sweep(
            [Doc, Folder, FolderProfile],
            [A, B, C],
            actions={Doc: ["read"], FolderProfile: ["read"]},
            control=CONTROL,
            candidate=CANDIDATE,
            seed=seed,
        )
        assert report["equal"] and report["seed"] == seed
        cells = report["cells"]
        order = report["order"]
        assert len(cells) == 9
        assert Counter((step["cell"], step["side"]) for step in order) == Counter(
            (index, side) for index in range(9) for side in ("control", "candidate")
        )
        for left, right in pairwise(order):
            assert left["side"] != right["side"]
            for part in ("model", "reader"):
                assert cells[left["cell"]][part] != cells[right["cell"]][part]
        return order

    order = replay(17)
    assert order == replay(17)
    assert order != replay(42)


def test_two_readers_cover_both_sides_and_duplicate_requests_fail():
    report = sweep(
        [Doc, Folder], [A, B], actions={Doc: ["read"]}, control=CONTROL, candidate=CANDIDATE
    )
    assert report["equal"] and len(report["cells"]) == 4
    assert len(report["order"]) == 8
    assert all(left["side"] != right["side"] for left, right in pairwise(report["order"]))
    duplicate = sweep([Folder], [A, A], control=CONTROL, candidate=CANDIDATE)
    [cell] = duplicate["cells"]
    assert not duplicate["equal"] and "duplicate cell" in cell["issues"]
    assert not sweep([Doc], [], control=CONTROL, candidate=CANDIDATE)["equal"]


@pytest.mark.parametrize(
    "fault,rows,distinct", [("add", 2, 2), ("swap", 1, 1), ("duplicate", 2, 1)]
)
def test_candidate_queryset_fault(monkeypatch, fault, rows, distinct):
    original = RebacQuerySet.with_action

    def corrupt(qs, action):
        scoped = original(qs, action)
        if not app_settings.REBAC_ROW_SCOPE or qs.model is not Doc or qs.actor() != A:
            return scoped
        if fault == "duplicate":
            # Both children of 11 join to it. DISTINCT collapses the duplicate.
            return scoped.filter(doc__isnull=False)
        return scoped.with_actor(D if fault == "add" else B)

    monkeypatch.setattr(RebacQuerySet, "with_action", corrupt)
    report = sweep([Doc], [A, B, C], actions={Doc: ["read"]}, control=CONTROL, candidate=CANDIDATE)
    assert not report["equal"]
    [cell] = [entry for entry in report["cells"] if not entry["equal"]]
    assert (cell["model"], cell["action"], cell["reader"]) == (Doc._meta.label, "read", str(A))
    assert not cell["exceptions"]
    for reading in cell["candidate"].values():
        assert reading["rows"] == reading["count"] == rows
        assert reading["distinct"] == distinct
    differences = cell["differences"]
    assert {d["side"] for d in differences} == {"candidate"}
    assert {d["phase"] for d in differences} == {"cold", "warm", "interleaved"}
    assert {d["surface"] for d in differences} == (
        {"rows"} if fault == "duplicate" else {"rows", "distinct"}
    )
    assert all(len(d["added"]) == 1 and len(d["added"][0]) == 64 for d in differences)
    assert all(len(d["removed"]) == int(fault == "swap") for d in differences)
    assert any("multiset" in issue for issue in cell["issues"]) == (fault == "duplicate")
    assert any("count differs" in issue for issue in cell["issues"]) == (fault != "swap")


@pytest.mark.parametrize(
    "fault,phase", [("warm", "warm"), ("switch", "interleaved"), ("wrong reader", "interleaved")]
)
def test_fault_requires_kept_hit(monkeypatch, settings, fault, phase):
    # Make the three readers share a shape, and use the unfiltered named
    # fallback so both sides ask the compiled scope for their list.
    settings.REBAC_ACTOR_PROFILES = False
    reuse = testing._Reuse()
    monkeypatch.setattr(testing, "_Reuse", lambda: reuse)
    original = RebacQuerySet.__iter__
    previous = None
    fired = []

    def read(qs):
        nonlocal previous
        before = reuse.counts["prior_hits"]
        rows = list(original(qs))
        if qs.model is not Doc or qs.query.distinct:
            return iter(rows)
        prior = previous
        reader, mode, scope = qs.actor(), app_settings.REBAC_ROW_SCOPE, current_evaluator()
        previous = reader, mode, scope, rows
        if reader == A and mode and prior and reuse.counts["prior_hits"] > before:
            if fault == "warm" and prior[:2] == (reader, mode) and prior[2] is not scope:
                fired.append(fault)
                rows = []
            if fault == "switch" and prior[1] != mode:
                fired.append(fault)
                rows = []
            if fault == "wrong reader" and prior[0] != reader:
                fired.append(fault)
                rows = prior[3]
        return iter(rows)

    monkeypatch.setattr(RebacQuerySet, "__iter__", read)
    report = sweep(
        [Doc],
        [A, B, C],
        actions={Doc: ["read"]},
        control=CONTROL,
        candidate={"REBAC_ROW_SCOPE": "named"},
    )
    assert fired == [fault]
    assert not report["equal"] and report["interleaved"] == "exercised"
    [cell] = [entry for entry in report["cells"] if not entry["equal"]]
    assert (cell["model"], cell["action"], cell["reader"]) == (Doc._meta.label, "read", str(A))
    assert cell["candidate"][phase]["prior_hits"] > 0
    assert not cell["exceptions"]
    [difference] = cell["differences"]
    assert (difference["side"], difference["phase"], difference["surface"]) == (
        "candidate",
        phase,
        "rows",
    )
    assert len(difference["added"]) == int(fault == "wrong reader")
    assert len(difference["removed"]) == 1


def test_reset_between_steps_cannot_pass_on_hits_within_each_step(monkeypatch):
    visit = testing._Sweep.visit

    def reset_between(run, key, side, phase, *args):
        if phase == "interleaved":
            testing.read.reset()
        return visit(run, key, side, phase, *args)

    monkeypatch.setattr(testing._Sweep, "visit", reset_between)
    report = sweep([Doc], [A, B], actions={Doc: ["read"]}, control=CONTROL, candidate=CANDIDATE)
    assert all(cell["equal"] for cell in report["cells"])
    assert report["interleaved_totals"]["hits"] > 0
    assert report["interleaved_totals"]["prior_hits"] == 0
    assert report["interleaved"] == "not exercised" and not report["equal"]


def test_one_sided_exception_hashed_at_source(monkeypatch):
    original = RebacQuerySet.count

    def broken(qs):
        if qs.actor() == A and app_settings.REBAC_ROW_SCOPE:
            raise ValueError("one-sided fault")
        return original(qs)

    monkeypatch.setattr(RebacQuerySet, "count", broken)
    report = sweep([Doc], [A, B], actions={Doc: ["read"]}, control=CONTROL, candidate=CANDIDATE)
    assert not report["equal"] and "one-sided fault" not in json.dumps(report)
    [cell] = [entry for entry in report["cells"] if not entry["equal"]]
    assert (cell["model"], cell["action"], cell["reader"]) == (Doc._meta.label, "read", str(A))
    assert len(cell["exceptions"]) == 3
    for exc in cell["exceptions"]:
        assert (exc["side"], exc["surface"], exc["class"]) == ("candidate", "count", "ValueError")
        assert len(exc["message_digest"]) == 64 and "message" not in exc


@pytest.mark.parametrize("times,issue", [(0, "missing"), (2, "duplicate")])
def test_candidate_visit_coverage(monkeypatch, times, issue):
    schedule = testing._schedule

    def repeat(keys, seed):
        for key, side in schedule(keys, seed):
            for _ in range(times if side == "candidate" else 1):
                yield key, side

    monkeypatch.setattr(testing, "_schedule", repeat)
    report = sweep([Doc], [A], actions={Doc: ["read"]}, control=CONTROL, candidate=CANDIDATE)
    [cell] = report["cells"]
    assert not report["equal"] and not cell["equal"]
    assert (cell["model"], cell["action"], cell["reader"]) == (Doc._meta.label, "read", str(A))
    assert set(cell["control"]) == {"cold", "warm", "interleaved"}
    assert f"{issue} candidate.interleaved" in cell["issues"]


@pytest.mark.parametrize("fault", ["check_access", "held", "held_many", "check_bulk_permissions"])
def test_each_point_api_has_its_own_baseline(monkeypatch, fault):
    local = backend()
    original = getattr(local, fault)
    seen = set()

    def read(*args, **kwargs):
        result = original(*args, **kwargs)
        if fault == "check_access":
            value = kwargs["resource"].resource_id
            seen.add(value)
            if app_settings.REBAC_ROW_SCOPE and value == "33":
                return CheckResult.conditional(("region",))
        elif fault == "check_bulk_permissions":
            ids = [item.resource.resource_id for item in args[0]]
            seen.update(ids)
            if app_settings.REBAC_ROW_SCOPE:
                # Denied and conditional are both false in a Boolean comparison.
                result[ids.index("33")] = CheckResult.conditional(("region",))
        else:
            seen.update(kwargs["ids"])
            held = result if fault == "held" else result["read"]
            assert "99" in held
            if app_settings.REBAC_ROW_SCOPE:
                held.remove("99")
        return result

    monkeypatch.setattr(local, fault, read)
    report = sweep([Doc], [A], actions={Doc: ["read"]}, control=CONTROL, candidate=CANDIDATE)
    [cell] = report["cells"]
    assert not report["equal"] and not cell["equal"]
    assert not cell["exceptions"]
    assert len(seen) == 5 and {"11", "22", "33", "99"} < seen
    assert {d["surface"] for d in cell["differences"]} == {fault}
    if fault in {"check_access", "check_bulk_permissions"}:
        assert all(len(d["changed"]) == 1 for d in cell["differences"])


def test_fallback_still_runs_both_sides_and_independent_counts(monkeypatch):
    original = RebacQuerySet.count
    calls = Counter()

    def count(qs):
        mode = app_settings.REBAC_ROW_SCOPE
        calls[mode] += 1
        return original(qs) + int(mode == "named")

    monkeypatch.setattr(RebacQuerySet, "count", count)
    # "named" falls back for an unfiltered queryset.
    report = sweep(
        [Doc], [A], actions={Doc: ["read"]}, control=CONTROL, candidate={"REBAC_ROW_SCOPE": "named"}
    )
    [cell] = report["cells"]
    assert calls == {False: 3, "named": 3}
    assert not report["equal"] and any("count disagrees" in issue for issue in cell["issues"])


def test_command_help_explains_configuration_refusals(capsys):
    with pytest.raises(SystemExit) as exit_info:
        call_command("rebac", "sweep", "--help")
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "REBAC_ENABLED=True" in help_text
    assert "identical values" in help_text and "requested and resolved values" in help_text


def test_command_refusal_summary_and_report(settings, tmp_path, monkeypatch):
    output = tmp_path / "sweep.json"
    args = ("rebac", "sweep", "--reader", str(A), "--output", str(output), "--seed", "17")
    settings.DEBUG = False
    with pytest.raises(CommandError, match="resets-kept-statements"):
        call_command(*args, "--candidate", "REBAC_ROW_SCOPE=true")
    assert not output.exists()
    stdout = StringIO()
    call_command(
        *args,
        "--model",
        Doc._meta.label,
        "--model",
        Folder._meta.label,
        "--model",
        FolderProfile._meta.label,
        "--candidate",
        "REBAC_ROW_SCOPE=named",
        "--i-know-this-resets-kept-statements",
        stdout=stdout,
    )
    report = json.loads(output.read_text())
    assert report["equal"] and len(report["cells"]) == 6
    assert "6 cells, 0 failed" in stdout.getvalue()
    assert report["seed"] == 17 and report["settings"]["candidate"] == {"REBAC_ROW_SCOPE": "named"}

    assert report["settings"]["control"] == CONTROL
    settings.DEBUG = True
    settings.REBAC_ACTOR_PROFILES = True
    with pytest.raises(CommandError, match="identical") as error:
        call_command(*args, "--candidate", "REBAC_ACTOR_PROFILES=true")
    assert "REBAC_ACTOR_PROFILES: control default -> True, candidate True -> True" in str(
        error.value
    )
    with pytest.raises(CommandError, match="REBAC_ENABLED=False on candidate"):
        call_command(*args, "--candidate", "REBAC_ENABLED=false")
    assert json.loads(output.read_text()) == report
    with pytest.raises(CommandError, match="requires"):
        call_command(*args, "--candidate", "REBAC_ROW_SCOPE=bad")
    with pytest.raises(CommandError, match="Sweep failed"):
        call_command(*args, "--candidate", "REBAC_ROW_SCOPE=true")
    report = json.loads(output.read_text())
    assert any(m["label"] == CodedFolder._meta.label and not m["actions"] for m in report["models"])
    # An enforced comparison that finds a difference still writes its report.
    check = backend().check_access

    def different(**kwargs):
        if app_settings.REBAC_ROW_SCOPE:
            return CheckResult.conditional(("region",))
        return check(**kwargs)

    monkeypatch.setattr(backend(), "check_access", different)
    with pytest.raises(CommandError, match="Sweep failed"):
        call_command(*args, "--model", Doc._meta.label, "--candidate", "REBAC_ROW_SCOPE=true")
    report = json.loads(output.read_text())
    assert not report["equal"] and len(report["cells"]) == 2
    assert all(cell["differences"] for cell in report["cells"])
    with pytest.raises(CommandError, match="Unknown REBAC setting"):
        call_command(*args, "--candidate", "REBAC_MISSPELLED=true")


def test_matching_exceptions_fail_and_messages_stay_off_disk(monkeypatch, tmp_path, settings):
    def broken(qs):
        raise ValueError("application detail")

    monkeypatch.setattr(RebacQuerySet, "count", broken)
    settings.DEBUG = True
    output = tmp_path / "sweep.json"
    with pytest.raises(CommandError, match="Sweep failed"):
        call_command(
            "rebac",
            "sweep",
            "--model",
            Folder._meta.label,
            "--reader",
            str(A),
            "--candidate",
            "REBAC_ROW_SCOPE=true",
            "--output",
            str(output),
        )
    [cell] = json.loads(output.read_text())["cells"]
    assert not cell["equal"] and len(cell["exceptions"]) == 6
    assert all(exc["class"] == "ValueError" and exc["message_digest"] for exc in cell["exceptions"])
    assert "application detail" not in output.read_text()
