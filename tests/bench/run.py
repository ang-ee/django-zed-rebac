"""Build and observe a policy: ``python -m tests.bench.run build|read|census|cost|smoke``.

    export DJANGO_SETTINGS_MODULE=tests.settings_bench
    export REBAC_TEST_POSTGRES_URL=postgresql://…/bench        # an empty database
    python -m tests.bench.run build --size medium
    python -m tests.bench.run read --actor heavy,light --scenario inbox,selected --mechanism today,all

``read`` prints, for each scenario, actor and mechanism: the rows read, the
statements and their SQL size, the wall time (median of ``--repeats``), and on
PostgreSQL the planning and execution time and the planner's memory, summed
over the statements. ``census`` says, per model, whether its read permission can
be written as row conditions and how many relations it reaches. ``smoke`` builds
the tiny size, runs every scenario and sweeps every stored resource model's
non-field permissions under the same mechanisms. It fails on any difference (in-memory SQLite).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from statistics import median
from time import perf_counter
from typing import Any
from unittest.mock import patch

CONTROLS = {
    "REBAC_EVEN_EXCLUSION_FACTS": False,
    "REBAC_CONSTANT_ARM_REACH": False,
    "REBAC_CHECK_ROW_SCOPE": False,
}

MECHANISMS: dict[str, dict[str, Any]] = {
    "today": {},
    "structural": {"REBAC_STRUCTURAL_PREFETCH": True},
    "rows": {"REBAC_ROW_SCOPE": True},
    "named": {"REBAC_ROW_SCOPE": "named"},
    "keys": {"REBAC_ROW_SCOPE": "keys"},
    "keys-reach": {
        "REBAC_ROW_SCOPE": "keys",
        "REBAC_CONSTANT_ARM_REACH": True,
        "REBAC_EVEN_EXCLUSION_FACTS": True,
        "REBAC_CHECK_ROW_SCOPE": True,
    },
    "walk": {"REBAC_BOUNDED_WALK": "decide"},
    "trusted": {"REBAC_TRUSTED_IDS": True},
    "noprofile": {"REBAC_ACTOR_PROFILES": False},
    "reach": {"REBAC_CONSTANT_ARM_REACH": True},
    "even": {"REBAC_EVEN_EXCLUSION_FACTS": True},
    "even-reach": {"REBAC_EVEN_EXCLUSION_FACTS": True, "REBAC_CONSTANT_ARM_REACH": True},
    "check-scope": {
        "REBAC_CHECK_ROW_SCOPE": True,
        "REBAC_EVEN_EXCLUSION_FACTS": True,
        "REBAC_CONSTANT_ARM_REACH": True,
    },
    # Django's own queries: nothing enforced, so every actor reads every row.
    "plain": {"REBAC_ENABLED": False},
    "all": {
        "REBAC_CONSTANT_ARM_REACH": True,
        "REBAC_EVEN_EXCLUSION_FACTS": True,
        "REBAC_STRUCTURAL_PREFETCH": True,
        "REBAC_ROW_SCOPE": True,
        "REBAC_BOUNDED_WALK": "decide",
        "REBAC_TRUSTED_IDS": True,
    },
}


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    build.add_argument("--size", default="small")
    build.add_argument("--echo", action="store_true")
    build.add_argument("--presence", choices=("empty", "sparse", "full"))
    build.add_argument("--minimum-read-rows", type=int, default=0)
    read = commands.add_parser("read")
    read.add_argument("--size", default="small", help="the size the database was built at")
    read.add_argument("--scenario", default="")
    read.add_argument("--actor", default="heavy,light,admin")
    read.add_argument("--mechanism", default="today")
    read.add_argument("--repeats", type=int, default=5)
    read.add_argument(
        "--explain", action="store_true", help="planning, execution and planner memory (PostgreSQL)"
    )
    read.add_argument(
        "--uncommitted",
        action="store_true",
        help="read inside a transaction that has written a relationship and not committed it",
    )
    read.add_argument("--json", default="")
    commands.add_parser("smoke")
    census = commands.add_parser("census")
    census.add_argument("--size", default="small")
    census.add_argument("--actor", default="light")
    census.add_argument("--json", default="")
    cost = commands.add_parser("cost", help="fresh-process and warm costs of every guarded type")
    cost.add_argument("--size", default="small")
    cost.add_argument("--presence", choices=("empty", "sparse", "full"), default="full")
    cost.add_argument("--minimum-read-rows", type=int, default=50)
    cost.add_argument("--build", action="store_true", help="populate a new, empty database first")
    cost.add_argument("--actor", default="light", choices=("light", "heavy", "admin", "outsider"))
    cost.add_argument(
        "--types", default="", help="comma-separated type names; default all read types"
    )
    cost.add_argument("--operations", default="list,count,held_many,point")
    cost.add_argument(
        "--parent-matrix",
        action="store_true",
        help="parent reads across policies, sizes, layouts and bindings",
    )
    cost.add_argument(
        "--policies", default="synthetic,angee", help="policies for --parent-matrix, in order"
    )
    cost.add_argument(
        "--layouts",
        default="denormalized,registry",
        help="layouts for --parent-matrix, in order",
    )
    cost.add_argument("--output", required=True)
    cost.add_argument("--operation-timeout", type=float, default=60)
    cost.add_argument(
        "--empty-held-timeout",
        type=float,
        default=8,
        help="bound the 50-missing-id fallback on empty tables",
    )
    cost.add_argument("--jobs", type=int, choices=range(1, 5), default=1)
    cost.add_argument("--save-sql", action="store_true")
    cost.add_argument("--save-plans", action="store_true", help="retain the full EXPLAIN samples")
    cost.add_argument(
        "--execute-sqlite",
        action="store_true",
        help="execute SQLite cold and warm API reads instead of stopping at compilation",
    )
    cost.add_argument(
        "--operation-plans",
        action="store_true",
        help="explain captured statements on the operation connection, without isolated replay",
    )
    cost.add_argument("--matrix", action="store_true", help="run both policies on existing servers")
    cost.add_argument("--pg16", help="PostgreSQL 16 server URL; creates only new bench_* databases")
    cost.add_argument("--pg18", help="PostgreSQL 18 server URL; creates only new bench_* databases")
    cost.add_argument("--bindings", default="client,server", help="matrix bindings, in order")
    cost.add_argument("--postgres-only", action="store_true", help="omit the SQLite matrix")
    cost.add_argument("--sizes", default="small,medium", help="matrix sizes, in order")
    cost.add_argument("--resume", action="store_true", help="skip complete matrix cells")
    cost.add_argument(
        "--focused-medium",
        action="store_true",
        help="small everywhere; selected medium and private cells on PG18",
    )
    arguments = parser.parse_args()

    if arguments.command == "cost" and (arguments.matrix or arguments.parent_matrix):
        from tests.bench import matrix

        if arguments.parent_matrix:
            matrix.parent_reads(arguments)
        else:
            matrix.run(arguments)
        return

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings_bench")
    import django

    django.setup()
    from django.conf import settings
    from django.core.management import call_command

    from rebac.testing import install_schema
    from tests.bench import data
    from tests.benchapp import models as standins

    if arguments.command == "cost":
        # DEBUG's rendered query log adapts the giant SQL a second time.
        settings.DEBUG = False
    from django.db import connection

    connection_options = None
    if arguments.command == "cost" and connection.vendor == "postgresql":
        connection_options = connection.settings_dict["OPTIONS"].get("options", "")
        # The read deadline must not cancel fixture loading or migrations.
        connection.settings_dict["OPTIONS"]["options"] = (
            connection_options + " -c statement_timeout=120s"
        )
    connection.ensure_connection()
    threshold = None
    if connection.vendor == "postgresql":
        threshold = connection.connection.prepare_threshold
        # Django migrations can send multiple commands in one execute.
        connection.connection.prepare_threshold = None
    # The stand-ins have no migrations and refer to content types: those tables come first.
    for app in ("contenttypes", "auth", "rebac"):
        call_command("migrate", app, verbosity=0)
    call_command("migrate", run_syncdb=True, verbosity=0)
    if connection.vendor == "postgresql":
        connection.connection.prepare_threshold = threshold
    install_schema(standins.POLICY)
    if arguments.command == "smoke":
        from rebac.testing import sweep

        bench = data.load(settings.REBAC_BENCH_POLICY, "tiny")
        data.build(bench)
        everything = argparse.Namespace(
            scenario="",
            actor="heavy,light,outsider,admin",
            mechanism="today,keys,keys-reach,reach,even,even-reach,all",
            repeats=1,
            explain=False,
            uncommitted=False,
        )
        failed = [row for row in reads(bench, everything) if "error" in row or row["same"] is False]
        readers = [bench.actor(who) for who in everything.actor.split(",")]
        baseline, *candidates = everything.mechanism.split(",")
        failures = 0
        for name in candidates:
            paired = sweep(
                readers=readers,
                control=CONTROLS | MECHANISMS[baseline],
                candidate=CONTROLS | MECHANISMS[name],
            )
            cells = paired["cells"]
            print(
                f"sweep {baseline} vs {name}: {len(paired['models'])} models, {len(cells)} cells, "
                f"equal={paired['equal']}, totals={paired['totals']}, "
                f"interleaved={paired['interleaved']} {paired['interleaved_totals']}",
                flush=True,
            )
            if not paired["equal"]:
                failures += 1
                for issue in paired["issues"]:
                    print(f"  {issue}")
                for cell in cells:
                    if not cell["equal"]:
                        errors = [error["class"] for error in cell["exceptions"]]
                        print(
                            f"  {cell['model']}#{cell['action']} {cell['reader']} "
                            f"{cell['issues']} {errors} {cell['differences']}"
                        )
        if failed or failures:
            sys.exit(f"{len(failed)} read(s) and {failures} sweep(s) failed or differed")
        return
    bench = data.load(
        settings.REBAC_BENCH_POLICY,
        arguments.size,
        presence=getattr(arguments, "presence", None),
        minimum_read_rows=getattr(arguments, "minimum_read_rows", 0),
    )
    if arguments.command == "cost":
        from tests.bench import cost

        if arguments.build:
            data.build(bench)
        if connection_options is not None:
            connection.close()
            connection.settings_dict["OPTIONS"]["options"] = connection_options
        cost.run(bench, arguments)
        return
    if arguments.command == "build":
        started = perf_counter()
        written = data.build(bench, echo=arguments.echo)
        print(
            f"built {settings.REBAC_BENCH_POLICY} at unit {bench.unit}: "
            f"{sum(bench.rows.values()):,} model rows planned, "
            f"{written.get('relationships', 0):,} relationships, in {perf_counter() - started:.1f} s"
        )
    elif arguments.command == "read":
        report = reads(bench, arguments)
        if arguments.json:
            with open(arguments.json, "w") as handle:
                json.dump(report, handle, indent=1)
    else:
        report = census_of(bench, arguments.actor)
        if arguments.json:
            with open(arguments.json, "w") as handle:
                json.dump(report, handle, indent=1)


def reads(bench: Any, arguments: argparse.Namespace) -> list[dict[str, Any]]:
    from django.db import DatabaseError, connections
    from django.test import override_settings

    from rebac import evaluator_scope
    from rebac.compile import read as compiled
    from rebac.evaluator import PermissionEvaluator

    scenarios: dict[str, Any] = bench.profile.SCENARIOS
    names = [name for name in arguments.scenario.split(",") if name] or list(scenarios)
    connection = connections[bench.using]
    report: list[dict[str, Any]] = []
    header = f"{'scenario':<14}{'actor':<9}{'mechanism':<11}{'rows':>5}{'stmts':>6}{'sql KB':>9}{'wall ms':>9}"
    if arguments.explain:
        header += f"{'plan ms':>9}{'exec ms':>9}{'plan MiB':>9}"
    print(header)
    for name in names:
        for who in arguments.actor.split(","):
            actor = bench.actor(who)
            baseline: Any = None
            for mechanism in arguments.mechanism.split(","):
                with override_settings(**(CONTROLS | MECHANISMS[mechanism])):
                    compiled.reset()

                    def run(name: str = name, actor: Any = actor) -> Any:
                        with evaluator_scope():
                            return scenarios[name](bench, actor)

                    try:
                        with _transaction(bench, actor, arguments.uncommitted):
                            result = run()
                    except DatabaseError as error:
                        # A statement past REBAC_BENCH_TIMEOUT, most likely.
                        connection.close()
                        reason = str(error).strip().splitlines()[0][:60]
                        report.append(
                            {
                                "scenario": name,
                                "actor": who,
                                "mechanism": mechanism,
                                "error": reason,
                            }
                        )
                        print(f"{name:<14}{who:<9}{mechanism:<11}  {reason}", flush=True)
                        compiled.reset()
                        continue
                    statements: list[tuple[str, Any]] = []
                    phases: dict[str, list[tuple[str, Any]]] = {
                        "profile": [],
                        "own_witness": [],
                        "inherited": [],
                        "questions": [],
                        "scope_attempt": [],
                        "lower": [],
                        "upper": [],
                        "depth": [],
                        "data": [],
                    }
                    phase = ["data"]
                    batch = PermissionEvaluator._constant_witness_batch
                    profile = compiled._actor_profile
                    own = compiled._constant_witness
                    verdicts = compiled._row_verdicts
                    point = compiled._point
                    check = compiled.check
                    check_samples: list[dict[str, Any]] = []
                    current_check: list[dict[str, Any] | None] = [None]

                    def prepared(
                        self: Any,
                        *args: Any,
                        current: list[str] = phase,
                        original: Any = batch,
                        **kwargs: Any,
                    ) -> Any:
                        previous, current[0] = (
                            current[0],
                            "questions"
                            if kwargs.get("reach")
                            else "own_witness"
                            if current[0] == "own_witness"
                            else "inherited",
                        )
                        try:
                            return original(self, *args, **kwargs)
                        finally:
                            current[0] = previous

                    def profiled(
                        *args: Any,
                        current: list[str] = phase,
                        original: Any = profile,
                        **kwargs: Any,
                    ) -> Any:
                        previous, current[0] = current[0], "profile"
                        try:
                            return original(*args, **kwargs)
                        finally:
                            current[0] = previous

                    def own_witness(
                        *args: Any, current: list[str] = phase, original: Any = own, **kwargs: Any
                    ) -> Any:
                        previous, current[0] = current[0], "own_witness"
                        try:
                            return original(*args, **kwargs)
                        finally:
                            current[0] = previous

                    def scoped(
                        *args: Any,
                        current: list[str] = phase,
                        call: list[Any] = current_check,
                        original: Any = verdicts,
                        **kwargs: Any,
                    ) -> Any:
                        previous, current[0] = (
                            current[0],
                            "scope_attempt" if call[0] is not None else "data",
                        )
                        try:
                            yield from original(*args, **kwargs)
                        finally:
                            current[0] = previous

                    def pointed(
                        *args: Any, current: list[str] = phase, original: Any = point, **kwargs: Any
                    ) -> Any:
                        previous, current[0] = (
                            current[0],
                            args[3] if len(args) > 3 else kwargs["which"],
                        )
                        try:
                            return original(*args, **kwargs)
                        finally:
                            current[0] = previous

                    def checked(
                        *args: Any,
                        original: Any = check,
                        current: list[Any] = current_check,
                        samples: list[Any] = check_samples,
                        **kwargs: Any,
                    ) -> Any:
                        sample: dict[str, Any] = {"statements": [], "phases": {}}
                        samples.append(sample)
                        previous, current[0] = current[0], sample
                        started = perf_counter()
                        try:
                            return original(*args, **kwargs)
                        finally:
                            sample["wall_ms"] = round((perf_counter() - started) * 1000, 2)
                            current[0] = previous

                    def capture(execute: Any, sql: str, params: Any, many: bool, context: Any,
                                seen: list[tuple[str, Any]] = statements,
                                by_phase: dict[str, list[tuple[str, Any]]] = phases,
                                current: list[str] = phase,
                                call: list[Any] = current_check) -> Any:  # fmt: skip
                        seen.append((sql, params))
                        by_phase[current[0]].append((sql, params))
                        if call[0] is not None:
                            call[0]["statements"].append((sql, params))
                            call[0]["phases"].setdefault(current[0], []).append((sql, params))
                        return execute(sql, params, many, context)

                    with _transaction(bench, actor, arguments.uncommitted):
                        with (
                            patch.object(PermissionEvaluator, "_constant_witness_batch", prepared),
                            patch.object(compiled, "_actor_profile", profiled),
                            patch.object(compiled, "_constant_witness", own_witness),
                            patch.object(compiled, "_row_verdicts", scoped),
                            patch.object(compiled, "_point", pointed),
                            patch.object(compiled, "check", checked),
                            connection.execute_wrapper(capture),
                        ):
                            run()
                    times = []
                    for _ in range(arguments.repeats):
                        with _transaction(bench, actor, arguments.uncommitted):
                            started = perf_counter()
                            run()
                            times.append((perf_counter() - started) * 1000)
                    row: dict[str, Any] = {
                        "scenario": name,
                        "actor": who,
                        "mechanism": mechanism,
                        "rows": _count(result),
                        "statements": len(statements),
                        "sql_kb": round(
                            sum(len(sql.encode("utf-8")) for sql, _ in statements) / 1024, 1
                        ),
                        "wall_ms": round(median(times), 1),
                        "result": result,
                        "phases": {
                            name: {
                                "statements": len(items),
                                "sql_bytes": sum(len(sql.encode()) for sql, _ in items),
                            }
                            for name, items in phases.items()
                        },
                    }
                    if arguments.explain and connection.vendor == "postgresql":
                        row.update(_explain(connection, statements))
                        for phase_name, items in phases.items():
                            row["phases"][phase_name].update(_explain(connection, items))
                    row["checks"] = []
                    for sample in check_samples:
                        detail = {
                            "statements": len(sample["statements"]),
                            "sql_bytes": sum(len(sql.encode()) for sql, _ in sample["statements"]),
                            "wall_ms": sample["wall_ms"],
                            "phases": {
                                label: {
                                    "statements": len(items),
                                    "sql_bytes": sum(len(sql.encode()) for sql, _ in items),
                                }
                                for label, items in sample["phases"].items()
                            },
                        }
                        if arguments.explain and connection.vendor == "postgresql":
                            detail.update(_explain(connection, sample["statements"]))
                        row["checks"].append(detail)
                compiled.reset()
                if mechanism == "plain":
                    # Not a mechanism to compare results with: it reads what is there.
                    row["same"] = None
                else:
                    if baseline is None:
                        baseline = result
                    row["same"] = result == baseline
                report.append(row)
                line = (
                    f"{name:<14}{who:<9}{mechanism:<11}{row['rows']:>5}{row['statements']:>6}"
                    f"{row['sql_kb']:>9}{row['wall_ms']:>9}"
                )
                if "plan_ms" in row:
                    line += f"{row['plan_ms']:>9}{row['exec_ms']:>9}{row['plan_mib']:>9}"
                print(line + ("  DIFFERS" if row["same"] is False else ""), flush=True)
                for phase_name in ("questions", "scope_attempt", "lower", "upper", "depth", "data"):
                    phase_row = row["phases"][phase_name]
                    print(
                        f"  {phase_name}: {phase_row['statements']} statements, {phase_row['sql_bytes']} SQL bytes",
                        flush=True,
                    )
    return report


@contextmanager
def _transaction(bench: Any, actor: Any, uncommitted: bool) -> Iterator[None]:
    """With ``uncommitted``: a transaction that has written one relationship, rolled back after.

    This is how a test that seeds grants inside its own transaction reads, and how a
    request reads after it has written: the library keeps no decision and no profile
    while a relationship write may still roll back.
    """
    if not uncommitted:
        yield
        return
    from django.db import transaction

    from rebac import ObjectRef, RelationshipTuple
    from rebac.backends import backend

    resource_type, relation = bench.profile.UNCOMMITTED_GRANT
    with transaction.atomic(using=bench.using):
        backend().write_relationships(
            [RelationshipTuple(ObjectRef(resource_type, "0"), relation, actor)]
        )
        try:
            yield
        finally:
            transaction.set_rollback(True, using=bench.using)


def _count(result: Any) -> int:
    return len(result) if isinstance(result, (list, tuple, set, dict)) else int(bool(result))


def _explain(connection: Any, statements: list[tuple[str, Any]]) -> dict[str, Any]:
    memory = ", MEMORY" if connection.pg_version >= 170000 else ""
    planning = execution = used = 0.0
    with connection.cursor() as cursor:
        for sql, params in statements:
            if not sql.lstrip().upper().startswith(("SELECT", "WITH", "(")):
                continue
            cursor.execute(f"EXPLAIN (ANALYZE, FORMAT JSON{memory}) " + sql, params)
            plan = cursor.fetchone()[0][0]
            planning += plan.get("Planning Time", 0.0)
            execution += plan.get("Execution Time", 0.0)
            used += (plan.get("Planning", {}) or {}).get("Memory Allocated", 0) / 1024
    return {
        "plan_ms": round(planning, 1),
        "exec_ms": round(execution, 1),
        "plan_mib": round(used, 1),
    }


def census_of(bench: Any, who: str) -> dict[str, Any]:
    from rebac import rowscope, structural

    actor = bench.actor(who)
    policy = structural._policy()
    program, schema = policy.program, policy.schema
    found: dict[str, Any] = {}
    for label, model in sorted(bench.models.items()):
        resource_type = bench.entries[label]["resource_type"]
        key = (resource_type, "read")
        if not resource_type or key not in program.dependencies:
            continue
        reach = program.reachable(key) | {key}
        relations = sum(
            1
            for node in reach
            if (definition := schema.get_definition(node[0])) is not None
            and any(relation.name == node[1] for relation in definition.relations)
        )
        told = rowscope.explain(model, actor, "read")
        found[label] = {"relations": relations, "nodes": len(reach), **told}
    applies = [entry for entry in found.values() if entry["applies"]]
    print(f"{len(found)} models with a read permission; row conditions apply to {len(applies)}")
    for label, entry in sorted(found.items(), key=lambda item: -item[1]["relations"])[:25]:
        print(
            f"  {label:<34}{entry['relations']:>5} relations  {'rows' if entry['applies'] else '; '.join(entry['blocked'])[:90]}"
        )
    return found


if __name__ == "__main__":
    sys.exit(main())
