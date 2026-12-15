"""Independent pytest root, profiles, public contracts and external oracle."""

import hashlib
import json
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
CATALOGUE = pytest.StashKey[dict[str, str]]()
NAMED = pytest.StashKey[set[str]]()
DURATIONS = pytest.StashKey[dict[str, float]]()


REGISTRY_SLOWDOWN = 2.5


def pr_budget(measured_seconds=0):
    """Scale a heavy property's 64-example CI timing to 90s, only in PRs.

    Callers round up the slowest completed measurement from PR run 49340121261,
    scaled to 64 examples, over the non-registry configurations.
    Leave headroom below 120s for generation variance and worker contention.
    Dev/nightly retain their profile counts; independent liveness samples do too.
    """
    examples = PROFILES[settings.SPEC_PROFILE][0]
    if settings.SPEC_PROFILE == "pr" and measured_seconds:
        # GitHub runs of the registry layout (client binding) took up to about twice
        # the measured time; budget for 2.5x there.
        if settings.SPEC_LAYOUT == "registry":
            measured_seconds *= REGISTRY_SLOWDOWN
        examples = min(examples, max(1, int(examples * 90 / measured_seconds)))
    return hypothesis_settings(max_examples=examples)


def pytest_addoption(parser):
    parser.addoption(
        "--spec-durations-output",
        help="Write measured per-test seconds separately from the immutable split input",
    )


def pytest_configure(config):
    with (SPEC_ROOT / "contracts.toml").open("rb") as stream:
        catalogue = tomllib.load(stream)
    config.stash[CATALOGUE] = {
        f"{family}.{name}": entry["priority"]
        for family, entries in catalogue.items()
        for name, entry in entries.items()
    }
    config.stash[NAMED] = set()
    config.stash[DURATIONS] = {}
    # xdist's controller receives every phase report; workers never write timings.
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(DurationRecorder(config), "spec-durations")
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
    contracts = config.stash[CATALOGUE]
    errors = []
    for item in items:
        item.add_marker(pytest.mark.timeout(PROFILES[settings.SPEC_PROFILE][1]))
        ids = {id_ for marker in item.iter_markers("contract") for id_ in marker.args}
        config.stash[NAMED].update(ids)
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


def pytest_sessionfinish(session):
    config = session.config
    if hasattr(config, "workeroutput"):
        config.workeroutput["spec_contracts"] = sorted(config.stash[NAMED])
    elif path := config.getoption("spec_durations_output"):
        Path(path).write_text(
            json.dumps(config.stash[DURATIONS], sort_keys=True, indent=2, ensure_ascii=False) + "\n"
        )


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    # Crashed workers have not sent workeroutput; keep their original failure.
    if error is None:
        node.config.stash[NAMED].update(node.workeroutput.get("spec_contracts", ()))


class DurationRecorder:
    def __init__(self, config):
        self.config = config

    def pytest_runtest_logreport(self, report):
        durations = self.config.stash[DURATIONS]
        durations[report.nodeid] = durations.get(report.nodeid, 0) + report.duration
        if report.failed:
            # Keep the counterexample even if another worker later hits the
            # outer CI wall-time limit before pytest's terminal summary.
            reporter = self.config.pluginmanager.get_plugin("terminalreporter")
            reporter.section(f"Failure: {report.nodeid}")
            reporter.write_line(report.longreprtext)


def pytest_terminal_summary(terminalreporter):
    """xdist transports public pytest report properties from each worker."""
    config = terminalreporter.config
    catalogue, named = config.stash[CATALOGUE], config.stash[NAMED]
    terminalreporter.section("Contract catalogue (informational for 0.42.0)")
    terminalreporter.write_line(
        "Named by collected tests before selection/sharding; not a pass count."
    )
    for priority in ("P1", "P2", "P3"):
        entries = {id_ for id_, value in catalogue.items() if value == priority}
        terminalreporter.write_line(f"{priority}: {len(entries & named)}/{len(entries)} named")
    missing = sorted(
        id_ for id_, priority in catalogue.items() if priority == "P1" and id_ not in named
    )
    terminalreporter.write_line(f"P1 without a collected test ({len(missing)}):")
    for id_ in missing:
        terminalreporter.write_line(f"  {id_}")
    for outcome in ("passed", "failed"):
        for report in terminalreporter.stats.get(outcome, ()):
            for name, value in report.user_properties:
                if name.startswith("spec."):
                    terminalreporter.write_line(f"{report.nodeid} {name}: {value}")


