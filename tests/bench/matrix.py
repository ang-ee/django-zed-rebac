"""Orchestrate ``cost`` cells; generation and measurement stay in the existing bench.

Creates only new bench_* databases, and drops only databases it created. It
never provisions a server, installs dependencies, or imports consumer code.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
from itertools import product
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit, urlunsplit


def parent_reads(arguments: object) -> None:
    """Parent reads and root controls; one operation process at a time."""
    import psycopg
    from psycopg import sql

    if not arguments.pg18:
        raise ValueError("--parent-matrix requires the dedicated --pg18 server")
    output = Path(arguments.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    parts = urlsplit(arguments.pg18)
    admin = urlunsplit(parts._replace(path="/postgres"))
    digest = hashlib.sha256(str(output).encode()).hexdigest()[:8]
    types = {
        "synthetic": "cost/generic_4,cost/generic_16,cost/nested_4,cost/nested_16",
        "angee": "messaging/part",
    }
    policies = arguments.policies.split(",")
    sizes = arguments.sizes.split(",")
    layouts = arguments.layouts.split(",")
    bindings = arguments.bindings.split(",")
    for name, values, allowed in (
        ("policies", policies, tuple(sorted(types))),
        ("sizes", sizes, ("small", "medium")),
        ("layouts", layouts, ("denormalized", "registry")),
        ("bindings", bindings, ("client", "server")),
    ):
        if set(values) - set(allowed) or len(set(values)) != len(values):
            raise ValueError(f"--{name} must contain {', '.join(allowed)}, without duplicates")
    for policy, size, layout in product(policies, sizes, layouts):
        database = f"bench_l51_{digest}_{policy}_{size}_{layout}"
        with psycopg.connect(admin, autocommit=True) as connection:
            connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        try:
            build = True
            for binding in bindings:
                destination = output / policy / size / layout / binding
                destination.mkdir(parents=True, exist_ok=True)
                command = [
                    sys.executable,
                    "-m",
                    "tests.bench.run",
                    "cost",
                    "--output",
                    str(destination),
                    "--size",
                    size,
                    "--presence",
                    "full",
                    "--types",
                    types[policy],
                    "--actor",
                    arguments.actor,
                    "--jobs",
                    "1",
                    "--operation-plans",
                    "--operations",
                    "parent_list,parent_count,parent_prefetch,root_list,root_count",
                    "--operation-timeout",
                    str(arguments.operation_timeout),
                ]
                if build:
                    command.append("--build")
                environment = {
                    "DJANGO_SETTINGS_MODULE": "tests.settings_bench",
                    "REBAC_BENCH_POLICY": policy,
                    "REBAC_BENCH_STORAGE": layout,
                    "REBAC_TEST_POSTGRES_BINDING": binding,
                    "REBAC_TEST_POSTGRES_URL": urlunsplit(parts._replace(path=f"/{database}")),
                    "REBAC_BENCH_TIMEOUT": os.environ.get("REBAC_BENCH_TIMEOUT", "15s"),
                }
                (destination / "command.json").write_text(
                    json.dumps(
                        {"argv": command, "env": environment},
                        sort_keys=True,
                        indent=2,
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                print(f"parent-read cell: {destination}", flush=True)
                with (destination / "run.log").open("w") as log:
                    result = subprocess.run(
                        command, env=os.environ | environment, stdout=log, stderr=subprocess.STDOUT
                    )
                (destination / "exit-code.txt").write_text(f"{result.returncode}\n")
                if result.returncode:
                    raise RuntimeError(f"Cost fixture failed: {destination / 'run.log'}")
                build = False
        finally:
            with psycopg.connect(
                admin, autocommit=True, options="-c statement_timeout=15s"
            ) as connection:
                connection.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database))
                )


def run(arguments: object) -> None:
    import psycopg
    from psycopg import sql

    output = Path(arguments.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    sizes = arguments.sizes.split(",")
    if set(sizes) - {"small", "medium"}:
        raise ValueError("--sizes must be small and/or medium")
    policies = [("synthetic", "synthetic"), ("angee", "angee")]
    private = os.environ.get("REBAC_BENCH_PRIVATE_POLICY")
    if private:
        policies.append(("private", str(Path(private).resolve())))
    servers = [
        (name, url) for name, url in (("pg16", arguments.pg16), ("pg18", arguments.pg18)) if url
    ]
    if not servers:
        raise ValueError("--matrix requires --pg16 and/or --pg18 (URLs of existing servers)")
    bindings = arguments.bindings.split(",")
    if not bindings or set(bindings) - {"client", "server"} or len(set(bindings)) != len(bindings):
        raise ValueError("--bindings must contain client and/or server, without duplicates")
    started = perf_counter()

    def complete(destination: Path) -> bool:
        metadata = destination / "metadata.json"
        return (
            arguments.resume
            and metadata.exists()
            and "elapsed_seconds" in json.loads(metadata.read_text())
        )

    def invoke(policy: str, destination: Path, env: dict[str, str], flags: list[str]) -> int:
        if complete(destination):
            return 0
        destination.mkdir(parents=True, exist_ok=True)
        command = [
            sys.executable,
            "-m",
            "tests.bench.run",
            "cost",
            "--output",
            str(destination),
            "--actor",
            arguments.actor,
            "--jobs",
            str(arguments.jobs),
            "--operation-timeout",
            str(arguments.operation_timeout),
            *flags,
        ]
        environment = os.environ | env | {"REBAC_BENCH_POLICY": policy}
        # The private command, source directory and output all stay in private/.
        with (destination / "command.json").open("w") as handle:
            json.dump(
                {"argv": command, "env": env | {"REBAC_BENCH_POLICY": policy}}, handle, indent=2
            )
            handle.write("\n")
        print(f"cost cell: {destination}", flush=True)
        with (destination / "run.log").open("w") as log:
            result = subprocess.run(command, env=environment, stdout=log, stderr=subprocess.STDOUT)
        (destination / "exit-code.txt").write_text(f"{result.returncode}\n")
        if result.returncode:
            print(f"cell failed ({result.returncode}): {destination / 'run.log'}", flush=True)
        return result.returncode

    for server, url in servers:
        parts = urlsplit(url)
        admin = urlunsplit(parts._replace(path="/postgres"))
        for (public_name, policy), size, layout, presence in product(
            policies, sizes, ("denormalized", "registry"), ("empty", "sparse", "full")
        ):
            if arguments.focused_medium:
                if size == "medium" and (
                    server != "pg18" or public_name != "synthetic" or presence == "empty"
                ):
                    continue
                if public_name == "private" and (
                    server != "pg18" or size != "small" or presence == "empty"
                ):
                    continue
            root = Path("/tmp/rebac-050/private") if public_name == "private" else output
            cell = f"{server}/{public_name}/{size}/{layout}/{presence}"
            if all(complete(root / cell / binding) for binding in bindings):
                continue
            digest = hashlib.sha256(str(output).encode()).hexdigest()[:8]
            database = f"bench_c0_{digest}_" + cell.replace("/", "_")
            with psycopg.connect(admin, autocommit=True) as connection:
                connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
            try:
                built = False
                for binding in bindings:
                    destination = root / cell / binding
                    if complete(destination):
                        continue
                    flags = ["--size", size, "--presence", presence]
                    if size == "medium" and arguments.focused_medium:
                        flags.extend(
                            [
                                "--types",
                                ",".join(
                                    [
                                        "cost/control",
                                        "cost/same_shape_30",
                                        "cost/generic_16",
                                        "cost/generic_24",
                                        *(f"cost/nested_{n}" for n in (4, 8, 16, 24)),
                                    ]
                                ),
                            ]
                        )
                    if not built:
                        flags.append("--build")
                    status = invoke(
                        policy,
                        destination,
                        {
                            "REBAC_TEST_POSTGRES_URL": urlunsplit(
                                parts._replace(path=f"/{database}")
                            ),
                            "REBAC_TEST_POSTGRES_BINDING": binding,
                            "REBAC_BENCH_STORAGE": layout,
                            "REBAC_BENCH_TIMEOUT": os.environ.get("REBAC_BENCH_TIMEOUT", "5s"),
                        },
                        flags,
                    )
                    if status:
                        break  # Never measure against a partially loaded fixture.
                    built = True
            finally:
                with psycopg.connect(
                    admin, autocommit=True, options="-c statement_timeout=15s"
                ) as connection:
                    connection.execute(
                        sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database))
                    )
    for (public_name, policy), size, layout, presence in product(
        policies,
        [] if arguments.postgres_only else sizes,
        ("denormalized", "registry"),
        ("empty", "sparse", "full"),
    ):
        if arguments.focused_medium and (size != "small" or public_name == "private"):
            continue
        root = Path("/tmp/rebac-050/private") if public_name == "private" else output
        invoke(
            policy,
            root / f"sqlite/{public_name}/{size}/{layout}/{presence}",
            {
                "REBAC_TEST_POSTGRES_URL": "",
                "REBAC_BENCH_STORAGE": layout,
            },
            ["--size", size, "--presence", presence, "--build"],
        )
    (output / "matrix.json").write_text(
        json.dumps(
            {
                "elapsed_seconds": perf_counter() - started,
                "command": shlex.join(sys.argv),
                "private_policy_present": bool(private),
                "jobs": arguments.jobs,
                "sizes": sizes,
            },
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )
