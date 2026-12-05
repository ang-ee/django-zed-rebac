"""Committed fixture cleanup preserves the next world's document identities."""

import pytest
from django.core.management import call_command

from spec import test_security_write_scale as write_scale
from spec.app.models import Doc
from spec.security import security_world
from spec.test_security_drf import ZED, identities


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("SCHEMA.prune-stale", "ENF.with-actor-scopes")
def test_sync_retirement_cleanup_preserves_next_world_identities(tmp_path, monkeypatch):
    # One relationship reproduces the sequence leak; the separate scale test
    # retains its full volume. Exercise that fixture's actual cleanup owner.
    with monkeypatch.context() as patch:
        patch.setattr(write_scale, "COUNT", 1)
        write_scale.test_seventy_thousand_relationships_sync_retirement(
            tmp_path, patch, audit_enabled=True
        )

    # Match TransactionTestCase teardown between the two formerly failing
    # tests: it removes rows but deliberately preserves generated sequences.
    call_command("flush", database="default", interactive=False, verbosity=0, reset_sequences=False)
    with security_world(ZED):
        session, api, _ = identities()
        assert set(Doc.objects.with_actor(session).values_list("pk", flat=True)) == {1}
        assert set(Doc.objects.with_actor(api).values_list("pk", flat=True)) == {2}
