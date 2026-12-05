"""SchemaOverride — Tier 2 admin-editable tweaks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models

from .schema_write import SchemaRow


class SchemaOverride(SchemaRow):
    _audit_target: str | None = None
    _audit_decision: bool | None = None

    if TYPE_CHECKING:
        target_ct_id: int
        created_by_id: int | None

    KIND_TIGHTEN = "tighten"
    KIND_LOOSEN = "loosen"
    KIND_DISABLE = "disable"
    KIND_EXTEND = "extend"
    KIND_RECAVEAT = "recaveat"

    KIND_CHOICES = [
        (KIND_TIGHTEN, "Tighten"),
        (KIND_LOOSEN, "Loosen"),
        (KIND_DISABLE, "Disable"),
        (KIND_EXTEND, "Extend"),
        (KIND_RECAVEAT, "Recaveat"),
    ]

    kind = models.CharField(max_length=16, choices=KIND_CHOICES)
    target_ct = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    target_pk = models.PositiveIntegerField()
    target = GenericForeignKey("target_ct", "target_pk")
    expression = models.TextField()
    reason = models.TextField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta(SchemaRow.Meta):
        app_label = "rebac"
        indexes = [
            models.Index(fields=["target_ct", "target_pk"], name="rebac_ovr_target_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.kind}:{self.target_ct}/{self.target_pk}"

    def _audit_target_repr(self) -> str:
        cached = getattr(self, "_audit_target", None)
        if cached is not None:
            return str(cached)
        try:
            ct = self.target_ct
            return f"{self.kind}:{ct.app_label}.{ct.model}/{self.target_pk}"
        except ContentType.DoesNotExist:
            return f"{self.kind}:?/{self.target_pk}"

    def _audit_payload(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "expression": self.expression,
            "reason": self.reason,
            "target_ct_id": self.target_ct_id,
            "target_pk": self.target_pk,
            "created_by_id": self.created_by_id,
            "expires_at": self.expires_at.isoformat() if self.expires_at is not None else None,
        }

    def _audit_change(
        self,
        *,
        created: bool = False,
        updated: bool = False,
        before: dict[str, Any] | None = None,
        using: str | None = None,
        auditing: bool | None = None,
    ) -> None:
        from ..actors import current_actor
        from ..audit import audit_enabled, emit
        from ..backends import reset_backend
        from .audit import PermissionAuditEvent

        reset_backend()
        if not audit_enabled(auditing):
            return
        payload = self._audit_payload()
        actor = current_actor()
        emit(
            PermissionAuditEvent.KIND_OVERRIDE_CREATE
            if created
            else PermissionAuditEvent.KIND_OVERRIDE_UPDATE
            if updated
            else PermissionAuditEvent.KIND_OVERRIDE_DELETE,
            actor=actor,
            origin=actor,
            target_repr=self._audit_target_repr(),
            before=before if updated else None if created else payload,
            after=payload if created or updated else None,
            reason=self.reason or "",
            defer_to_commit=False,
            using=using or self._state.db,
            _auditing=True,
        )

    def _write_effects(
        self, *, created: bool = False, deleted: bool = False, auditing: bool
    ) -> None:
        from ..backends import reset_backend

        if created or deleted:
            self._audit_change(created=created, auditing=auditing)
        else:
            reset_backend()
