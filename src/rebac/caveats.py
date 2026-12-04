"""Caveat compilation and evaluation.

Caveats are CEL expressions parameterised by typed inputs that come from two
sources:

  - **static context**: stored on the `Relationship` row at write time
    (`Relationship.caveat_context`). Common pattern: pin the high half
    (`expires_at`) on the row and let the request supply the low half
    (`now`).
  - **dynamic context**: passed to `check_access(context=...)` at check time.

The two are merged with **static > dynamic** precedence, mirroring SpiceDB.
Request context can supply missing inputs but cannot override pinned policy.

Evaluation is tri-state:

  - `(True, ())`   — caveat is satisfied; the row counts.
  - `(False, ())`  — caveat denies; the row is treated as if absent.
  - `(None, missing)` — required parameters are missing in *both* contexts;
    the row is conditional. The caller surfaces this as
    `CheckResult.conditional(missing=...)` when no unconditional path
    matches.

`cel-python` is an optional dependency; importing this module never imports
`celpy`. The first call to `compile_caveat()` triggers the import and raises
`CaveatUnsupportedError` (with a `pip install` hint) if `celpy` is absent.
That keeps installations without caveat usage zero-cost.
"""

from __future__ import annotations

import hashlib
import importlib.util
from collections.abc import Mapping
from threading import Lock
from typing import TYPE_CHECKING, Any

from .errors import CaveatUnsupportedError
from .schema.ast import Caveat
from .schema.serialization import digest

if TYPE_CHECKING:
    # Imported only for type-checkers. The runtime import is lazy.
    import celpy  # noqa: F401


def instance_key(name: str, context: Mapping[str, Any] | None) -> str:
    """Write-owned label of a pinned payload, independent of its verdict.

    Database JSON serialization can change numeric representation. Reads use
    the stored label together with the stored context, without rehashing it.
    Distinct labels may identify equivalent stored contexts; differing contexts
    must never share a label (in particular, keep ``1`` and ``1.0`` distinct).
    """
    return digest({"caveat": name, "context": dict(context or {})}) if name else ""


# Module-level compile cache, keyed by (caveat_name, expression_hash) so a
# silent edit-in-place to a caveat body re-compiles. The hash is sha256 over
# the raw expression text — deterministic and collision-resistant for our
# use.
_compile_cache: dict[tuple[str, str], Any] = {}
_compile_lock = Lock()


# Lazy module handle for celpy. None = not yet attempted; the
# CaveatUnsupportedError sentinel = attempted and failed.
_CELPY_MODULE: Any = None
_CELPY_TRIED: bool = False


def _load_celpy() -> Any:
    """Import `celpy` on first use. Raises `CaveatUnsupportedError` if absent."""
    global _CELPY_MODULE, _CELPY_TRIED
    if _CELPY_TRIED:
        if _CELPY_MODULE is None:
            raise CaveatUnsupportedError(
                "Caveat evaluation requires cel-python. "
                "Install with `pip install django-zed-rebac[caveats]`."
            )
        return _CELPY_MODULE
    _CELPY_TRIED = True
    # Presence check first so the import below can't raise — keeps the
    # optional dependency truly optional without guarding the import.
    if importlib.util.find_spec("celpy") is None:  # pragma: no cover
        raise CaveatUnsupportedError(
            "Caveat evaluation requires cel-python. "
            "Install with `pip install django-zed-rebac[caveats]`."
        )
    import celpy as _cel

    _CELPY_MODULE = _cel
    return _cel


def _expression_hash(expression: str) -> str:
    return hashlib.sha256(expression.encode("utf-8")).hexdigest()


def compile_caveat(caveat: Caveat) -> Any:
    """Compile a CEL expression once; cached at module level.

    Cache key: `(caveat.name, sha256(caveat.expression))`. Editing a caveat's
    body invalidates only that entry. Returns the celpy `Runner` (the program
    instance produced by `Environment.program(ast)`).
    """
    key = (caveat.name, _expression_hash(caveat.expression))
    cached = _compile_cache.get(key)
    if cached is not None:
        return cached
    with _compile_lock:
        # Re-check inside the lock.
        cached = _compile_cache.get(key)
        if cached is not None:
            return cached
        cel = _load_celpy()
        env = cel.Environment()
        try:
            ast = env.compile(caveat.expression)
        except Exception as exc:
            # Broad on purpose: cel-python decides what its parser raises, and a
            # caveat that does not compile is always this one error to a check.
            raise CaveatUnsupportedError(
                f"Failed to compile caveat {caveat.name!r}: {exc}"
            ) from exc
        program = env.program(ast)
        _compile_cache[key] = program
        return program


