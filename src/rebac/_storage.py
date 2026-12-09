"""Shared layout probes and the once-per-process relationship write guard."""

from __future__ import annotations

import os
import shlex
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from .conf import app_settings

if TYPE_CHECKING:
    from django.db.models import Model

    from .models import Relationship, RelationshipRegistry

copying_storage: ContextVar[bool] = ContextVar("rebac_copying_storage", default=False)
_checked: set[tuple[int, str, str]] = set()
_lock = threading.RLock()


def tables(
    layout: str,
) -> tuple[
    type[Relationship] | type[RelationshipRegistry],
    type[Relationship] | type[RelationshipRegistry],
]:
    from .models import Relationship, RelationshipRegistry

    return (
        (Relationship, RelationshipRegistry)
        if layout == "denormalized"
        else (RelationshipRegistry, Relationship)
    )


@dataclass(frozen=True)
class LayoutRows:
    layout: str
    alias: str
    selected: bool
    alternate: bool

    @property
    def other(self) -> str:
        return "registry" if self.layout == "denormalized" else "denormalized"

    @property
    def message(self) -> str:
        selected, alternate = tables(self.layout)
        return (
            f"Database {self.alias!r}: {self.layout} ({selected._meta.db_table}) has "
            f"{'at least 1 relationship row' if self.selected else '0 relationship rows'}; "
            f"{self.other} ({alternate._meta.db_table}) has at least 1 relationship row."
        )

    @property
    def copy_command(self) -> str:
        return (
            f"python manage.py rebac migrate-storage --to {self.layout} "
            f"--database {shlex.quote(self.alias)}"
        )

    @property
    def repair_hint(self) -> str:
        return (
            f"Pin REBAC_LOCAL_BACKEND_STORAGE={self.other!r} to use the populated layout, "
            f"or stop relationship writes, run `{self.copy_command}`, and keep writes stopped "
            "until all processes use the configured layout. Copy before provisioning grants. "
            "migrate-storage defers storage and stored-policy checks so it can repair this state."
        )

    @property
    def warning_hint(self) -> str:
        _, alternate = tables(self.layout)
        return (
            f"Verify which layout is authoritative. If it is {self.other}, stop writes and run "
            f"`{self.copy_command} --replace`; this deletes the destination before copying. "
            "Keep writes stopped until all processes use the new setting. After verifying "
            f"the cutover and taking a backup, clear only the inactive rows with "
            f"`{alternate.__name__}.objects.using({self.alias!r}).all().delete()` "
            "(import from rebac.models); keep both tables."
        )


def probe_layout(layout: str, using: str) -> LayoutRows:
    selected, alternate = tables(layout)
    return LayoutRows(
        layout,
        using,
        selected.objects.using(using).exists(),
        alternate.objects.using(using).exists(),
    )


def guard_relationship_write(using: str, model: type[Model] | None = None) -> None:
    """Refuse a first write that would disguise E031 as two populated tables."""
    if copying_storage.get():
        return
    layout = app_settings.REBAC_LOCAL_BACKEND_STORAGE
    if model is not None and model._meta.concrete_model is not tables(layout)[0]:
        return  # Explicit writes to an inactive table do not disarm E031.
    key = (os.getpid(), using, layout)
    with _lock:
        if key in _checked:
            return
        rows = probe_layout(layout, using)
        if not rows.selected and rows.alternate:
            raise ImproperlyConfigured(f"rebac.E031: {rows.message} {rows.repair_hint}")
        _checked.add(key)


def reset_write_guard() -> None:
    """A settings override selects a new store, including in Django tests."""
    with _lock:
        _checked.clear()
