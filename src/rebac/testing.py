"""Supported test helpers for projects that depend on the library."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from hashlib import sha256
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from django.db import connections, router

from . import backends
from .actors import ActorLike, to_subject_ref
from .backends.local import LocalBackend
from .evaluator import _scope_counts
from .resources import model_resource_type, to_object_ref
from .schema import parse_zed
from .schema.ast import Schema
from .types import CheckItem, ObjectRef

if TYPE_CHECKING:
    from .compile.read import _Policy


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
    from .models import active_relationship_model
    from .models.generation import SchemaGeneration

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


__all__ = ["assert_decisions", "count_scopes", "install_schema"]


type _Observation = tuple[str, str, str, str]
type _Arms = tuple[tuple[str, str], ...]
type _Rendered = tuple[_Observation, _Arms, tuple[str, ...]]


class _ScopeCounts:
    """One measurement. Only unclaimed renders need their text until context exit."""

    def __init__(self, using: str, unit: str | None) -> None:
        self._using = using
        self._unit = unit
        self._active = True
        self._pending: list[tuple[str, _Rendered]] = []
        self._events: list[tuple[str, _Rendered]] = []
        self._dispatched: Counter[_Observation] = Counter()
        self._rendered: Counter[_Observation] = Counter()
        self._no_scope: Counter[_Observation] = Counter()
        self._statements: Counter[str] = Counter(builds=0, hits=0, evictions=0)
        self._facts: Counter[tuple[str, str]] = Counter()

    @property
    def dispatched(self) -> Mapping[_Observation, int]:
        return MappingProxyType(self._dispatched)

    @property
    def rendered_not_sent(self) -> Mapping[_Observation, int]:
        return MappingProxyType(self._rendered)

    @property
    def no_scope(self) -> Mapping[_Observation, int]:
        return MappingProxyType(self._no_scope)

    @property
    def statements(self) -> Mapping[str, int]:
        return MappingProxyType(self._statements)

    @property
    def facts(self) -> Mapping[tuple[str, str], int]:
        return MappingProxyType(self._facts)

    def _fact(self, kind: str, *identity: Any) -> None:
        digest = sha256(json.dumps((self._using, *identity)).encode()).hexdigest()
        self._facts[kind, digest] += 1

    def _render(
        self, fragment: str, observation: _Observation, arms: _Arms = (), *, policy: _Policy
    ) -> None:
        resource, action, _, outcome = observation
        obstacles = (
            policy.row_plan((resource, action)).codes if outcome.startswith("compiled:") else ()
        )
        self._pending.append((fragment, (observation, arms, obstacles)))
        self._rendered[observation] += 1

    def _dispatch(
        self, execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        if self._pending and _scope_counts.get() is self:
            # One occurrence claims one render. Prefer the latest in case a
            # compile-only call previously produced the very same fragment.
            remaining: dict[str, int] = {}
            claimed = []
            for index in reversed(range(len(self._pending))):
                fragment, record = self._pending[index]
                key = record[0]
                if fragment not in remaining:
                    remaining[fragment] = sql.count(fragment)
                if remaining[fragment]:
                    remaining[fragment] -= 1
                    del self._pending[index]
                    self._rendered[key] -= 1
                    if not self._rendered[key]:
                        del self._rendered[key]
                    self._dispatched[key] += 1
                    claimed.append(record)
            if claimed:
                digest = sha256(sql.encode()).hexdigest()
                self._events.extend((digest, record) for record in reversed(claimed))
        return execute(sql, params, many, context)

    def json_lines(self) -> str:
        """Dispatched scopes, empty roots and facts, without SQL, binds or actor ids."""
        return (
            "".join(
                json.dumps(
                    {
                        "unit": self._unit,
                        "statement": digest,
                        "resource_type": resource_type,
                        "action": action,
                        "origin": origin,
                        "outcome": outcome,
                        "arms": [{"kind": kind, "label": label} for kind, label in arms],
                        **({"obstacles": obstacles} if outcome.startswith("compiled:") else {}),
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                )
                + "\n"
                for digest, (
                    (resource_type, action, origin, outcome),
                    arms,
                    obstacles,
                ) in self._events
            )
            + "".join(
                json.dumps(
                    {
                        "unit": self._unit,
                        "resource_type": resource_type,
                        "action": action,
                        "origin": origin,
                        "outcome": outcome,
                        "count": count,
                    },
                    sort_keys=True,
                )
                + "\n"
                for (resource_type, action, origin, outcome), count in sorted(
                    self._no_scope.items()
                )
                if outcome == "empty"
            )
            + "".join(
                json.dumps(
                    {"unit": self._unit, "fact": kind, "digest": digest, "count": count},
                    sort_keys=True,
                )
                + "\n"
                for (kind, digest), count in sorted(self._facts.items())
            )
        )


@contextmanager
def count_scopes(*, using: str = "default", unit: str | None = None) -> Iterator[_ScopeCounts]:
    """Observe scope dispatches, unused renders, other paths and statement reuse."""
    counts = _ScopeCounts(using, unit)
    with _scope_counts.set(counts), connections[using].execute_wrapper(counts._dispatch):
        try:
            yield counts
        finally:
            counts._active = False
            counts._pending.clear()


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
    from itertools import product
    from statistics import median
    from time import perf_counter

    from django.db import connections
    from django.test import override_settings

    from .compile import read

    names = list(mechanisms)
    report: list[dict[str, Any]] = []
    baseline: Any = None
    for values in product(*(mechanisms[name] for name in names)):
        chosen = dict(zip(names, values, strict=True))
        with override_settings(**chosen):
            read.reset()
            result = run()
            statements: list[str] = []

            def capture(
                execute: Callable[..., Any],
                sql: str,
                params: Any,
                many: bool,
                context: Any,
                seen: list[str] = statements,
            ) -> Any:
                seen.append(sql)
                return execute(sql, params, many, context)

            with connections[using].execute_wrapper(capture):
                run()
            times = []
            for _ in range(repeats):
                started = perf_counter()
                run()
                times.append((perf_counter() - started) * 1000)
        read.reset()
        row: dict[str, Any] = {
            "settings": chosen,
            "statements": len(statements),
            "sql_kb": round(sum(len(sql) for sql in statements) / 1024, 1),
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
    header += ["statements", "sql_kb", "ms", "best_ms", "result"]
    lines = [header]
    for row in report:
        cells = [str(row["settings"][name]) for name in names]
        cells += [str(row[key]) for key in ("statements", "sql_kb", "ms", "best_ms")]
        result = str(row["result"])
        if "lost" in row:
            result += f" (lost {row['lost']}, gained {row['gained']})"
        lines.append([*cells, result])
    widths = [max(len(line[index]) for line in lines) for index in range(len(header))]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip()
        for line in lines
    )
