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

import base64
import hashlib
import importlib.util
import math
import re
import sys
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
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
_environment_lock = Lock()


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


def _environment() -> Any:
    """cel-python's constructor must not set process-wide application policy."""
    with _environment_lock:
        recursion_limit = sys.getrecursionlimit()
        try:
            return _load_celpy().Environment()
        finally:
            sys.setrecursionlimit(recursion_limit)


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
        env = _environment()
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


def _json_value(value: Any, cel: Any) -> Any:
    """CEL's dynamic values have the protobuf Struct / JSON numeric type."""
    ct = cel.celtypes
    if value is None:
        return None
    if isinstance(value, bool):
        return ct.BoolType(value)
    if isinstance(value, (int, float)):
        return ct.DoubleType(value)
    if isinstance(value, str):
        return ct.StringType(value)
    if isinstance(value, list):
        return ct.ListType([_json_value(item, cel) for item in value])
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return ct.MapType(
            {ct.StringType(key): _json_value(item, cel) for key, item in value.items()}
        )
    raise ValueError("Expected a JSON value")


_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:[.,]([0-9]+))?(?:Z|[+-][0-9]{2}:(?P<zone_minute>[0-9]{2}))\Z"
)
_DURATION_PART = r"([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(ns|us|µs|μs|ms|s|m|h)"
_DURATION = re.compile(rf"[+-]?(?:{_DURATION_PART})+\Z")
_NANOSECONDS = {
    "ns": 1,
    "us": 1000,
    "µs": 1000,
    "μs": 1000,
    "ms": 1_000_000,
    "s": 1_000_000_000,
    "m": 60_000_000_000,
    "h": 3_600_000_000_000,
}


def _coerce_param(value: Any, type_name: str, cel: Any) -> Any:
    """SpiceDB's typed JSON inputs, including recursive generic conversion.

    Constructors implement CEL casts, which are wider than caveat parameter
    conversion (for example, string(1) is legal but a string parameter cannot
    receive 1). Validate the JSON shape before calling those constructors.
    """
    ct = cel.celtypes
    base, _, generic = type_name.strip().partition("<")
    base = base.strip()
    if base == "any":
        return _json_value(value, cel)
    if base in {"list", "map"}:
        if not generic.endswith(">"):
            raise ValueError("A collection needs an element type")
        element = generic[:-1].strip()
        if base == "list" and isinstance(value, list):
            return ct.ListType([_coerce_param(item, element, cel) for item in value])
        if base == "map" and isinstance(value, dict) and all(isinstance(k, str) for k in value):
            return ct.MapType(
                {ct.StringType(k): _coerce_param(v, element, cel) for k, v in value.items()}
            )
        raise ValueError("Incorrect collection type")
    if base == "bool" and isinstance(value, bool):
        return ct.BoolType(value)
    if base == "string" and isinstance(value, str):
        return ct.StringType(value)
    if base in {"int", "uint", "double"}:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError("Expected a number or numeric string")
        if isinstance(value, str):
            if not _NUMBER.fullmatch(value):
                raise ValueError("Expected a decimal numeric string")
            number = Decimal(value)
        else:
            # Numeric JSON arrives at SpiceDB through protobuf Struct as float64.
            number = Decimal.from_float(float(value))
        if not number.is_finite():
            raise ValueError("Expected a finite number")
        if base == "double":
            converted = float(number)
            if not math.isfinite(converted):
                raise ValueError("Expected a finite double")
            return ct.DoubleType(converted)
        if number != number.to_integral_value() or not (
            (0 if base == "uint" else -(2**63)) <= number <= 2**63 - 1
        ):
            raise ValueError("Expected an integer within the supported range")
        return (ct.IntType if base == "int" else ct.UintType)(int(number))
    if base == "bytes" and isinstance(value, str):
        # Go's StdEncoding accepts CR/LF, but not arbitrary whitespace or
        # unpadded input. validate=True rejects Python's otherwise ignored junk.
        return ct.BytesType(
            base64.b64decode(value.replace("\r", "").replace("\n", ""), validate=True)
        )
    if base == "timestamp":
        # Go accepts a zone minute of 60, but not Python's larger normalized values.
        match = _TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
        if (
            match is None
            or any(c != "0" for c in (match[1] or "")[6:])
            or int(match["zone_minute"] or "0") > 60
        ):
            raise ValueError("Expected an RFC 3339 timestamp at microsecond precision")
        return ct.TimestampType(datetime.fromisoformat(value.replace(",", ".")))
    if base == "duration":
        if not isinstance(value, str) or (
            value not in {"0", "+0", "-0"} and not _DURATION.fullmatch(value)
        ):
            raise ValueError("Expected a duration string")
        nanos = sum(
            (int(Decimal(n) * _NANOSECONDS[unit]) for n, unit in re.findall(_DURATION_PART, value)),
            0,
        ) * (-1 if value.startswith("-") else 1)
        if not -(2**63) <= nanos < 2**63 or nanos % 1000:
            raise ValueError("Expected a duration in range at microsecond precision")
        return ct.DurationType(timedelta(microseconds=nanos // 1000))
    raise ValueError("Unsupported parameter type or incorrect JSON type")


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
