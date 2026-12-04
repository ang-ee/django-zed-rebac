"""Independent pytest root, profiles, public contracts and external oracle."""

import sqlite3
import tomllib
from pathlib import Path

import grpc
import pytest
from django.conf import settings
from hypothesis import HealthCheck, Phase
from hypothesis import settings as hypothesis_settings
from hypothesis.database import DirectoryBasedExampleDatabase

from rebac import app_settings
from spec.surfaces.spicedb import SPICEDB_IMAGE

SPEC_ROOT = Path(__file__).resolve().parent
# The suite's only per-test timeout definition, scaled with the generation budget.
PROFILES = {"dev": (8, 900), "pr": (64, 1800), "nightly": (512, 14400)}


def pytest_configure(config):
    database = DirectoryBasedExampleDatabase(SPEC_ROOT / ".hypothesis" / "examples")
    common = {
        "deadline": None,
        "print_blob": False,
        # The whole-world diff already identifies every differing cell. Keep
        # shrinking, but avoid hundreds of extra worlds for argument explanation.
        "phases": tuple(phase for phase in Phase if phase != Phase.explain),
        # transactional_db enables autocommit, not a shared example transaction.
        # materialize() commits before observing and flushes after every example.
        "suppress_health_check": [HealthCheck.function_scoped_fixture],
    }
    for name, (examples, _) in PROFILES.items():
        hypothesis_settings.register_profile(
            name,
            max_examples=examples,
            derandomize=name == "pr",
            database=None if name == "pr" else database,
            **common,
        )
    hypothesis_settings.load_profile(settings.SPEC_PROFILE)


def pytest_report_header(config):
    return [
        f"REBAC spec: {settings.SPEC_DIMENSIONS}",
        f"SQLite runtime: {sqlite3.sqlite_version}; timeout={PROFILES[settings.SPEC_PROFILE][1]}s",
        "Read settings: "
        + ", ".join(
            f"{name}={getattr(app_settings, name)!r}" for name in settings.SPEC_READ_SETTINGS
        ),
        f"SpiceDB: {settings.SPEC_SPICEDB_ENDPOINT}; expected image {SPICEDB_IMAGE}",
    ]


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(config, items):
    """Validate before -k/--lf deselection, so failed-only reruns still work."""
    with (SPEC_ROOT / "contracts.toml").open("rb") as stream:
        catalogue = tomllib.load(stream)
    contracts = {f"{family}.{name}" for family, entries in catalogue.items() for name in entries}
    # The provisional ids of test_write_gates.py, until the catalogue lists them.
    with (SPEC_ROOT / "contracts_write_gates.toml").open("rb") as stream:
        pending = tomllib.load(stream)
    contracts.update(f"{family}.{name}" for family, entries in pending.items() for name in entries)
    errors = []
    for item in items:
        item.add_marker(pytest.mark.timeout(PROFILES[settings.SPEC_PROFILE][1]))
        ids = {id_ for marker in item.iter_markers("contract") for id_ in marker.args}
        if not ids:
            errors.append(f"{item.nodeid}: missing @pytest.mark.contract")
        for id_ in ids:
            if id_ not in contracts:
                errors.append(f"{item.nodeid}: unknown contract {id_!r}")
    if errors:
        raise pytest.UsageError("Contract catalogue errors:\n" + "\n".join(errors))
    if settings.SPEC_SECOND_DATABASE == "none":
        deselected = [item for item in items if item.get_closest_marker("second_database")]
        items[:] = [item for item in items if item not in deselected]
        config.hook.pytest_deselected(items=deselected)
    return (yield)


def pytest_terminal_summary(terminalreporter):
    """xdist transports public pytest report properties from each worker."""
    for outcome in ("passed", "failed"):
        for report in terminalreporter.stats.get(outcome, ()):
            for name, value in report.user_properties:
                if name.startswith("spec."):
                    terminalreporter.write_line(f"{report.nodeid} {name}: {value}")


@pytest.fixture(scope="session")
def oracle_channel():
    with grpc.insecure_channel(settings.SPEC_SPICEDB_ENDPOINT) as channel:
        # An unavailable oracle is a setup error, never a skipped success.
        grpc.channel_ready_future(channel).result(timeout=10)
        yield channel
