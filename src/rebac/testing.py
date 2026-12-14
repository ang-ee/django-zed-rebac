"""Supported test helpers for projects that depend on the library."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from itertools import product
from random import Random
from statistics import median
from time import perf_counter
from typing import Any, Literal, TypedDict
from unittest.mock import patch
from uuid import UUID

from django.apps import apps
from django.db import connections, router
from django.db.models import Model
from django.test import override_settings

from . import backends
from ._id import resource_id_attr
from .actors import ActorLike, enforcing, to_subject_ref
from .backends import local
from .backends.local import LocalBackend
from .codec import identity_codec
from .compile import read
from .compile.conditions import CaveatVerdicts
from .conf import _wrongly_typed, app_settings
from .evaluator import evaluator_scope
from .field_visibility import gated_actions
from .models import SchemaDefinition, active_relationship_model
from .models.generation import SchemaGeneration
from .resources import model_resource_type, stores_rows, to_object_ref
from .schema import parse_zed
from .schema.ast import Schema
from .schema.serialization import digest
from .types import CheckItem, ObjectRef, SubjectRef


def install_schema(
    schema: Schema | str, *, backend: LocalBackend | None = None, using: str | None = None
) -> LocalBackend:
    """Make ``backend`` the active backend with ``schema``.

    ``schema`` is a parsed ``Schema`` or ``.zed`` text; it is installed as a
    manual schema, so the stored schema tables are not read. ``backend``
    defaults to a new ``LocalBackend``. After the call ``rebac.backend()``
    returns that instance in this process, and permissions on ``using`` (the
    relationship write alias by default) are decided from the rows already
    stored. ``rebac.backends.reset_backend()`` undoes the installation; call
    it in the test's teardown.
    """
    backends.reset_backend()
    local = backend if backend is not None else LocalBackend()
    local.set_schema(parse_zed(schema) if isinstance(schema, str) else schema)
    backends._backend = local
    alias = using or router.db_for_write(active_relationship_model())
    # A flushed test database (TransactionTestCase) loses the migration's row.
    SchemaGeneration.objects.using(alias).get_or_create(pk=1, defaults={"revision": ""})
    return local


def _member(value: Any, resource_type: str) -> ObjectRef:
    """An expected ``accessible`` member: a wire id of ``resource_type``, an ObjectRef or a resource."""
    if isinstance(value, str):
        return ObjectRef(resource_type, value)
    return value if isinstance(value, ObjectRef) else to_object_ref(value)


def assert_decisions(
    checks: Iterable[tuple[ActorLike, str, Any, bool]] = (),
    accessible: Iterable[tuple[ActorLike, str, Any, Iterable[Any]]] = (),
) -> None:
    """Assert a decision table against the active backend, naming every cell that differs.

    ``checks`` rows are ``(subject, action, resource, allowed)``: ``subject`` is
    any ``ActorLike``, ``resource`` an ``ObjectRef`` or anything
    ``to_object_ref`` resolves, and ``allowed`` whether the check allows (a
    conditional answer does not). They are decided in one
    ``check_bulk_permissions`` call. ``accessible`` rows are
    ``(subject, action, resource_type, ids)``: ``resource_type`` is a type name
    or a resource model, and ``ids`` the complete set ``accessible`` answers,
    as wire ids of that type, ``ObjectRef``s or resource instances; they are
    compared as ``ObjectRef``s, so another type's object never matches. One
    ``AssertionError`` lists every row whose answer differs, with the expected
    and the actual answer (a check's ``PermissionResult``).
    """
    active = backends.backend()
    rows = [
        (to_subject_ref(s), a, r if isinstance(r, ObjectRef) else to_object_ref(r), allowed)
        for s, a, r, allowed in checks
    ]
    answers = active.check_bulk_permissions(CheckItem(s, a, r) for s, a, r, _ in rows)
    failures = [
        f"{s} {a} {r}: expected {allowed}, got {answer.result}"
        for (s, a, r, allowed), answer in zip(rows, answers, strict=True)
        if bool(answer) != allowed
    ]
    for actor, action, target, ids in accessible:
        subject = to_subject_ref(actor)
        resource_type = target if isinstance(target, str) else model_resource_type(target)
        if resource_type is None:
            raise TypeError(f"{target!r} is not a resource type or a resource model")
        expected = {_member(i, resource_type) for i in ids}
        found = active.accessible(subject=subject, action=action, resource_type=resource_type)
        actual = {ObjectRef(resource_type, i) for i in found}
        if actual != expected:
            failures.append(
                f"{subject} {action} {resource_type}: "
                f"expected {sorted(map(str, expected))}, got {sorted(map(str, actual))}"
            )
    if failures:
        raise AssertionError("\n".join([f"{len(failures)} decision(s) differ:", *failures]))


__all__ = ["assert_decisions", "install_schema", "sweep"]


@contextmanager
def _capture(*aliases: str) -> Iterator[dict[str, int]]:
    """Count Django's statements without retaining SQL or bound values."""
    totals = {"statements": 0, "sql_bytes": 0}

    def capture(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        totals["statements"] += 1
        totals["sql_bytes"] += len(sql.encode("utf-8"))
        return execute(sql, params, many, context)

    with ExitStack() as stack:
        for alias in dict.fromkeys(aliases):
            stack.enter_context(connections[alias].execute_wrapper(capture))
        yield totals


type _Key = tuple[type[Model], str, SubjectRef]
type _Answers = dict[str, Any]
type _Cell = dict[str, Any]


class _ModelReport(TypedDict):
    label: str
    resource_type: str
    actions: list[str]
    database: str


class _SweepReport(TypedDict):
    equal: bool
    seed: int
    database: str
    policy_revision: str | None
    policy_revision_end: str | None
    relationship_generation: int
    relationship_generation_end: int
    settings: dict[str, dict[str, Any]]
    models: list[_ModelReport]
    order: list[dict[str, Any]]
    cells: list[_Cell]
    issues: list[str]
    totals: dict[str, int]
    interleaved: Literal["exercised", "not exercised"]
    interleaved_totals: dict[str, int]


def _effective_settings(sides: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    names = sorted(sides["control"].keys() | sides["candidate"].keys())
    # Validate before sending any setting_changed signals, including for names
    # Django itself might act on. Resolve omitted values from the same project.
    for side, overrides in sides.items():
        for name, value in overrides.items():
            try:
                problem = _wrongly_typed(name, value)
            except KeyError as exc:
                raise ValueError(f"Unknown REBAC setting {name!r} on {side}.") from exc
            if problem is not None:
                raise ValueError(f"{side} {name} requires {problem.expected}.")
    effective = {}
    disabled = []
    for side, overrides in sides.items():
        with override_settings(**overrides):
            if not enforcing():
                disabled.append(side)
            effective[side] = {name: getattr(app_settings, name) for name in names}
    if disabled:
        raise ValueError(
            f"Cannot sweep with REBAC_ENABLED=False on {' and '.join(disabled)}. "
            "Unenforced reads do not compile permission statements."
        )
    if effective["control"] == effective["candidate"]:
        lines = ["Control and candidate resolve to identical settings."]
        if not names:
            lines.append("Neither side overrides a setting.")
        for name in names:
            values = []
            for side, overrides in sides.items():
                requested = repr(overrides[name]) if name in overrides else "default"
                values.append(f"{side} {requested} -> {effective[side][name]!r}")
            lines.append(f"{name}: {', '.join(values)}")
        raise ValueError("\n".join(lines))
    return effective


class _Reuse:
    """Observe the compiler's choice to call build or return a kept answer.

    A hit can be a constant False. Neither the value nor the change in cache
    size distinguishes a build, an eviction and a hit. Watch the actual build
    callback, including for statements ineligible for keeping.
    """

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self._first: dict[tuple[Any, ...], int] = {}
        self._step = 0

    def start(self, *, new_pass: bool) -> None:
        if new_pass:
            self._first.clear()
        self._step += 1
        self.counts = {"compiles": 0, "hits": 0, "prior_hits": 0}

    @contextmanager
    def observe(self) -> Iterator[None]:
        original = read._Operation.statement

        def measured(
            operation: read._Operation,
            key: tuple[Any, ...],
            verdicts: CaveatVerdicts,
            build: Callable[[], Any],
            *,
            allow_keep: bool = True,
        ) -> read._Kept | bool:
            identity = (operation.shape, key)
            built = False

            def counted() -> Any:
                nonlocal built
                built = True
                self.counts["compiles"] += 1
                self._first[identity] = self._step
                return build()

            result = original(operation, key, verdicts, counted, allow_keep=allow_keep)
            if not built:
                self.counts["hits"] += 1
                # A reset or eviction forces another build. A hit from that
                # build in the same reading cannot prove reuse across steps.
                if self._first.setdefault(identity, self._step) < self._step:
                    self.counts["prior_hits"] += 1
            return result

        with patch.object(read._Operation, "statement", measured):
            yield


def _failure(exc: Exception, surface: str) -> dict[str, str]:
    return {"surface": surface, "class": type(exc).__qualname__, "message_digest": digest(str(exc))}


def _pools(
    model: type[Model], target: _ModelReport, schema: Schema, using: str
) -> dict[str, set[str]]:
    alias = target["database"]
    codec = identity_codec(model)
    rows = (
        model._base_manager.using(alias).order_by().values_list(resource_id_attr(model), flat=True)
    )
    table = {codec.wire(value, using=alias) for value in rows.iterator()}
    missing: set[str] = set()
    for named, column in read._named_parts(target["resource_type"], schema=schema, using=using):
        missing.update(
            value
            for value in named.order_by().values_list(column, flat=True).distinct().iterator()
            if value not in table
        )
    synthetic: set[str] = set()
    numeric = codec.is_canonical("0", using=alias)
    for number in range(len(table) + len(missing) + 1):
        value = str(number) if numeric else str(UUID(int=number))
        if value not in table and value not in missing and codec.is_canonical(value, using=alias):
            synthetic.add(value)
            break
    return {"outside_result": table, "no_row": missing, "synthetic": synthetic}


def _difference_ids(surface: str, before: Any, after: Any) -> dict[str, list[str]]:
    changed: list[str] = []
    if surface in {"check_access", "check_bulk_permissions"}:
        removed = [value for value in before if before[value].allowed and not after[value].allowed]
        added = [value for value in before if after[value].allowed and not before[value].allowed]
        changed = [
            value
            for value in before
            if before[value] != after[value] and before[value].allowed == after[value].allowed
        ]
    elif surface in {"rows", "distinct"}:
        removed = list((before - after).elements())
        added = list((after - before).elements())
    else:
        removed, added = before - after, after - before
    return {
        "added": sorted(map(digest, added)),
        "removed": sorted(map(digest, removed)),
        "changed": sorted(map(digest, changed)),
    }


def _schedule(keys: Iterable[_Key], seed: int) -> Iterator[tuple[_Key, str]]:
    """Rotate the candidate group past both neighbouring controls where possible."""
    groups: dict[type[Model], list[str]] = {}
    actors: dict[SubjectRef, None] = {}
    for model, action, subject in keys:
        names = groups.setdefault(model, [])
        if action not in names:
            names.append(action)
        actors[subject] = None
    rng = Random(seed)
    pairs: list[tuple[type[Model], str]] = []
    models = rng.sample(list(groups), len(groups))
    for model in sorted(models, key=lambda m: -len(groups[m])):
        names = groups[model]
        pairs.extend((model, name) for name in rng.sample(names, len(names)))
    readers = rng.sample(list(actors), len(actors))
    width = len(pairs)
    longest = max(map(len, groups.values()), default=0)
    shift = min(longest + 1, (width + 1) // 2)
    for step in range(width * len(readers)):
        # With two readers, rotate only once midway through. Otherwise
        # the same reader would run twice at every side change.
        if len(readers) == 2:
            j, i = divmod(step, width)
            if j and width == 2:
                i = 1 - i
        else:
            i, j = divmod(step, len(readers))
        yield (*pairs[i], readers[j]), "control"
        yield (*pairs[(i + shift) % width], readers[j - 1]), "candidate"


class _Sweep:
    def __init__(self, sides: dict[str, dict[str, Any]], seed: int) -> None:
        self.sides = sides
        self.settings = _effective_settings(sides)
        self.seed = seed
        self.sampling = Random(seed)
        self.active = backends.backend()
        self.using = active_relationship_model().objects.db
        self.generation = local._relationship_generation
        self.snapshot = self.active._schema_snapshot()
        self.targets: dict[type[Model], _ModelReport] = {}
        self.cells: dict[_Key, _Cell] = {}
        self.by_model: dict[type[Model], list[_Key]] = {}
        self.order: list[dict[str, Any]] = []
        self.issues: list[str] = []
        self.samples: dict[_Key, tuple[str, ...]] = {}
        self.first: dict[_Key, _Answers] = {}
        self.reuse = _Reuse()

    def select(
        self,
        models: Iterable[type[Model]] | None,
        readers: Iterable[ActorLike],
        actions: Mapping[type[Model], Iterable[str]] | None,
    ) -> None:
        """Freeze the expected cells before either side can influence coverage."""
        schema = self.snapshot.schema
        subjects = sorted(map(to_subject_ref, readers), key=str)
        selected = {model: sorted(names) for model, names in (actions or {}).items()}
        if models is None:
            models = (m for m in apps.get_models() if stores_rows(m) and model_resource_type(m))
        for model in sorted(models, key=lambda m: m._meta.label):
            label = model._meta.label
            resource_type = model_resource_type(model)
            if resource_type is None:
                raise ValueError(f"{label} has no resource type")
            definition = schema.get_definition(resource_type)
            if definition is None:
                names = []
                self.issues.append(f"{label} has no definition")
            elif model in selected:
                names = selected[model]
            else:
                gates = gated_actions(model, definition, "read") | gated_actions(
                    model, definition, "write"
                )
                names = sorted(p.name for p in definition.permissions if p.name not in gates)
            self.targets[model] = {
                "label": label,
                "resource_type": resource_type,
                "actions": names,
                "database": model._default_manager.db,
            }
            if not names or not subjects:
                self.issues.append(f"{label} has no cells")
            for action in names:
                for subject in subjects:
                    key = model, action, subject
                    if key in self.cells:
                        self.cells[key]["issues"].append("duplicate cell")
                        continue
                    self.by_model.setdefault(model, []).append(key)
                    self.cells[key] = {
                        "model": label,
                        "resource_type": resource_type,
                        "action": action,
                        "reader": str(subject),
                        "control": {},
                        "candidate": {},
                        "strata": {},
                        "issues": [],
                        "exceptions": [],
                        "differences": [],
                    }
                    if schema.get_permission(resource_type, action) is None:
                        self.cells[key]["issues"].append("missing permission")

    def sample(self, key: _Key, inside: set[str], pools: dict[str, set[str]]) -> None:
        chosen: list[str] = []
        for name, pool in {"in_result": inside, **pools}.items():
            values = sorted(pool - inside if name == "outside_result" else pool)
            if len(values) > 8:
                values = sorted(self.sampling.sample(values, 8))
            self.cells[key]["strata"][name] = [digest(value) for value in values] or "absent"
            chosen.extend(values)
        self.samples[key] = tuple(chosen)

    def answers(
        self,
        key: _Key,
        side: str,
        phase: str,
        pools: dict[str, set[str]] | None,
    ) -> _Answers:
        model, action, subject = key
        target = self.targets[model]
        resource_type = target["resource_type"]
        alias = target["database"]
        answers: _Answers = {}

        def ask(surface: str, call: Callable[[], Any]) -> None:
            try:
                answers[surface] = call()
            except Exception as exc:
                self.cells[key]["exceptions"].append(
                    {"side": side, "phase": phase, **_failure(exc, surface)}
                )

        def scoped() -> Any:
            manager: Any = model._default_manager
            return manager.with_actor(subject).with_action(action).using(alias).order_by()

        def ids(*, distinct: bool) -> Counter[str]:
            projection = scoped().values_list(resource_id_attr(model), flat=True)
            codec = identity_codec(model)
            return Counter(
                codec.wire(value, using=alias)
                for value in (projection.distinct() if distinct else projection)
            )

        ask("rows", lambda: ids(distinct=False))
        ask("distinct", lambda: ids(distinct=True))
        # Counting the iterated queryset would only measure its result cache.
        ask("count", lambda: scoped().count())
        if pools is not None:
            self.sample(key, set(answers.get("rows", ())), pools)
        sample = self.samples.get(key, ())
        items = [CheckItem(subject, action, ObjectRef(resource_type, value)) for value in sample]
        ask(
            "check_access",
            lambda: {
                item.resource.resource_id: self.active.check_access(
                    subject=subject, action=action, resource=item.resource
                )
                for item in items
            },
        )
        candidates: dict[str, Any] = dict(
            subject=subject, resource_type=resource_type, ids=sample, using=self.using
        )
        ask("held", lambda: set(self.active.held(action=action, **candidates)))

        def many() -> set[str]:
            by_action = self.active.held_many(actions=(action,), **candidates)
            if set(by_action) != {action}:
                raise ValueError("held_many returned unexpected actions")
            return set(by_action[action])

        ask("held_many", many)
        ask(
            "check_bulk_permissions",
            lambda: dict(zip(sample, self.active.check_bulk_permissions(items), strict=True)),
        )
        return answers

    def visit(
        self,
        key: _Key,
        side: str,
        phase: str,
        pools: dict[str, set[str]] | None = None,
    ) -> None:
        cell = self.cells[key]
        if phase in cell[side]:
            cell["issues"].append(f"duplicate {side}.{phase}")
        self.reuse.start(
            new_pass=phase == "cold" or (phase == "interleaved" and len(self.order) == 1)
        )
        with _capture(
            self.using, self.targets[key[0]]["database"], SchemaDefinition.objects.db
        ) as sql:
            answers = self.answers(key, side, phase, pools)
        reading: dict[str, Any] = {**sql, **self.reuse.counts, "count": answers.get("count")}
        cell[side][phase] = reading
        for surface in ("rows", "distinct"):
            reading[surface] = answers[surface].total() if surface in answers else None
        if "rows" in answers and "distinct" in answers:
            if answers["rows"] != answers["distinct"] or reading["rows"] != len(answers["rows"]):
                cell["issues"].append(f"{side}.{phase} multiset disagrees with distinct ids")
            else:
                # Keep one copy of a large reference result until replay.
                answers["distinct"] = answers["rows"]
        if "count" in answers and "rows" in answers and reading["count"] != reading["rows"]:
            cell["issues"].append(f"{side}.{phase} count disagrees with rows")

        if side == "control" and phase == "cold":
            self.first[key] = answers
            return
        baseline = self.first.get(key, {})
        for surface in sorted(answers.keys() & baseline.keys()):
            before, after = baseline[surface], answers[surface]
            if before == after:
                continue
            if surface == "count":
                cell["issues"].append(f"{side}.{phase} count differs from control.cold")
                continue
            cell["differences"].append(
                {
                    "side": side,
                    "phase": phase,
                    "surface": surface,
                    **_difference_ids(surface, before, after),
                }
            )

    def paired(self, model: type[Model], keys: list[_Key]) -> None:
        try:
            pools = _pools(model, self.targets[model], self.snapshot.schema, self.using)
        except Exception as exc:
            pools = {}
            for key in keys:
                self.cells[key]["exceptions"].append(_failure(exc, "sampling"))
        for key in keys:
            for side, overrides in self.sides.items():
                with override_settings(**overrides):
                    read.reset()
                    with evaluator_scope():
                        self.visit(key, side, "cold", pools if side == "control" else None)
                    with evaluator_scope():
                        self.visit(key, side, "warm")

    def run(self) -> _SweepReport:
        indices = {key: index for index, key in enumerate(self.cells)}
        try:
            with self.reuse.observe():
                for model, keys in self.by_model.items():
                    self.paired(model, keys)
                with evaluator_scope():
                    for key, side in _schedule(self.cells, self.seed):
                        self.order.append({"cell": indices[key], "side": side})
                        with override_settings(**self.sides[side]):
                            self.visit(key, side, "interleaved")
        finally:
            read.reset()
        return self.report()

    def report(self) -> _SweepReport:
        end = backends.backend()._schema_snapshot().revision
        generation = local._relationship_generation
        if end != self.snapshot.revision:
            self.issues.append("policy revision changed")
        if generation != self.generation:
            self.issues.append("relationship generation changed")
        if not self.cells:
            self.issues.append("no cells")
        fields: list[str] = ["compiles", "hits", "prior_hits", "statements", "sql_bytes"]
        totals = dict.fromkeys(fields, 0)
        interleaved = dict.fromkeys(fields, 0)
        for cell in self.cells.values():
            cell["totals"] = dict.fromkeys(fields, 0)
            for side in self.sides:
                for phase in ("cold", "warm", "interleaved"):
                    if phase not in cell[side]:
                        cell["issues"].append(f"missing {side}.{phase}")
                        continue
                    for name in fields:
                        value = cell[side][phase][name]
                        totals[name] += value
                        cell["totals"][name] += value
                        if phase == "interleaved":
                            interleaved[name] += value
            cell["equal"] = not (cell["issues"] or cell["exceptions"] or cell["differences"])
        if not interleaved["prior_hits"]:
            self.issues.append("interleaved reuse not exercised")
        return {
            "equal": not self.issues and all(cell["equal"] for cell in self.cells.values()),
            "seed": self.seed,
            "database": self.using,
            "policy_revision": self.snapshot.revision,
            "policy_revision_end": end,
            "relationship_generation": self.generation,
            "relationship_generation_end": generation,
            "settings": self.settings,
            "models": list(self.targets.values()),
            "order": self.order,
            "cells": list(self.cells.values()),
            "issues": self.issues,
            "totals": totals,
            "interleaved": "exercised" if interleaved["prior_hits"] else "not exercised",
            "interleaved_totals": interleaved,
        }


def sweep(
    models: Iterable[type[Model]] | None = None,
    readers: Iterable[ActorLike] = (),
    *,
    control: Mapping[str, Any],
    candidate: Mapping[str, Any],
    actions: Mapping[type[Model], Iterable[str]] | None = None,
    seed: int = 0,
) -> _SweepReport:
    """Compare distinct, enforced configurations on every model, action and reader.

    For tests and benchmarks only. This overrides process settings and resets
    kept statements. Keep the fixture at rest. Both sides must resolve to
    REBAC_ENABLED=True and differ in at least one effective setting.
    By default the sweep covers every stored resource model and all its
    non-field permissions. Check report["equal"] even when answers match.
    Missing observations, unexercised reuse and matching exceptions fail too.
    """
    run = _Sweep({"control": dict(control), "candidate": dict(candidate)}, seed)
    run.select(models, readers, actions)
    return run.run()


def compare_mechanisms(
    run: Callable[[], Any],
    mechanisms: Mapping[str, Sequence[Any]],
    *,
    repeats: int = 5,
    using: str = "default",
) -> list[dict[str, Any]]:
    """Run one read under every combination of library settings and report each one's cost and result.

    ``mechanisms`` maps a setting (``"REBAC_ACTOR_PROFILES"``,
    ``"REBAC_STRUCTURAL_PREFETCH"``) to the values to try; the first value of
    each is the baseline. ``run`` performs the read and returns what it read,
    as something comparable: a list of ids, a mapping, a GraphQL data dict.

    Each combination is run once to warm it and then ``repeats`` times. A row
    of the report holds the settings, the statements and SQL size of one run,
    the median and best time, and whether the result equals the baseline's.
    For two sets, lists or mappings it also says how many items were lost and
    gained. The baseline is the first row.

    It changes settings and clears the library's kept statements, so it is for
    a test or a benchmark, never a running application.
    """
    names = list(mechanisms)
    report: list[dict[str, Any]] = []
    baseline: Any = None
    for values in product(*(mechanisms[name] for name in names)):
        chosen = dict(zip(names, values, strict=True))
        with override_settings(**chosen):
            read.reset()
            result = run()
            with _capture(using) as sql:
                run()
            times = []
            for _ in range(repeats):
                started = perf_counter()
                run()
                times.append((perf_counter() - started) * 1000)
        read.reset()
        row: dict[str, Any] = {
            "settings": chosen,
            **sql,
            "ms": round(median(times), 1),
            "best_ms": round(min(times), 1),
        }
        if not report:
            baseline = result
            row["result"] = "baseline"
        else:
            row["result"] = "same" if result == baseline else "differs"
            if result != baseline:
                row.update(_difference(baseline, result))
        report.append(row)
    return report


def _difference(before: Any, after: Any) -> dict[str, int]:
    """How many items a result lost and gained, where both are collections of the same kind."""

    def items(value: Any) -> set[Any] | None:
        try:
            if isinstance(value, Mapping):
                return {(key, repr(item)) for key, item in value.items()}
            if isinstance(value, (list, tuple, set, frozenset)):
                return {repr(item) for item in value}
        except TypeError:
            return None
        return None

    old, new = items(before), items(after)
    if old is None or new is None:
        return {}
    return {"lost": len(old - new), "gained": len(new - old)}


def format_mechanisms(report: Sequence[Mapping[str, Any]]) -> str:
    """``compare_mechanisms``'s report as a text table."""
    names = list(report[0]["settings"]) if report else []
    header = [name.removeprefix("REBAC_").lower() for name in names]
    header += ["statements", "sql_bytes", "ms", "best_ms", "result"]
    lines = [header]
    for row in report:
        cells = [str(row["settings"][name]) for name in names]
        cells += [str(row[key]) for key in ("statements", "sql_bytes", "ms", "best_ms")]
        result = str(row["result"])
        if "lost" in row:
            result += f" (lost {row['lost']}, gained {row['gained']})"
        lines.append([*cells, result])
    widths = [max(len(line[index]) for line in lines) for index in range(len(header))]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip()
        for line in lines
    )
