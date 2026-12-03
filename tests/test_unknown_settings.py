"""A ``REBAC_*`` setting the library does not know is named by a system check.

Django keeps every name a settings module defines, and the library reads the names it
knows. A misspelled setting was therefore ignored in silence, and the setting it was meant
for kept its default: ``REBAC_ALOW_SUDO = False`` left ``sudo()`` allowed. ``rebac.W017``
names each such name, as a warning, with the setting it is closest to where one is close.
The names the library knows are those of its table of settings (``rebac.conf._DEFAULTS``),
the ones read only in some configurations included. A setting an earlier release removed
is named as removed (``tests/test_removed_settings.py``).
"""

from __future__ import annotations

import pytest
from django.core import checks
from django.test import override_settings

from rebac import sudo
from rebac.checks import _CHECK_IDS, check_unknown_settings
from rebac.conf import _DEFAULTS, app_settings

UNKNOWN = (
    "{name} is not a setting of django-zed-rebac: the library reads no setting of that "
    "name, so it has no effect."
)
ADVICE = (
    "Correct the name, or remove the setting. A setting of the project's own under the "
    "REBAC_ prefix is reported too: give it another prefix, or silence rebac.W017."
)

# A misspelling, and the setting it was meant for.
MISSPELLED = {
    "REBAC_ALOW_SUDO": "REBAC_ALLOW_SUDO",
    "REBAC_AUDIT_DENIAL": "REBAC_AUDIT_DENIALS",
    "REBAC_CONSTANT_ARMS_REACH": "REBAC_CONSTANT_ARM_REACH",
    "REBAC_ENABLE": "REBAC_ENABLED",
    "REBAC_LOCAL_STORAGE_BACKEND": "REBAC_LOCAL_BACKEND_STORAGE",
    "REBAC_MCP_RESOLVER": "REBAC_MCP_ACTOR_RESOLVER",
    "REBAC_STRICTMODE": "REBAC_STRICT_MODE",
    "REBAC_SUPERUSER_BYPAS": "REBAC_SUPERUSER_BYPASS",
    "REBAC_TRACKED_MODEL": "REBAC_TRACKED_MODELS",
    "REBAC_ZOOKIE_HEADER": "REBAC_ZOOKIE_HEADER_NAME",
}
# Close to no setting. Counted with the prefix every name shares, each would be "close" to
# one: ``REBAC_DEBUG`` and ``REBAC_X`` to ``REBAC_ENABLED``.
UNLIKE_ANY = ["REBAC_BENCH_POLICY", "REBAC_DEBUG", "REBAC_SUDO", "REBAC_X"]


def test_the_defaults_and_the_test_settings_hold_no_unknown_name():
    assert check_unknown_settings() == []


@pytest.mark.parametrize(("name", "meant"), sorted(MISSPELLED.items()))
def test_a_misspelled_setting_is_named_with_the_setting_it_is_closest_to(name, meant):
    assert meant in _DEFAULTS
    with override_settings(**{name: False}):
        [issue] = check_unknown_settings()
    assert issue.id == "rebac.W017"
    assert issue.level == checks.WARNING
    assert issue.msg == UNKNOWN.format(name=name)
    assert issue.hint == f"Did you mean {meant}? {ADVICE}"


@pytest.mark.django_db
def test_the_setting_a_misspelling_was_meant_for_keeps_its_value():
    """Which is why it is named: the project believes it switched ``sudo()`` off."""
    with override_settings(REBAC_ALOW_SUDO=False):
        assert app_settings.REBAC_ALLOW_SUDO is True
        with sudo(reason="still allowed"):
            pass
        assert [issue.id for issue in check_unknown_settings()] == ["rebac.W017"]


@pytest.mark.parametrize("name", UNLIKE_ANY)
def test_a_name_close_to_no_setting_is_named_without_a_suggestion(name):
    with override_settings(**{name: "value"}):
        [issue] = check_unknown_settings()
    assert issue.id == "rebac.W017"
    assert issue.msg == UNKNOWN.format(name=name)
    assert issue.hint == ADVICE


def test_every_setting_the_library_knows_is_set_without_a_word():
    """All of them at once, those read only under another setting's value included."""
    with override_settings(**_DEFAULTS):
        assert check_unknown_settings() == []
    for name in ("REBAC_ZOOKIE_SESSION_KEY", "REBAC_MCP_ACTOR_RESOLVER", "REBAC_SCHEMA_DIR"):
        with override_settings(**{name: "value"}):
            assert check_unknown_settings() == []


def test_the_names_it_knows_are_the_table_of_settings(monkeypatch):
    """No second list: a setting added to the table is known, and suggested, from then on."""
    with override_settings(REBAC_NEW_SWITCH=True, REBAC_NEW_SWICH=True):
        assert [issue.msg.split()[0] for issue in check_unknown_settings()] == [
            "REBAC_NEW_SWICH",
            "REBAC_NEW_SWITCH",
        ]
        monkeypatch.setitem(_DEFAULTS, "REBAC_NEW_SWITCH", False)
        [issue] = check_unknown_settings()
    assert issue.msg.split()[0] == "REBAC_NEW_SWICH"
    assert issue.hint.startswith("Did you mean REBAC_NEW_SWITCH? ")


def test_every_unknown_name_is_named_once_in_the_order_of_the_names():
    with override_settings(REBAC_ZONE=1, REBAC_CACHE_ALIAS="default", REBAC_ALOW_SUDO=False):
        found = check_unknown_settings()
    assert [issue.msg.split()[0] for issue in found] == [
        "REBAC_ALOW_SUDO",
        "REBAC_CACHE_ALIAS",
        "REBAC_ZONE",
    ]
    assert {issue.id for issue in found} == {"rebac.W017"}


def test_a_name_without_the_prefix_is_not_the_librarys_to_name():
    with override_settings(REBAC=1, REBACK_STRICT_MODE=False, MY_REBAC_STRICT_MODE=False):
        assert check_unknown_settings() == []


def test_the_check_runs_with_the_others_and_is_silenced_by_its_id():
    assert _CHECK_IDS["check_unknown_settings"] == ("rebac.W017",)
    with override_settings(REBAC_STRICTMODE=False):
        [issue] = [i for i in checks.run_checks(tags=["rebac"]) if i.id == "rebac.W017"]
        assert issue.msg.startswith("REBAC_STRICTMODE is not a setting")
        assert not issue.is_silenced()
        with override_settings(SILENCED_SYSTEM_CHECKS=["rebac.W017"]):
            assert issue.is_silenced()
