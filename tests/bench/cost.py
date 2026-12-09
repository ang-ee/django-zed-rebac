"""Cost observations for the existing policy benchmark; no private REBAC instrumentation.

Each operation forks from a parent that has built data but made no permission
read. Its first call has a fresh process statement cache; a second call is warm.
All SQL comes from public reads. Only EXPLAIN/EXECUTE diagnostic envelopes are
added to that SQL. PostgreSQL's prepared-statement view is read through the ORM.
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import re
import sqlite3
import sys
from collections import deque
from dataclasses import asdict, is_dataclass
from pathlib import Path
from statistics import median
from time import perf_counter, sleep
from typing import Any

PARENT_OPERATIONS = ("parent_list", "parent_count", "parent_prefetch")
OPERATIONS = ("list", "count", "held_many", "point", "root_list", "root_count", *PARENT_OPERATIONS)
CACHE_UNAVAILABLE = {
    "hits": None,
    "misses": None,
    "reason": "The documented REBAC public API exposes no statement-cache counters.",
}


def write_json(path: Path, value: Any) -> None:
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n")
    temporary.replace(path)


def sql_metrics(sql: str, params: Any) -> dict[str, Any]:
    """Count emitted text, not planner-expanded references or runtime evaluations.

    CASE spans are balanced and only canonical conversion guards are counted;
    the held-many result's enclosing CASE is not another conversion. Registry
    scalar spans are balanced independently. Shares can overlap, so do not add
    them: a registry scalar probe can occur inside a conversion guard.
    """
    cases: list[int] = []
    guards: list[tuple[int, int]] = []
    for token in re.finditer(r"\bCASE\b|\bEND\b", sql, re.IGNORECASE):
        if token.group().upper() == "CASE":
            cases.append(token.start())
        elif cases:
            start = cases.pop()
            fragment = sql[start : token.end()]
            if (
                re.search(r"\bLENGTH\b", fragment, re.IGNORECASE)
                and re.search(r"\b(?:GLOB|REGEXP)\b| ~ ", fragment, re.IGNORECASE)
                and fragment.upper().endswith("ELSE NULL END")
                and "CASE" not in fragment[4:].upper()
            ):
                guards.append((start, token.end()))
    probes: list[tuple[int, int]] = []
    pattern = (
        r'\(SELECT (?P<alias>"[^"]+"|\w+)\."(?:resource_id|resource_type|id)"'
        r'(?: AS "[^"]+")? FROM "rebac_rebacresource" '
    )
    for match in re.finditer(pattern, sql):
        depth = 0
        for index in range(match.start(), len(sql)):
            if sql[index] == "(":
                depth += 1
            elif sql[index] == ")":
                depth -= 1
                if depth == 0:
                    aliases = set(
                        re.findall(r'("[^"]+"|\b\w+)\."[^"]+"', sql[match.start() : index + 1])
                    )
                    if aliases - {match["alias"]}:
                        probes.append((match.start(), index + 1))
                    break
    guard_chars = sum(end - start for start, end in guards)
    probe_chars = sum(end - start for start, end in probes)
    return {
        "sql_characters": len(sql),
        "sql_sha256": hashlib.sha256(sql.encode()).hexdigest(),
        "selects": len(re.findall(r"\bSELECT\b", sql, re.IGNORECASE)),
        "conversion_guards": len(guards),
        "conversion_guard_characters": guard_chars,
        "conversion_guard_share": guard_chars / max(1, len(sql)),
        "registry_scalar_probes": len(probes),
        "registry_scalar_characters": probe_chars,
        "registry_scalar_share": probe_chars / max(1, len(sql)),
        "relationship_scans": len(re.findall(r'\bFROM "rebac_relationship(?:registry)?"', sql)),
        "same_shape_relation_names": sorted(
            {
                value
                for value in params
                if isinstance(value, str) and re.fullmatch(r"role_\d+", value)
            }
        ),
        "parameters": len(params),
    }


def operation(bench: Any, label: str, name: str, who: str) -> Any:
    from django.db.models import Prefetch, prefetch_related_objects

    from rebac import ObjectRef, backend

    model = bench.models[label]
    resource_type = bench.entries[label]["resource_type"]
    actor = bench.actor(who)
    local = backend()
    if name in (*PARENT_OPERATIONS, "root_list", "root_count"):
        rows = model.objects.using(bench.using).with_actor(actor).order_by("pk")
        if name.startswith("root_"):
            return (
                rows.count()
                if name == "root_count"
                else list(rows.values_list("pk", flat=True)[:20])
            )
        parent_model, ids, relation, conditions, field = bench.cost_parents[label]
        if name == "parent_prefetch":
            # Parent admission is outside this child-read measurement. Fresh
            # instances keep every cold/warm prefetch uncached and identical.
            parents = [parent_model(pk=pk) for pk in ids]
            prefetch_related_objects(
                parents, Prefetch(relation, queryset=rows, to_attr="cost_children")
            )
            return [(parent.pk, [child.pk for child in parent.cost_children]) for parent in parents]
        rows = rows.filter(**conditions, **{field: ids[0]})
        return rows.count() if name == "parent_count" else list(rows.values_list("pk", flat=True))
    if name in ("list", "count"):
        rows = model._base_manager.using(bench.using).filter(
            local.queryset_filter(model=model, subject=actor, action="read", using=bench.using)
        )
        if name == "count":
            return rows.count()
        return list(rows.order_by("pk").values_list("pk", flat=True)[:20])
    ids = bench.sample(label, 50)
    # Exactly 50 distinct candidate ids, including missing rows in an empty/small table.
    seen = set(ids)
    candidate = 1
    while len(ids) < 50:
        value = str(bench.key(label, candidate))
        if value not in seen:
            ids.append(value)
            seen.add(value)
        candidate += 1
    if name == "held_many":
        return local.held_many(
            subject=actor,
            actions=("read",),
            resource_type=resource_type,
            ids=ids,
            using=bench.using,
        )
    return local.check_access(
        subject=actor, action="read", resource=ObjectRef(resource_type, str(bench.key(label, 1)))
    )


class Captured(BaseException):
    """End a SQLite compile-only call at its first permission statement."""


def capture(
    bench: Any, label: str, name: str, who: str, *, execute_sqlite: bool = False
) -> tuple[dict[str, Any], list[Any]]:
    from django.db import connections

    connection = connections[bench.using]
    statements: list[Any] = []
    database_ms = 0.0
    spans: list[dict[str, float]] = []
    # The connection handshake and Django's startup queries are not compilation.
    connection.ensure_connection()

    def execute(call: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        nonlocal database_ms, previous
        now = perf_counter()
        spans.append({"python_compile_dispatch_ms": (now - previous) * 1000})
        statements.append((sql, tuple(params or ())))
        if (
            connection.vendor == "sqlite"
            and not execute_sqlite
            and ("rebac_schemageneration" in sql or "rebac_relationship" in sql)
        ):
            raise Captured
        started = perf_counter()
        try:
            return call(sql, params, many, context)
        finally:
            previous = perf_counter()
            elapsed = (previous - started) * 1000
            spans[-1]["database_execute_ms"] = elapsed
            database_ms += elapsed

    started = previous = perf_counter()
    sample: dict[str, Any] = {}
    try:
        with connection.execute_wrapper(execute):
            result = operation(bench, label, name, who)
        if is_dataclass(result):
            result = asdict(result)
        elif isinstance(result, dict):
            result = {key: sorted(value) for key, value in sorted(result.items())}
        sample["result"] = result
    except Captured:
        sample["compile_only"] = True
    except Exception as error:
        sample["error"] = f"{type(error).__name__}: {error}"
    wall = (perf_counter() - started) * 1000
    sample.update(
        wall_ms=wall,
        database_execute_ms=database_ms,
        # Includes dispatch and result decoding. This is explicitly an upper
        # bound on compilation, not falsely labelled compiler-only CPU time.
        python_compile_dispatch_ms=max(0, wall - database_ms),
        statement_cache=CACHE_UNAVAILABLE,
        statements=len(statements),
        per_statement=spans,
    )
    return sample, statements


def prepared(sql: str, using: str) -> dict[str, Any] | None:
    """Observe the actual statement, excluding catalog-observation statements."""
    from django.apps import apps
    from django.db import models

    try:
        view = apps.get_model("benchapp", "PreparedStatement")
    except LookupError:

        class PreparedStatement(models.Model):
            name = models.TextField(primary_key=True)
            statement = models.TextField()
            generic_plans = models.BigIntegerField()
            custom_plans = models.BigIntegerField()

            class Meta:
                app_label = "benchapp"
                managed = False
                db_table = "pg_prepared_statements"

        view = PreparedStatement
    for row in view.objects.using(using).values():
        if re.sub(r"\$\d+", "%s", row.pop("statement")) == sql:
            return row
    return None


def explain(
    connection: Any,
    sql: str,
    params: Any,
    name: str | None = None,
    *,
    analyze: bool = True,
    plans_path: Path | None = None,
) -> dict[str, Any]:
    """Three plans; EXECUTE observes the original prepared statement's plan choice."""
    import psycopg
    from psycopg import sql as composition

    plans = []
    full_plans = []
    for _ in range(3):
        if name is None:
            with connection.connection.cursor() as cursor:
                cursor.execute(
                    "EXPLAIN ("
                    + ("ANALYZE, " if analyze else "")
                    + "SUMMARY ON, FORMAT JSON) "
                    + sql,
                    params,
                    prepare=False,
                )
                plan = cursor.fetchone()[0][0]
        else:
            arguments = composition.SQL("")
            if params:
                arguments = composition.SQL(" ({})").format(
                    composition.SQL(", ").join(composition.Placeholder() for _ in params)
                )
            statement = composition.SQL(
                "EXPLAIN (ANALYZE, SUMMARY ON, FORMAT JSON) EXECUTE {}{}"
            ).format(composition.Identifier(name), arguments)
            # EXECUTE arguments are SQL expressions, not protocol $ parameters.
            # Use client adaptation on the SAME connection and prepared statement.
            with psycopg.ClientCursor(connection.connection) as cursor:
                cursor.execute(statement, params)
                plan = cursor.fetchone()[0][0]
        plans.append(
            {"planning_ms": plan["Planning Time"], "execution_ms": plan.get("Execution Time")}
        )
        if plans_path is not None:
            full_plans.append(plan)
            write_json(plans_path, {"samples": full_plans})
    return {
        "planning_ms": median(item["planning_ms"] for item in plans),
        "execution_ms": median(item["execution_ms"] for item in plans) if analyze else None,
        "samples": plans,
    }


