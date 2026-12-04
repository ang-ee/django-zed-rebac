"""Oracle-backed regressions beyond the small acyclic generated grammar."""

import pytest

from rebac import app_settings
from spec.scenarios.semantics_fixes import (
    SAME_TYPE_WILDCARD,
    SET_EXCLUSION,
    WILDCARD_ALGEBRA,
    deep_membership,
)
from spec.test_semantics import assert_world

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.spicedb, pytest.mark.slow]


@pytest.mark.contract("SEM.subject-set-actor-self", "SEM.arrow-to-relation", "SEM.exclusion")
def test_subject_set_exclusion(oracle_channel):
    assert_world(SET_EXCLUSION, oracle_channel, subject_sets=True)


@pytest.mark.contract("SEM.wildcard-under-exclusion", "SEM.intersection", "SEM.union")
def test_wildcard_set_algebra(oracle_channel):
    assert_world(WILDCARD_ALGEBRA, oracle_channel)


@pytest.mark.contract("SEM.wildcard-through-subject-set", "SCHEMA.spicedb-accepts-same")
def test_same_type_wildcard_exemption(oracle_channel):
    assert_world(SAME_TYPE_WILDCARD, oracle_channel)
    assert_world(SAME_TYPE_WILDCARD, oracle_channel, subject_sets=True)


@pytest.mark.contract("SEM.nested-groups", "SEM.subject-set-actor-self", "SEM.exclusion")
@pytest.mark.parametrize("shape", ("one_type", "cross_type", "multiple_edges"))
def test_membership_beyond_depth_limit(oracle_channel, shape):
    scenario = deep_membership(app_settings.REBAC_DEPTH_LIMIT + 2, shape)
    assert_world(scenario, oracle_channel)
    assert_world(scenario, oracle_channel, subject_sets=True)
