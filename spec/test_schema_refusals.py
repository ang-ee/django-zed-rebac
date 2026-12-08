"""Schema admission through public installation, commands, and Django checks."""

from io import StringIO

import grpc
import pytest
from authzed.api import v1
from django.apps import apps
from django.core import checks
from django.core.management import call_command
from django.core.management.base import CommandError

from rebac import SchemaError
from rebac.backends import reset_backend
from rebac.testing import install_schema
from spec.scenarios.examples import TRANSITIVE_WILDCARD
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True, databases="__all__"),
    pytest.mark.spicedb,
    pytest.mark.contract("SCHEMA.spicedb-accepts-same", "SCHEMA.build-zed"),
]
REFUSALS = (
    pytest.param(
        TRANSITIVE_WILDCARD.zed,
        "wildcard relations cannot be transitively included",
        marks=pytest.mark.contract("SEM.wildcard-through-subject-set"),
        id="transitive-wildcard",
    ),
    pytest.param(
        "definition spec/doc {\n    relation reader: missing/type\n}",
        "undefined subject type",
        marks=pytest.mark.contract("SCHEMA.undefined-reference"),
        id="undefined-type",
    ),
    pytest.param(
        "definition spec/doc {\n    relation reader: missing/type#member\n}",
        "undefined subject type",
        marks=pytest.mark.contract("SCHEMA.undefined-reference"),
        id="undefined-set-type",
    ),
    pytest.param(
        """
        definition auth/user {}
        definition spec/group {
            relation member: auth/user
        }
        definition spec/doc {
            relation grp: spec/group | spec/group:*
            permission read = grp->member
        }
        """,
        "wildcard relations cannot be used on the left side of arrows",
        id="wildcard-arrow",
    ),
    pytest.param(
        """
        definition auth/user {}
        definition spec/group {
            relation public: auth/user:*
            relation alias: spec/group#public
        }
        definition spec/doc {
            relation reader: spec/group#alias
        }
        """,
        "wildcard relations cannot be transitively included",
        marks=pytest.mark.contract("SEM.wildcard-through-subject-set"),
        id="indirect-wildcard",
    ),
    pytest.param(
        """
        definition auth/user {
            relation reader: auth/user
        }
        definition spec/group {
            relation public: auth/user:*
            relation alias: spec/group#public
            permission read = alias->reader
        }
        """,
        "wildcard relations cannot be used on the left side of arrows",
        id="indirect-wildcard-arrow",
    ),
)


@pytest.mark.parametrize("text, reason", REFUSALS)
def test_schema_refusal(oracle_channel, tmp_path, monkeypatch, text, reason):
    oracle = SpiceDB(oracle_channel)
    with pytest.raises(grpc.RpcError) as remote:
        oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=text), **oracle.rpc)
    assert remote.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    if "undefined" in reason:
        assert "missing/type" in remote.value.details()
    else:
        assert reason in remote.value.details()
    try:
        with pytest.raises(SchemaError, match=reason):
            install_schema(text)
    finally:
        reset_backend()
    source = tmp_path / "permissions.zed"
    source.write_text(text)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    for command in ("sync", "check", "build-zed"):
        output = StringIO()
        arguments = {"out": str(tmp_path / "effective.zed")} if command == "build-zed" else {}
        with pytest.raises(CommandError) as local:
            call_command("rebac", command, stdout=output, stderr=output, **arguments)
        assert reason in output.getvalue() + str(local.value)
    issues = checks.run_checks(tags=["rebac"], databases=["default"])
    assert any(issue.id == "rebac.E029" and reason in str(issue) for issue in issues), issues
    assert not (tmp_path / "effective.zed").exists()


@pytest.mark.contract("SCHEMA.sync-cross-package", "SCHEMA.undefined-reference")
def test_cross_app_type_definition(oracle_channel, tmp_path, monkeypatch):
    fragments = {
        "spec_app": "definition spec/group { relation member: auth/user }",
        "auth": "definition auth/user {}",
    }
    for label, text in fragments.items():
        source = tmp_path / f"{label}.zed"
        source.write_text(text)
        monkeypatch.setattr(apps.get_app_config(label), "rebac_schema", str(source), raising=False)
    try:
        for command in ("check", "sync", "build-zed"):
            arguments = {"out": str(tmp_path / "effective.zed")} if command == "build-zed" else {}
            call_command("rebac", command, stdout=StringIO(), **arguments)
        assert not [
            issue
            for issue in checks.run_checks(tags=["rebac"], databases=["default"])
            if issue.id == "rebac.E029"
        ]
        oracle = SpiceDB(oracle_channel)
        oracle.schema.WriteSchema(
            v1.WriteSchemaRequest(schema=(tmp_path / "effective.zed").read_text()), **oracle.rpc
        )
    finally:
        reset_backend()
        call_command("flush", interactive=False, verbosity=0)
