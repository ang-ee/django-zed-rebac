"""Five settings nothing read are removed, and ``default_app_config`` with them.

``REBAC_RELATIONSHIP_MODEL``, ``REBAC_DEFAULT_CONSISTENCY``, ``REBAC_CACHE_ALIAS``,
``REBAC_LOOKUP_CACHE_TTL`` and ``REBAC_GC_INTERVAL_SECONDS`` each had a default and a row
in the settings catalog, and no code read them: setting one changed nothing. 0.39.0 called
them reserved and reported a wrongly typed value of one as ``rebac.W015``. They are
settings of the library no longer. A project that still sets one is told that it was
removed and never had an effect (``rebac.W017``), whatever its value, and ``rebac.W015``
is retired.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from django.apps import apps
from django.core import checks
from django.test import override_settings

import rebac
from rebac.checks import _CHECK_IDS, check_setting_types, check_unknown_settings
from rebac.conf import _DEFAULTS, _REMOVED, _TYPES, app_settings

REMOVED = [
    "REBAC_CACHE_ALIAS",
    "REBAC_DEFAULT_CONSISTENCY",
    "REBAC_GC_INTERVAL_SECONDS",
    "REBAC_LOOKUP_CACHE_TTL",
    "REBAC_RELATIONSHIP_MODEL",
]
# What 0.39.0 accepted for each, and what it reported as W015.
VALUES = ["default", 300, None]
ARCHITECTURE = Path(__file__).resolve().parents[1] / "docs" / "ARCHITECTURE.md"


@pytest.mark.parametrize("name", REMOVED)
def test_a_removed_setting_is_no_setting_of_the_library(name):
    assert name not in _DEFAULTS
    assert name not in _TYPES
    with pytest.raises(AttributeError, match=f"Unknown REBAC setting: '{name}'"):
        getattr(app_settings, name)
    with override_settings(**{name: "set"}):
        with pytest.raises(AttributeError, match=f"Unknown REBAC setting: '{name}'"):
            getattr(app_settings, name)


@pytest.mark.parametrize("name", REMOVED)
def test_no_module_names_a_removed_setting_but_the_table_of_removed_ones(name):
    """Nothing read them, and nothing does: each is named once, where it is listed as removed."""
    package = Path(rebac.__file__).parent
    named = {
        path.relative_to(package).as_posix(): text.count(name)
        for path in sorted(package.rglob("*.py"))
        if name in (text := path.read_text(encoding="utf-8"))
    }
    assert named == {"conf.py": 1}
    assert _REMOVED[name] == "0.39.1"


@pytest.mark.parametrize(
    ("name", "value"),
    [pytest.param(name, value, id=f"{name}={value!r}") for name in REMOVED for value in VALUES],
)
def test_a_removed_setting_a_project_still_sets_is_named_as_removed(name, value):
    """Whatever its value: none ever had an effect. No spelling is suggested for it."""
    with override_settings(**{name: value}):
        assert check_setting_types() == []
        [issue] = check_unknown_settings()
    assert issue.id == "rebac.W017"
    assert issue.level == checks.WARNING
    assert issue.msg == (
        f"{name} was removed in 0.39.1 and never had an effect: the library did not read it."
    )
    assert issue.hint == f"Remove {name} from the settings."


def test_no_check_reports_w015():
    assert "rebac.W015" not in {check_id for ids in _CHECK_IDS.values() for check_id in ids}
    assert _CHECK_IDS["check_setting_types"] == ("rebac.E028",)
    with override_settings(REBAC_LOOKUP_CACHE_TTL="60", REBAC_CACHE_ALIAS=None):
        reported = {issue.id for issue in checks.run_checks(tags=["rebac"])}
    assert "rebac.W015" not in reported
    assert "rebac.W017" in reported


def test_the_settings_catalog_lists_the_settings_of_the_library_and_no_other():
    text = ARCHITECTURE.read_text(encoding="utf-8")
    catalog = text.split("\n## Settings catalog\n", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| `(REBAC_[A-Z_]+)` \|", catalog, flags=re.MULTILINE)
    assert sorted(rows) == sorted(_DEFAULTS)


def test_constant_arm_reach_is_registered_but_has_no_runtime_reader():
    """Proposal 0026 deliberately registers an inert switch before implementing its readers."""
    name = "REBAC_CONSTANT_ARM_REACH"
    assert _DEFAULTS[name] is False
    assert name not in _REMOVED
    package = Path(rebac.__file__).parent
    readers = [
        path.relative_to(package).as_posix()
        for path in sorted(package.rglob("*.py"))
        if path != package / "conf.py" and name in path.read_text(encoding="utf-8")
    ]
    assert readers == []


def test_the_check_table_retires_w015_and_lists_every_id_a_check_reports():
    """An id that is no longer reported is retired, not reused: its row says so."""
    text = ARCHITECTURE.read_text(encoding="utf-8")
    table = text.split("System checks (in `rebac/checks.py`):", 1)[1].split("\n---\n", 1)[0]
    rows = dict(re.findall(r"^\| `(rebac\.[EW]\d+)` \| ([^|]+?) \|", table, flags=re.MULTILINE))
    assert rows["rebac.W015"] == "Retired"
    assert rows["rebac.W017"] == "Warning"
    reported = {check_id for ids in _CHECK_IDS.values() for check_id in ids}
    assert [
        check_id for check_id in sorted(reported) if rows.get(check_id) in (None, "Retired")
    ] == []


def test_the_package_names_no_default_app_config():
    """Django has not read it since 3.2: it finds the one ``AppConfig`` of ``rebac.apps``."""
    assert "default_app_config" not in vars(rebac)
    assert not hasattr(rebac, "default_app_config")
    assert type(apps.get_app_config("rebac")).__qualname__ == "RebacConfig"
