"""Independent pytest root, profiles, public contracts and external oracle."""

import tomllib
from pathlib import Path

import grpc
import pytest
from django.conf import settings
from hypothesis import HealthCheck
from hypothesis import settings as hypothesis_settings
from hypothesis.database import DirectoryBasedExampleDatabase

from spec.surfaces.spicedb import SPICEDB_IMAGE

SPEC_ROOT = Path(__file__).resolve().parent


def pytest_configure(config):
    database = DirectoryBasedExampleDatabase(SPEC_ROOT / ".hypothesis" / "examples")
    common = {
        "deadline": None,
        "print_blob": True,
        # Fixtures establish only the outer Django test transaction and shared
        # transport. materialize() rolls back every generated/shrink example;
        # each SpiceDB instance has its own token, not a function-scoped token.
        "suppress_health_check": [HealthCheck.function_scoped_fixture],
    }
    hypothesis_settings.register_profile("dev", max_examples=8, database=database, **common)
    hypothesis_settings.register_profile("pr", max_examples=64, derandomize=True, **common)
    hypothesis_settings.register_profile("nightly", max_examples=512, database=database, **common)
    hypothesis_settings.load_profile(settings.SPEC_PROFILE)


def pytest_report_header(config):
    return [
        f"REBAC spec: {settings.SPEC_DIMENSIONS}",
        f"SpiceDB: {settings.SPEC_SPICEDB_ENDPOINT}; expected image {SPICEDB_IMAGE}",
    ]


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(config, items):
    """Validate before -k/--lf deselection, so failed-only reruns still work."""
    with (SPEC_ROOT / "contracts.toml").open("rb") as stream:
        contracts = tomllib.load(stream)["contracts"]
    covered = set()
    errors = []
    for item in items:
        ids = {id_ for marker in item.iter_markers("contract") for id_ in marker.args}
        if not ids:
            errors.append(f"{item.nodeid}: missing @pytest.mark.contract")
        for id_ in ids:
            if id_ not in contracts:
                errors.append(f"{item.nodeid}: unknown contract {id_!r}")
        covered.update(ids)
    # Explicit node selection is allowed in a fix loop. With the whole root
    # collected, every catalogue entry must have a test, even before filtering.
    if not any("::" in arg for arg in config.args):
        errors.extend(f"{id_}: no collected test" for id_ in sorted(contracts.keys() - covered))
    if errors:
        raise pytest.UsageError("Contract catalogue errors:\n" + "\n".join(errors))
    return (yield)


@pytest.fixture(scope="session")
def oracle_channel():
    with grpc.insecure_channel(settings.SPEC_SPICEDB_ENDPOINT) as channel:
        # An unavailable oracle is a setup error, never a skipped success.
        grpc.channel_ready_future(channel).result(timeout=10)
        yield channel
