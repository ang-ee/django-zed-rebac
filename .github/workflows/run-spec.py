"""The CI and local release matrix; invoked by Make, with no library imports."""

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

SUITE = Path(os.environ.get("SPEC_ROOT", "spec/"))
DURATIONS = Path(__file__).with_name("spec-durations.json")
# PR run 47587004833: registry took 712 seconds across 12 shards, about three
# minutes per shard at four. Nightly retains 12 registry shards for its full
# example/volume counts (7-25 minutes per shard) and the six-hour ceiling.
SHARDS = {"sqlite": 4, "postgres-server": 4, "postgres-registry": 4, "sqlite-3-54": 4}
# Nightly-only configurations (each mechanism alone, mechanisms off) use their vendor's count.
VENDOR_SHARDS = {"sqlite": 4, "postgresql": 4, "mysql": 4}


def shard_count(name, profile):
    if profile == "nightly" and name in (
        "postgres-registry",
        "postgres-registry-keys",
        "postgres-registry-keys-reach",
    ):
        return 12
    return SHARDS.get(name, VENDOR_SHARDS[CONFIGURATIONS[name][0]])


# Explicit semantic selection for the second SQLite interpreter. Security/adapter
# families run in each full configuration, not in the SQLite 3.54 job.
SEMANTIC_MODULES = (
    "test_semantics.py",
    "test_semantics_fixes.py",
    "test_semantics_review.py",
    "test_builtins.py",
    "test_divergences.py",
    "test_liveness.py",
    "test_lineage_backing.py",
    "test_language_liveness.py",
    "test_read_surfaces.py",
    "test_preflight_semantics.py",
    "test_partial_caveat_macros.py",
    "test_partial_caveat_surfaces.py",
    "test_caveat_short_circuit.py",
    "test_caveat_values.py",
    "test_residual_budget.py",
    "test_schema_refusals.py",
    "test_schema_review.py",
)
# vendor, binding, layout, mechanisms, scope, second database, Python, selection
CONFIGURATIONS = {
    "sqlite": ("sqlite", "client", "denormalized", "default", "request", "same", "3.14.9", "all"),
    "postgres-server": (
        "postgresql",
        "server",
        "denormalized",
        "on",
        "request",
        "other",
        "3.14.9",
        "all",
    ),
    "postgres-registry": (
        "postgresql",
        "client",
        "registry",
        "default",
        "none",
        "same",
        "3.14.9",
        "all",
    ),
    "sqlite-3-54": (
        "sqlite",
        "client",
        "denormalized",
        "default",
        "request",
        "same",
        "3.14.10",
        "semantics",
    ),
}
PR_CONFIGURATIONS = (
    "sqlite",
    "postgres-server",
    "postgres-registry",
    "sqlite-3-54",
    "sqlite-keys",
    "postgres-registry-keys",
)
# Pair each keys job with its existing vendor, binding, scope and second database.
for name, control, layout in (
    ("sqlite-keys", "sqlite", "denormalized"),
    ("postgres-registry-keys", "postgres-registry", "registry"),
    ("sqlite-registry-keys", "sqlite", "registry"),
    ("postgres-server-keys", "postgres-server", "denormalized"),
):
    vendor, binding, _, _, scope, second, python, selection = CONFIGURATIONS[control]
    CONFIGURATIONS[name] = (vendor, binding, layout, "keys", scope, second, python, selection)
    CONFIGURATIONS[f"{name}-reach"] = (
        vendor,
        binding,
        layout,
        "keys-reach",
        scope,
        second,
        python,
        selection,
    )

MECHANISMS = (
    "off",
    "REBAC_ACTOR_PROFILES",
    "REBAC_CONSTANT_ARM_REACH",
    "REBAC_EVEN_EXCLUSION_FACTS",
    "REBAC_CHECK_ROW_SCOPE",
    "REBAC_STRUCTURAL_PREFETCH",
    "REBAC_ROW_SCOPE",
    "REBAC_BOUNDED_WALK",
)
for layout, second in (("denormalized", "same"), ("registry", "other")):
    CONFIGURATIONS[f"mysql-{layout}"] = (
        "mysql",
        "client",
        layout,
        "default",
        "request",
        second,
        "3.14.9",
        "all",
    )
for mechanism in MECHANISMS:
    CONFIGURATIONS[mechanism] = (
        "postgresql",
        "server",
        "denormalized",
        mechanism,
        "request",
        "other",
        "3.14.9",
        "all",
    )


def configurations(profile):
    return list(CONFIGURATIONS) if profile == "nightly" else list(PR_CONFIGURATIONS)


