"""MCP transport authentication outranks metadata, even after explicit opt-in."""

from types import SimpleNamespace

import pytest
from django.test import override_settings
from hypothesis import given
from hypothesis import strategies as st

from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    current_actor,
    write_relationships,
)
from rebac.errors import NoActorDenied
from rebac.mcp import rebac_mcp_tool
from spec.security import security_world

ZED = """
definition spec/person {}
definition spec/tool {
    relation runner: spec/person
    permission use = runner
}
"""


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract(
    "INT.mcp-resolver-first", "INT.mcp-invalid-identity", "INT.mcp-check-then-body"
)
@given(st.sampled_from(["spec/person:allowed", "spec/person:other", "bad", "", None]))
def test_transport_actor_wins(metadata):
    allowed = SubjectRef.of("spec/person", "allowed")
    denied = SubjectRef.of("spec/person", "other")
    ctx = SimpleNamespace(request_context=SimpleNamespace(meta={"actor_subject": metadata}))
    with security_world(ZED):
        write_relationships([RelationshipTuple(ObjectRef("spec/tool", "1"), "runner", allowed)])

        @rebac_mcp_tool(resource_type="spec/tool", resource_id="1", action="use")
        def tool(ctx):
            return current_actor()

        for resolver in ("default_actor_resolver", "metadata_actor_resolver"):
            with override_settings(REBAC_MCP_ACTOR_RESOLVER=f"rebac.mcp.{resolver}"):
                with actor_context(denied), pytest.raises(PermissionDenied):
                    tool(ctx)
                with actor_context(allowed):
                    assert tool(ctx) == allowed
                    assert current_actor() == allowed


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.mcp-no-actor", "INT.mcp-resolver-first", "INT.mcp-invalid-identity")
@given(st.sampled_from(["spec/person:allowed", "bad", "", None]))
def test_metadata_requires_explicit_server_side_opt_in(metadata):
    allowed = SubjectRef.of("spec/person", "allowed")
    ctx = SimpleNamespace(request_context=SimpleNamespace(meta={"actor_subject": metadata}))
    with security_world(ZED):
        write_relationships([RelationshipTuple(ObjectRef("spec/tool", "1"), "runner", allowed)])

        @rebac_mcp_tool(resource_type="spec/tool", resource_id="1", action="use")
        def tool(ctx):
            return current_actor()

        with pytest.raises(NoActorDenied):
            tool(ctx)
        with override_settings(REBAC_MCP_ACTOR_RESOLVER="rebac.mcp.metadata_actor_resolver"):
            if metadata == str(allowed):
                assert tool(ctx) == allowed
            else:
                with pytest.raises(NoActorDenied):
                    tool(ctx)
        assert current_actor() is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.mcp-no-actor", "INT.mcp-resolver-first")
def test_anonymous_transport_allows_explicit_metadata_resolver():
    from rebac import anonymous_actor

    allowed = SubjectRef.of("spec/person", "allowed")
    ctx = SimpleNamespace(request_context=SimpleNamespace(meta={"actor_subject": str(allowed)}))
    with security_world(ZED):
        write_relationships([RelationshipTuple(ObjectRef("spec/tool", "1"), "runner", allowed)])

        @rebac_mcp_tool(resource_type="spec/tool", resource_id="1", action="use")
        def tool(ctx):
            return current_actor()

        with actor_context(anonymous_actor()):
            with pytest.raises(NoActorDenied):
                tool(ctx)
            with override_settings(REBAC_MCP_ACTOR_RESOLVER="rebac.mcp.metadata_actor_resolver"):
                assert tool(ctx) == allowed
            assert current_actor() == anonymous_actor()