def _coerce_param(value: Any, type_name: str, cel: Any) -> Any:
    """Map a Python / JSON value to the appropriate CEL type.

    `caveat_context` round-trips through JSON (it lives in a `JSONField`), so
    timestamps land as ISO 8601 strings. We rebuild the proper CEL types so
    `<` / `>` semantics work as users expect.
    """
    if value is None:
        return None
    ct = cel.celtypes
    # Strip generic suffix: `list<string>` -> `list`. We only do best-effort
    # type coercion; CEL itself enforces the operators.
    base = type_name.split("<", 1)[0].strip()
    if base == "timestamp":
        if isinstance(value, ct.TimestampType):
            return value
        return ct.TimestampType(value)
    if base == "duration":
        if isinstance(value, ct.DurationType):
            return value
        return ct.DurationType(value)
    if base == "int":
        return ct.IntType(value)
    if base == "uint":
        return ct.UintType(value)
    if base in ("double", "float"):
        return ct.DoubleType(value)
    if base == "bool":
        if not isinstance(value, (bool, ct.BoolType)):
            raise CaveatUnsupportedError("A bool caveat parameter requires a boolean value")
        return ct.BoolType(value)
    if base == "string":
        return ct.StringType(value)
    if base == "bytes":
        return ct.BytesType(value)
    if base in {"map", "list"}:
        from celpy.adapter import json_to_cel

        return json_to_cel(value)
    # Unknown / unsupported (e.g. ipaddress) — let CEL surface its own error
    # if used. Returning the raw value is the safest fallback.
    return value


def evaluate(
    caveat: Caveat,
    static_context: dict[str, Any] | None,
    dynamic_context: dict[str, Any] | None,
) -> tuple[bool | None, tuple[str, ...]]:
    """Evaluate a caveat against the union of static + dynamic context.

    Returns:
        `(True, ())`   — caveat satisfied.
        `(False, ())`  — caveat denies.
        `(None, missing)` — required params missing in both contexts; tuple
        of names is sorted (deterministic).

    `static_context` (write-time) takes precedence over `dynamic_context`
    (request-time) when a key is present in both, as in SpiceDB.
    """
    static = static_context or {}
    dynamic = dynamic_context or {}

    declared = {p.name: p.type for p in caveat.params}

    missing: list[str] = []
    for name in declared:
        if (static[name] if name in static else dynamic.get(name)) is None:
            missing.append(name)

    # The evaluator binds absent declared names as unknowns. CEL decides which
    # ones still matter after boolean short-circuiting.
    cel = _load_celpy()
    activation: dict[str, Any] = {}
    for name, type_name in declared.items():
        if name in missing:
            continue
        # Stored policy wins when both supply.
        raw = static[name] if name in static else dynamic[name]
        failure: str | None = None
        try:
            activation[name] = _coerce_param(raw, type_name, cel)
        except CaveatUnsupportedError:
            failure = f"Caveat {caveat.name!r} requires a boolean value for parameter {name!r}"
        except Exception:
            # Broad on purpose: the value is the caller's or the stored row's,
            # and whatever converting it raises is this one error, raised below
            # outside the handler so that the value is not chained to it.
            failure = (
                f"Caveat {caveat.name!r} has an invalid value for parameter {name!r}; "
                "context value redacted"
            )
        if failure is not None:
            raise CaveatUnsupportedError(failure)

    program = compile_caveat(caveat)
    evaluation_failed = False
    result: Any = None
    try:
        from ._caveat_partial import evaluate_partial

        result, required = evaluate_partial(program, activation, frozenset(missing))
        if required:
            return None, required
    except cel.CELEvalError:
        evaluation_failed = True
    if evaluation_failed:
        raise CaveatUnsupportedError(
            f"Caveat {caveat.name!r} failed to evaluate with parameters "
            f"{', '.join(sorted(activation))}; context values redacted"
        )

    if not isinstance(result, (bool, cel.celtypes.BoolType)):
        raise CaveatUnsupportedError(f"Caveat {caveat.name!r} must evaluate to a boolean")
    return bool(result), ()


def reset_cache() -> None:
    """Test ergonomics: drop the compile cache."""
    with _compile_lock:
        _compile_cache.clear()


__all__ = ["compile_caveat", "evaluate", "reset_cache"]
