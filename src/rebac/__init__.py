"""django-zed-rebac — drop-in REBAC engine for Django.

See docs/ARCHITECTURE.md for the design contract. The Python module is `rebac`
(per the naming question in CLAUDE.md, choosing the lean `rebac` form
that matches Django convention: hyphens → underscores).

Note: `RebacMixin` is exposed via `__getattr__` so that this package can be
imported during Django app loading without tripping the model metaclass before
the apps registry is ready. Use `from rebac import RebacMixin` from
*application code* (after Django setup); inside another package's models.py
that's the supported import.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any

try:
    __version__ = version("django-zed-rebac")
except PackageNotFoundError:
    __version__ = "0.50.9"

from ._id import resource_id_attr, subject_id_attr
from .actors import (
    ANONYMOUS_ACTOR,
    ActorLike,
    actor_context,
    anonymous_actor,
    asudo,
    asystem_context,
    bearer_token,
    chain_resolvers,
    current_actor,
    current_sudo_reason,
    grant_subject_ref,
    is_anonymous_actor,
    is_sudo,
    rebac_subject,
    set_current_actor,
    sudo,
    system_context,
    to_subject_ref,
)
from .conf import app_settings
from .consistency import (
    current_zookie,
    effective_consistency,
    record_zookie,
    zookie_scope,
)
from .errors import (
    CaveatUnsupportedError,
    MissingActorError,
    NoActorError,
    NoActorResolvedError,
    PermissionDenied,
    PermissionDepthExceeded,
    RebacError,
    RelationshipReadError,
    SchemaError,
)
from .evaluator import PermissionEvaluator, current_evaluator, evaluator_scope
from .preflight import check_new
from .types import (
    CheckItem,
    CheckResult,
    Consistency,
    FieldDenyMode,
    ObjectRef,
    PermissionResult,
    RelationshipTuple,
    SubjectRef,
    WildcardSubject,
    Zookie,
)

if TYPE_CHECKING:
    from .actors import model_identities
    from .audit import aemit as aemit_audit_event
    from .audit import emit as emit_audit_event
    from .backends import LocalBackend, backend
    from .compile.ctes import share_id_sets
    from .decorators import check_permission, rebac_resource, require_permission
    from .expressions import SubjectIdentity, permission_expression
    from .field_backing import GenericTarget, generic_target, proposed_forward_relationships
    from .managers import RebacManager, RebacQuerySet, TrackedManager, TrackedQuerySet
    from .mcp import default_actor_resolver, get_mcp_actor_resolver, rebac_mcp_tool
    from .mixins import RebacMixin, RebacObjectMeta, RebacTrackedMixin
    from .models.schema_write import schema_changes
    from .permissions_mixin import RebacPermissionsMixin
    from .relationships import (
        delete_relationship,
        delete_relationships,
        relationship_rows,
        resolve_subjects,
        write_relationships,
    )
    from .resources import row_alias, to_object_ref, user_subject_type
    from .schema.cache import schema_operation
    from .watch import KEY_CHUNK, by_key, statement_keys


_LAZY = {
    "share_id_sets": ("rebac.compile.ctes", "share_id_sets"),
    "permission_expression": ("rebac.expressions", "permission_expression"),
    "SubjectIdentity": ("rebac.expressions", "SubjectIdentity"),
    "RebacTrackedMixin": ("rebac.mixins", "RebacTrackedMixin"),
    "RebacMixin": ("rebac.mixins", "RebacMixin"),
    "RebacManager": ("rebac.managers", "RebacManager"),
    "RebacQuerySet": ("rebac.managers", "RebacQuerySet"),
    "TrackedManager": ("rebac.managers", "TrackedManager"),
    "TrackedQuerySet": ("rebac.managers", "TrackedQuerySet"),
    "statement_keys": ("rebac.watch", "statement_keys"),
    "by_key": ("rebac.watch", "by_key"),
    "KEY_CHUNK": ("rebac.watch", "KEY_CHUNK"),
    "RebacObjectMeta": ("rebac.mixins", "RebacObjectMeta"),
    "RebacPermissionsMixin": (
        "rebac.permissions_mixin",
        "RebacPermissionsMixin",
    ),
    "LocalBackend": ("rebac.backends", "LocalBackend"),
    "backend": ("rebac.backends", "backend"),
    "require_permission": ("rebac.decorators", "require_permission"),
    "check_permission": ("rebac.decorators", "check_permission"),
    "generic_target": ("rebac.field_backing", "generic_target"),
    "GenericTarget": ("rebac.field_backing", "GenericTarget"),
    "rebac_resource": ("rebac.decorators", "rebac_resource"),
    "write_relationships": ("rebac.relationships", "write_relationships"),
    "relationship_rows": ("rebac.relationships", "relationship_rows"),
    "schema_changes": ("rebac.models.schema_write", "schema_changes"),
    "schema_operation": ("rebac.schema.cache", "schema_operation"),
    "delete_relationship": ("rebac.relationships", "delete_relationship"),
    "delete_relationships": ("rebac.relationships", "delete_relationships"),
    "resolve_subjects": ("rebac.relationships", "resolve_subjects"),
    "to_object_ref": ("rebac.resources", "to_object_ref"),
    "row_alias": ("rebac.resources", "row_alias"),
    "model_identities": ("rebac.actors", "model_identities"),
    "user_subject_type": ("rebac.resources", "user_subject_type"),
    "proposed_forward_relationships": ("rebac.field_backing", "proposed_forward_relationships"),
    "rebac_mcp_tool": ("rebac.mcp", "rebac_mcp_tool"),
    "default_actor_resolver": ("rebac.mcp", "default_actor_resolver"),
    "get_mcp_actor_resolver": ("rebac.mcp", "get_mcp_actor_resolver"),
    "emit_audit_event": ("rebac.audit", "emit"),
    "aemit_audit_event": ("rebac.audit", "aemit"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module 'rebac' has no attribute {name!r}")
    from importlib import import_module

    module = import_module(target[0])
    return getattr(module, target[1])


__all__ = [
    "__version__",
    "resource_id_attr",
    "subject_id_attr",
    # types
    "ObjectRef",
    "SubjectRef",
    "WildcardSubject",
    "CheckResult",
    "CheckItem",
    "PermissionResult",
    "FieldDenyMode",
    "Consistency",
    "Zookie",
    "RelationshipTuple",
    # mixin / managers / metaclasses
    "RebacMixin",
    "RebacTrackedMixin",
    "RebacManager",
    "RebacQuerySet",
    "TrackedManager",
    "TrackedQuerySet",
    "RebacObjectMeta",
    "RebacPermissionsMixin",
    # decorators and checks
    "require_permission",
    "check_permission",
    "schema_operation",
    # polymorphic edges
    "generic_target",
    "GenericTarget",
    "rebac_resource",
    "rebac_subject",
    # mcp adapter
    "rebac_mcp_tool",
    "default_actor_resolver",
    "get_mcp_actor_resolver",
    # backends
    "LocalBackend",
    "backend",
    # actors
    "ActorLike",
    "current_actor",
    "current_sudo_reason",
    "is_sudo",
    "set_current_actor",
    "actor_context",
    "sudo",
    "asudo",
    "system_context",
    "asystem_context",
    "to_subject_ref",
    "grant_subject_ref",
    "to_object_ref",
    "row_alias",
    "model_identities",
    "user_subject_type",
    "proposed_forward_relationships",
    # composable resolvers
    "bearer_token",
    "chain_resolvers",
    # anonymous
    "ANONYMOUS_ACTOR",
    "anonymous_actor",
    "is_anonymous_actor",
    # errors
    "PermissionDenied",
    "MissingActorError",
    "CaveatUnsupportedError",
    "PermissionDepthExceeded",
    "NoActorError",
    "NoActorResolvedError",
    "RelationshipReadError",
    "SchemaError",
    "RebacError",
    # helpers
    "permission_expression",
    "SubjectIdentity",
    "share_id_sets",
    "statement_keys",
    "by_key",
    "KEY_CHUNK",
    "write_relationships",
    "relationship_rows",
    "delete_relationship",
    "delete_relationships",
    "resolve_subjects",
    "schema_changes",
    "emit_audit_event",
    "aemit_audit_event",
    # evaluator
    "PermissionEvaluator",
    "current_evaluator",
    "evaluator_scope",
    # preflight — create-time check against not-yet-persisted resources
    "check_new",
    # consistency
    "current_zookie",
    "record_zookie",
    "zookie_scope",
    "effective_consistency",
    # settings
    "app_settings",
]