def run(name, shard, profile, seed, extra=()):
    vendor, binding, layout, mechanisms, scope, second, python, selection = CONFIGURATIONS[name]
    shards = shard_count(name, profile)
    if not 1 <= shard <= shards:
        raise SystemExit(f"{name} requires --shard 1..{shards}")
    env = {
        **os.environ,
        "REBAC_SPEC_VENDOR": vendor,
        "REBAC_TEST_POSTGRES_BINDING": binding,
        "REBAC_SPEC_LAYOUT": layout,
        "REBAC_SPEC_MECHANISMS": mechanisms,
        "REBAC_SPEC_SCOPE": scope,
        "REBAC_SPEC_SECOND_DATABASE": second,
        "REBAC_SPEC_PROFILE": profile,
    }
    if vendor == "postgresql" and not env.get("REBAC_TEST_POSTGRES_URL"):
        raise SystemExit("REBAC_TEST_POSTGRES_URL is required")
    if vendor == "mysql" and not env.get("REBAC_TEST_MYSQL_URL"):
        raise SystemExit("REBAC_TEST_MYSQL_URL is required")
    executable = sys.executable
    if python == "3.14.10" and sys.version_info[:3] != (3, 14, 10):
        # Reuse installed dependencies with the same-minor alternate interpreter.
        # Never install/sync an environment during a local release verification.
        executable = (
            env.get("SPEC_SQLITE354_PYTHON")
            or subprocess.check_output(
                ["uv", "python", "find", "--managed-python", "--no-python-downloads", python],
                text=True,
            ).strip()
        )
        env["PYTHONPATH"] = os.pathsep.join(
            filter(
                None,
                [sysconfig.get_path("purelib"), str(Path("src").resolve()), env.get("PYTHONPATH")],
            )
        )
    sqlite_version = subprocess.check_output(
        [executable, "-c", "import sqlite3; print(sqlite3.sqlite_version)"], env=env, text=True
    ).strip()
    version = tuple(map(int, sqlite_version.split(".")))
    if (python == "3.14.10" and version[:2] != (3, 54)) or (
        python == "3.14.9" and version >= (3, 54)
    ):
        raise SystemExit(f"{name} has the wrong SQLite runtime: {sqlite_version}")
    workers = int(env.get("SPEC_WORKERS", "3"))
    if not 1 <= workers <= 4:
        raise SystemExit("SPEC_WORKERS must be 1..4")
    paths = (
        [str(SUITE / module) for module in SEMANTIC_MODULES]
        if selection == "semantics"
        else [str(SUITE)]
    )
    command = [
        executable,
        "-m",
        "pytest",
        "-c",
        str(SUITE / "pytest.ini"),
        *paths,
        "-n",
        str(workers),
        "--dist",
        "worksteal",
        "--splits",
        str(shards),
        "--group",
        str(shard),
        "--splitting-algorithm",
        "least_duration",
        "--durations-path",
        str(DURATIONS),
        f"--randomly-seed={seed}",
        "--durations=20",
        "-v",
        *extra,
    ]
    # Timings are an output artifact, never a mutation of the committed split input.
    output = env.get("SPEC_RESULTS")
    if output:
        Path(output).mkdir(parents=True, exist_ok=True)
        command += [f"--spec-durations-output={output}/{name}-{shard}.json"]
    print(
        f"{name} shard {shard}/{shards}; profile={profile}; seed={seed}; SQLite={sqlite_version}",
        flush=True,
    )
    print(shlex.join(command), flush=True)
    started = time.monotonic()
    # Leave a minute for CI setup. Signal the owned process group so xdist
    # workers cannot outlive a timed-out shard; preserve reports before killing.
    budget = {"pr": 660, "nightly": 21540}.get(profile)
    process = subprocess.Popen(command, env=env, start_new_session=True)
    try:
        returncode = process.wait(timeout=budget)
    except subprocess.TimeoutExpired:
        print(f"{profile} shard exceeded the {budget}-second command budget", flush=True)
        os.killpg(process.pid, signal.SIGINT)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        returncode = 124
    except KeyboardInterrupt:
        os.killpg(process.pid, signal.SIGINT)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        raise
    seconds = round(time.monotonic() - started, 2)
    summary = {
        "configuration": name,
        "shard": shard,
        "shards": shards,
        "profile": profile,
        "seed": seed,
        "seconds": seconds,
        "exit_code": returncode,
    }
    print("SPEC_WALL " + json.dumps(summary, sort_keys=True), flush=True)
    if output:
        Path(output, f"{name}-{shard}-wall.json").write_text(
            json.dumps(summary, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
        )
    if path := env.get("GITHUB_STEP_SUMMARY"):
        summary_path = Path(path)
        write_header = not summary_path.exists() or not summary_path.stat().st_size
        with summary_path.open("a") as stream:
            if write_header:
                stream.write(
                    "| Configuration | Shard | Wall time | Seed | Result |\n|---|---|---|---|---|\n"
                )
            stream.write(
                f"| {name} | {shard}/{shards} | {seconds}s | seed {seed} | exit {returncode} |\n"
            )
    return returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("matrix", "run", "release"))
    parser.add_argument("--profile", choices=("dev", "pr", "nightly"), default="pr")
    parser.add_argument("--config", choices=CONFIGURATIONS, default="sqlite")
    parser.add_argument("--shard", type=int, default=1)
    parser.add_argument("--seed", type=int, default=int(os.environ.get("SPEC_SEED", "137")))
    args, extra = parser.parse_known_args()
    if args.command == "matrix":
        print(
            json.dumps(
                {
                    "include": [
                        {"configuration": name, "shard": shard, "python": CONFIGURATIONS[name][6]}
                        for name in configurations(args.profile)
                        for shard in range(1, shard_count(name, args.profile) + 1)
                    ]
                }
            )
        )
        return 0
    if args.command == "run":
        return run(args.config, args.shard, args.profile, args.seed, extra)
    results = []
    for name in configurations("nightly"):
        for shard in range(1, shard_count(name, "nightly") + 1):
            results.append((f"{name}/{shard}", run(name, shard, "nightly", args.seed, extra)))
    # Run the scale measurements without other workers contending for PostgreSQL.
    for target in (
        "test-pg-scale",
        "bench-smoke",
        "bench-scope",
        "test-schema-vendors",
        "test-typing",
    ):
        results.append((target, subprocess.run(["make", target], check=False).returncode))
    for name, code in results:
        print(f"{'PASS' if code == 0 else 'FAIL'} {name}")
    return int(any(code for _, code in results))


if __name__ == "__main__":
    raise SystemExit(main())