def measure_statement(
    connection: Any, sql: str, params: Any, *, plans_path: Path | None = None
) -> dict[str, Any]:
    """First execute and steady state after ten executions on one persistent connection."""
    connection.close()
    connection.ensure_connection()
    times = []
    row: dict[str, Any] = {}
    server = os.environ.get("REBAC_TEST_POSTGRES_BINDING", "client") == "server"
    for index in range(13 if server else 4):
        started = perf_counter()
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            cursor.fetchall()
        times.append((perf_counter() - started) * 1000)
        if index in (0, 9, 12):
            row[f"prepared_after_{index + 1}"] = prepared(sql, connection.alias)
    row.update(first_ms=times[0], steady_ms=median(times[-3:]), execution_samples_ms=times)
    state = row.get("prepared_after_13")
    if state:
        row["steady_explain"] = explain(
            connection, sql, params, state["name"], plans_path=plans_path
        )
    else:
        # Raw EXPLAIN is separately planned; it does not measure prepared-plan reuse.
        row["unprepared_explain"] = explain(connection, sql, params, plans_path=plans_path)
        row["steady_explain"] = row["unprepared_explain"]
    row["uses_generic_plan"] = bool(state and state["generic_plans"])
    return row


def worker(bench: Any, label: str, name: str, arguments: Any, path: Path) -> None:
    from django.db import connections

    connection = connections[bench.using]
    row: dict[str, Any] = {
        "model": label,
        "type": bench.entries[label]["resource_type"],
        "operation": name,
    }
    try:
        cold, statements = capture(
            bench, label, name, arguments.actor, execute_sqlite=arguments.execute_sqlite
        )
        row["cold"] = cold
        row["sql"] = [sql_metrics(sql, params) for sql, params in statements]
        write_json(path, row)
        if "error" not in cold:
            warm, _ = capture(
                bench, label, name, arguments.actor, execute_sqlite=arguments.execute_sqlite
            )
            row["warm"] = warm
        row["database"] = []
        write_json(path, row)
        for index, (sql, params) in enumerate(statements):
            plans_path = path.with_suffix(f".{index}.plans.json") if arguments.save_plans else None
            if arguments.save_sql:
                path.with_suffix(f".{index}.sql").write_text(sql + "\n")
            if connection.vendor == "postgresql":
                try:
                    if "error" in cold:
                        row["database"].append(
                            {
                                "planning_only": explain(
                                    connection, sql, params, analyze=False, plans_path=plans_path
                                )
                            }
                        )
                    elif arguments.operation_plans:
                        state = prepared(sql, connection.alias)
                        row["database"].append(
                            {
                                "operation_connection": True,
                                "prepared": state,
                                "steady_explain": explain(
                                    connection,
                                    sql,
                                    params,
                                    state["name"] if state else None,
                                    plans_path=plans_path,
                                ),
                            }
                        )
                    else:
                        row["database"].append(
                            measure_statement(connection, sql, params, plans_path=plans_path)
                        )
                except Exception as error:
                    failure: dict[str, Any] = {"error": f"{type(error).__name__}: {error}"}
                    try:
                        failure["planning_only"] = explain(
                            connection, sql, params, analyze=False, plans_path=plans_path
                        )
                    except Exception as plan_error:
                        failure["planning_error"] = str(plan_error)
                    row["database"].append(failure)
            elif "nested" in row["type"] and name == "list":
                try:
                    with connection.cursor() as cursor:
                        cursor.execute(sql, params)
                        cursor.fetchall()
                    row["reference_limit"] = {"status": "passed"}
                except Exception as error:
                    row["reference_limit"] = {"status": "failed", "error": str(error)}
            write_json(path, row)
        plans = [entry.get("steady_explain", {}) for entry in row["database"]]
        row["operation_plan_totals"] = {
            "planning_ms": sum(plan.get("planning_ms", 0) for plan in plans),
            "execution_ms": sum(plan.get("execution_ms", 0) or 0 for plan in plans),
            "explained_statements": sum(bool(plan) for plan in plans),
            "captured_statements": len(statements),
        }
        write_json(path, row)
    except Exception as error:
        row["error"] = f"{type(error).__name__}: {error}"
        write_json(path, row)
    finally:
        if connection.vendor != "sqlite":
            connection.close()


def run(bench: Any, arguments: Any) -> None:
    import django
    from django.conf import settings
    from django.contrib.contenttypes.fields import GenericForeignKey
    from django.contrib.contenttypes.models import ContentType
    from django.db import connections

    from rebac import __version__

    output = Path(arguments.output).resolve()
    private = os.environ.get("REBAC_BENCH_PRIVATE_POLICY")
    if private and Path(str(settings.REBAC_BENCH_POLICY)).resolve() == Path(private).resolve():
        if not output.is_relative_to(Path("/tmp/rebac-050/private").resolve()):
            raise ValueError("Private-policy results must be under /tmp/rebac-050/private/")
    output.mkdir(parents=True, exist_ok=True)
    connection = connections[bench.using]
    connection.ensure_connection()
    presence = {}
    for label, model in sorted(bench.models.items()):
        for field in model._meta.private_fields:
            if isinstance(field, GenericForeignKey):
                presence[f"{label}.{field.name}"] = list(
                    model._base_manager.using(bench.using)
                    .order_by()
                    .values(field.ct_field)
                    .annotate(rows=django.db.models.Count("pk"))
                )
    metadata = {
        "library": __version__,
        "python": sys.version,
        "django": django.get_version(),
        "vendor": connection.vendor,
        "server_version": connection.pg_version
        if connection.vendor == "postgresql"
        else sqlite3.sqlite_version,
        "layout": settings.REBAC_LOCAL_BACKEND_STORAGE,
        "binding": os.environ.get("REBAC_TEST_POSTGRES_BINDING", "client"),
        "policy": "private"
        if private and Path(str(settings.REBAC_BENCH_POLICY)).is_absolute()
        else settings.REBAC_BENCH_POLICY,
        "size": arguments.size,
        "unit": bench.unit,
        "minimum_read_rows": bench.minimum_read_rows,
        "presence": bench.presence,
        "rows": bench.rows,
        "generic_presence": presence,
        "actor": arguments.actor,
        "scope": "none",
        "operation_plans": arguments.operation_plans,
        "jobs": arguments.jobs,
        "save_plans": arguments.save_plans,
        "empty_held_timeout": arguments.empty_held_timeout,
        "statement_cache": CACHE_UNAVAILABLE,
        "compile_metric": "wall minus cursor.execute time; includes dispatch/fetch/decode; upper bound",
        "sqlite": "cold and warm API calls executed"
        if arguments.execute_sqlite
        else "compile only; first permission statement per call; nested list SQL also executed",
        "command": sys.argv,
    }
    write_json(output / "metadata.json", metadata)
    labels = [
        label
        for label, entry in sorted(bench.entries.items())
        if label in bench.models
        and entry["managed"]
        and entry["resource_type"]
        and bench.schema.get_permission(entry["resource_type"], "read") is not None
        and (not arguments.types or entry["resource_type"] in arguments.types.split(","))
    ]
    if not labels:
        raise ValueError("No managed guarded types with a read permission match --types")
    names = arguments.operations.split(",")
    if set(names) - set(OPERATIONS):
        raise ValueError(f"operations must be drawn from {OPERATIONS}")
    bench.cost_parents = {}
    if set(names) & set(PARENT_OPERATIONS):
        for label in labels:
            described = getattr(bench.profile, "COST_PARENTS", {}).get(label)
            if described is None:
                raise ValueError(f"No parent-read scenario for {label}")
            parent_label, relation, field, content_type_field = described
            parent = bench.models[parent_label]
            conditions = (
                {
                    content_type_field: ContentType.objects.db_manager(bench.using)
                    .get_for_model(parent)
                    .pk
                }
                if content_type_field
                else {}
            )
            ids = list(
                parent._base_manager.using(bench.using)
                .order_by("pk")
                .values_list("pk", flat=True)[:20]
            )
            bench.cost_parents[label] = parent, ids, relation, conditions, field
    # --build warms this Django cache while later cells attach to an existing
    # fixture. Every operation child must inherit the same cold metadata state.
    ContentType.objects.clear_cache()
    # fork inherits the SQLite fixture, and an untouched permission-statement
    # cache. PostgreSQL connections must never be shared across a fork.
    if connection.vendor != "sqlite":
        connections.close_all()
    context = multiprocessing.get_context("fork")
    started = perf_counter()
    pending = deque((label, name) for label in labels for name in names)
    running: list[Any] = []
    while pending or running:
        while pending and len(running) < arguments.jobs:
            label, name = pending.popleft()
            path = output / f"{label}.{name}.json"
            if path.exists():
                raise FileExistsError(f"Refusing to overwrite a cost observation: {path}")
            child = context.Process(target=worker, args=(bench, label, name, arguments, path))
            child.start()
            timeout = arguments.operation_timeout
            if name == "held_many" and not bench.rows[label]:
                timeout = min(timeout, arguments.empty_held_timeout)
            running.append((child, perf_counter(), label, name, path, timeout))
        for item in list(running):
            child, began, label, name, path, timeout = item
            expired = perf_counter() - began > timeout
            if child.is_alive() and not expired:
                continue
            if expired:
                child.terminate()
                child.join(5)
                if child.is_alive():
                    child.kill()
                    child.join()
                row = (
                    json.loads(path.read_text())
                    if path.exists()
                    else {"model": label, "operation": name}
                )
                row["error"] = f"operation exceeded {timeout}s"
                write_json(path, row)
            else:
                child.join()
            if not path.exists():
                write_json(
                    path,
                    {"model": label, "operation": name, "error": f"child exit {child.exitcode}"},
                )
            row = json.loads(path.read_text())
            detail = row.get("error", row.get("cold", {}).get("error", "ok"))
            print(f"{label} {name}: {detail}", flush=True)
            running.remove(item)
        if running:
            sleep(0.02)
    metadata["elapsed_seconds"] = perf_counter() - started
    metadata["observations"] = len(labels) * len(names)
    write_json(output / "metadata.json", metadata)
