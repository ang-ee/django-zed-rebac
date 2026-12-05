"""Core public types: subject/resource references, check results, Zookie.

Wire-shape mirrors `authzed.api.v1` for SpiceDB-compatible terminology.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

type FieldDenyMode = Literal["allow", "redact", "omit", "raise"]


@dataclass(frozen=True, slots=True)
class ObjectRef:
    """Typed reference to a resource. `<resource_type>:<resource_id>`.

    A `None` id is held as the empty id, the model-level sentinel: no statement
    receives `None` as an object's id.
    """

    resource_type: str
    resource_id: str

    def __post_init__(self) -> None:
        if self.resource_id is None:
            object.__setattr__(self, "resource_id", "")

    def __str__(self) -> str:
        return f"{self.resource_type}:{self.resource_id}"

    @classmethod
    def parse(cls, s: str) -> ObjectRef:
        if ":" not in s:
            raise ValueError(f"Invalid ObjectRef: {s!r} (expected '<type>:<id>')")
        rt, rid = s.split(":", 1)
        return cls(rt, rid)


@dataclass(frozen=True, slots=True)
class SubjectRef:
    """Typed reference to a subject.

    `subject_type:subject_id[#optional_relation]` — `optional_relation` is the
    SpiceDB subject-set notation (e.g. `auth/group:eng#member`).
    """

    object: ObjectRef
    optional_relation: str = ""

    def __str__(self) -> str:
        if self.optional_relation:
            return f"{self.object}#{self.optional_relation}"
        return str(self.object)

    @property
    def subject_type(self) -> str:
        return self.object.resource_type

    @property
    def subject_id(self) -> str:
        return self.object.resource_id

    @classmethod
    def parse(cls, s: str) -> SubjectRef:
        rel = ""
        if "#" in s:
            s, rel = s.split("#", 1)
        return cls(object=ObjectRef.parse(s), optional_relation=rel)

    @classmethod
    def of(cls, type_: str, id_: str, relation: str = "") -> SubjectRef:
        """``id_`` as a string, ``None`` as the empty id (as ``ObjectRef`` holds it)."""
        return cls(ObjectRef(type_, "" if id_ is None else str(id_)), relation)


@dataclass(frozen=True, slots=True)
class WildcardSubject:
    """An enumerated class of concrete subjects, minus finite exclusions.

    Qualified actors are represented separately by ``SubjectRef`` values, even
    when enumerating ``authenticated`` (whose point check admits them).
    """

    subject_type: str
    excluded: frozenset[SubjectRef] = frozenset()

    def __post_init__(self) -> None:
        if (
            not isinstance(self.subject_type, str)
            or not self.subject_type
            or any(character.isspace() or character in ":#*" for character in self.subject_type)
        ):
            raise ValueError("WildcardSubject requires a nonempty subject type")
        if not isinstance(self.excluded, frozenset) or any(
            not isinstance(subject, SubjectRef)
            or subject.subject_type != self.subject_type
            or not subject.subject_id
            or subject.subject_id == "*"
            or subject.optional_relation
            for subject in self.excluded
        ):
            raise ValueError("Wildcard exclusions must be concrete subjects of the same type")

    def covers(self, subject: SubjectRef) -> bool:
        """Whether this class covers one concrete, unqualified identity."""
        return (
            subject.subject_type == self.subject_type
            and bool(subject.subject_id)
            and subject.subject_id != "*"
            and not subject.optional_relation
            and subject not in self.excluded
        )

    def __str__(self) -> str:
        wildcard = f"{self.subject_type}:*"
        return (
            f"{wildcard} - {{{', '.join(sorted(map(str, self.excluded)))}}}"
            if self.excluded
            else wildcard
        )


class PermissionResult(StrEnum):
    """Three-state check result."""

    HAS_PERMISSION = "HAS_PERMISSION"
    NO_PERMISSION = "NO_PERMISSION"
    CONDITIONAL_PERMISSION = "CONDITIONAL_PERMISSION"


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Outcome of a `check_access` call.

    `allowed` is the boolean resolution; `result` carries the three-state value;
    `conditional_on` lists caveat parameter names the caller did not supply (only
    populated when `result == CONDITIONAL_PERMISSION`).
    """

    allowed: bool
    result: PermissionResult = PermissionResult.NO_PERMISSION
    conditional_on: tuple[str, ...] = ()
    reason: str | None = None

    def __bool__(self) -> bool:
        return self.allowed

    @classmethod
    def has(cls, reason: str | None = None) -> CheckResult:
        return cls(True, PermissionResult.HAS_PERMISSION, (), reason)

    @classmethod
    def no(cls, reason: str | None = None) -> CheckResult:
        return cls(False, PermissionResult.NO_PERMISSION, (), reason)

    @classmethod
    def conditional(cls, missing: tuple[str, ...], reason: str | None = None) -> CheckResult:
        return cls(False, PermissionResult.CONDITIONAL_PERMISSION, tuple(missing), reason)