@pytest.fixture(scope="session")
def django_db_modify_db_settings(django_db_modify_db_settings, pytestconfig):
    """Keep local matrix shards isolated even after a timed-out predecessor.

    pytest-django has already applied its worker suffix. The two configured
    authorization stores remain distinct. Only spec-app migrations suspend
    preparation; contrib and rebac migrations retain the configured threshold.
    """
    from django.db.migrations import Migration

    if group := pytestconfig.getoption("group", None):
        configuration = hashlib.sha256(settings.SPEC_DIMENSIONS.encode()).hexdigest()[:8]
        for database in settings.DATABASES.values():
            if database["ENGINE"] in {"django.db.backends.postgresql", "django.db.backends.mysql"}:
                name = database["TEST"]["NAME"]
                database["TEST"]["NAME"] = f"{name}_{configuration}_s{group}"

    def spec_ddl(method):
        def run(migration, state, schema_editor, *args, **kwargs):
            connection = schema_editor.connection
            raw = connection.connection
            suspend = (
                migration.app_label == "spec_app"
                and connection.vendor == "postgresql"
                and raw.prepare_threshold == 0
            )
            if suspend:
                raw.prepare_threshold = None
            try:
                return method(migration, state, schema_editor, *args, **kwargs)
            finally:
                if suspend:
                    raw.prepare_threshold = 0

        return run

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Migration, "apply", spec_ddl(Migration.apply))
        patch.setattr(Migration, "unapply", spec_ddl(Migration.unapply))
        yield


@pytest.fixture(scope="session")
def django_db_setup(django_db_setup, django_db_blocker, django_db_modify_db_settings):
    """Keep autovacuum's timing out of the specification's results.

    Autovacuum analyzes a table once enough rows changed. A table an earlier
    test emptied can then carry an "empty" estimate into the next test's bulk
    writes, so outcomes would depend on when it ran. Robustness to such
    statistics is guarded by tests/test_capture_plans.py (issue #113).
    """
    from django.db import connections

    with django_db_blocker.unblock():
        for alias in settings.DATABASES:
            connection = connections[alias]
            # pytest-django creates only the databases the selected tests use;
            # never touch an alias that still names its configured database.
            test_name = connection.settings_dict.get("TEST", {}).get("NAME")
            if connection.vendor != "postgresql" or connection.settings_dict["NAME"] != test_name:
                continue
            with connection.cursor() as cursor:
                for table in connection.introspection.table_names(cursor):
                    cursor.execute(
                        f"ALTER TABLE {connection.ops.quote_name(table)} "
                        "SET (autovacuum_enabled = false)"
                    )


@pytest.fixture(scope="session")
def oracle_channel():
    with grpc.insecure_channel(settings.SPEC_SPICEDB_ENDPOINT) as channel:
        # An unavailable oracle is a setup error, never a skipped success.
        grpc.channel_ready_future(channel).result(timeout=10)
        yield channel


@pytest.fixture
def supported_startup_models(monkeypatch):
    """Keep the unrelated negative DB_SET_DEFAULT fixture out of startup checks."""
    from django.db import connection, models

    from spec.app.models import WriteDBPost

    if not connection.features.supports_on_delete_db_default:
        # Opt-in only: the write-gate specs still exercise its refused declaration.
        monkeypatch.setattr(
            WriteDBPost._meta.get_field("defaulted").remote_field, "on_delete", models.DB_SET_NULL
        )