@dataclass(frozen=True, slots=True)
class CheckItem:
    """One item of ``LocalBackend.check_bulk_permissions``: ``subject`` asks ``action`` on ``resource``.

    Mirrors ``authzed.api.v1.CheckBulkPermissionsRequestItem``.
    """

    subject: SubjectRef
    action: str
    resource: ObjectRef
    context: Mapping[str, Any] | None = None


class Consistency(StrEnum):
    """Mirrors SpiceDB's `Consistency` requirement values."""

    MINIMIZE_LATENCY = "minimize_latency"
    AT_LEAST_AS_FRESH = "at_least_as_fresh"
    AT_EXACT_SNAPSHOT = "at_exact_snapshot"
    FULLY_CONSISTENT = "fully_consistent"


@dataclass(frozen=True, slots=True)
class Zookie:
    """Consistency token. Encodes `f"{backend_kind}.{xid}"`.

    Tokens are NOT portable across backends — see ARCHITECTURE.md § Migration safety.
    """

    backend: str
    token: str

    def __str__(self) -> str:
        return f"{self.backend}.{self.token}"

    @classmethod
    def parse(cls, s: str) -> Zookie:
        if "." not in s:
            raise ValueError(f"Invalid Zookie: {s!r}")
        backend, token = s.split(".", 1)
        return cls(backend, token)


@dataclass(frozen=True, slots=True)
class RelationshipTuple:
    """Wire-shape relationship row, matching `authzed.api.v1.Relationship`."""

    resource: ObjectRef
    relation: str
    subject: SubjectRef
    caveat_name: str = ""
    caveat_context: dict[str, Any] = field(default_factory=dict)
    expires_at: Any | None = None  # datetime — typed loosely to keep types.py import-light

    def __str__(self) -> str:
        """Render the canonical wire string, including any subject relation and caveat."""
        target = f"{self.resource}#{self.relation} @ {self.subject}"
        if self.caveat_name:
            target = f"{target} with {self.caveat_name}"
        return target

    def canonical_key(self) -> tuple[str, str, str, str, str, str, str]:
        return (
            self.resource.resource_type,
            self.resource.resource_id,
            self.relation,
            self.subject.subject_type,
            self.subject.subject_id,
            self.subject.optional_relation,
            self.caveat_name,
        )


@dataclass(frozen=True, slots=True)
class RelationshipFilter:
    """Filter for `delete_relationships` and similar lookups.

    Every field uses **wildcard-on-empty** semantics: an empty string means
    "don't filter on this column". To delete exactly one tuple shape where
    e.g. ``caveat_name`` is genuinely empty, use
    :func:`rebac.relationships.delete_relationship` (singular) instead.
    """

    resource_type: str = ""
    resource_id: str = ""
    relation: str = ""
    subject_type: str = ""
    subject_id: str = ""
    optional_subject_relation: str = ""
    caveat_name: str = ""

    def lookups(self) -> dict[str, str]:
        """Django lookups with the wire filter's wildcard-on-empty semantics."""
        from dataclasses import fields

        return {field.name: value for field in fields(self) if (value := getattr(self, field.name))}
