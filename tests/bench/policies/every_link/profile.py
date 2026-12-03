"""Synthetic universal-link read; select with REBAC_BENCH_POLICY=every_link.

The first record type carries 80% of evidence and has a two-hop recursive
parent. A quarter of results have no evidence; others have multiple links.
The existing benchmark cast supplies role holders, members and outsiders.
Compare today, reach, even and even-reach; the runner reports preparation
and data separately. This fixture is not an export of a consumer policy.
"""

from __future__ import annotations

from typing import Any

ROWS = {
    "sample.User": 1,
    "sample.Group": 0.2,
    "sample.Result": 6,
    "sample.Evidence": 24,
    **{f"sample.Record{i}": 12 if i == 0 else 1 for i in range(15)},
}
MAIN_TYPES = ("sample/result", *(f"sample/record_{i}" for i in range(15)))
UNCOMMITTED_GRANT = ("sample/result", "viewer")


def _record(index: int) -> Any:
    def value(bench: Any, g: str) -> str:
        chosen = (
            f"({g} % 100 < 80)" if index == 0 else f"({g} % 100 >= 80 AND {g} % 14 = {index - 1})"
        )
        key = bench.mix(g, index + 1, bench.rows[f"sample.Record{index}"])
        return f"CASE WHEN {chosen} THEN {key} END"

    return value


FOREIGN_KEYS = {
    ("sample.Evidence", "result"): lambda bench, g: bench.mix(
        g, 3, max(1, bench.rows["sample.Result"] * 3 // 4)
    ),
    **{("sample.Evidence", f"record_{i}"): _record(i) for i in range(15)},
}


def page(bench: Any, actor: Any) -> Any:
    return list(
        bench.models["sample.Result"]
        .objects.with_actor(actor)
        .order_by("pk")
        .values_list("pk", flat=True)[:25]
    )


def broad(bench: Any, actor: Any) -> Any:
    return list(
        bench.models["sample.Result"]
        .objects.with_actor(actor)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def count(bench: Any, actor: Any) -> Any:
    return bench.models["sample.Result"].objects.with_actor(actor).count()


def granting(bench: Any, actor: Any) -> Any:
    from rebac import permission_expression

    model = bench.models["sample.Result"]
    return list(
        model._base_manager.filter(permission_expression(model, "granting", actor=actor))
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def bounded(bench: Any, actor: Any) -> Any:
    from rebac.backends import backend

    return sorted(
        backend().held(
            subject=actor,
            action="read",
            resource_type="sample/result",
            ids=bench.sample("sample.Result", 100),
        )
    )


def embedded_twice(bench: Any, actor: Any) -> Any:
    from django.db.models import Exists, OuterRef

    model = bench.models["sample.Result"]
    scoped = model.objects.with_actor(actor).scoped()
    return list(
        model._base_manager.filter(pk__in=scoped.values("pk"))
        .filter(Exists(scoped.filter(pk=OuterRef("pk"))))
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def point(bench: Any, actor: Any, *, held: bool) -> Any:
    """First and repeated complete results; missing held/denied fixtures are explicit."""
    from dataclasses import asdict

    from rebac import ObjectRef, PermissionDepthExceeded
    from rebac.backends import backend

    pk = (
        bench.readable("sample.Result", actor) if held else bench.unreadable("sample.Result", actor)
    )
    if pk is None:
        return {"held" if held else "denied": "unavailable"}
    decisions = []
    for _ in range(2):
        try:
            decisions.append(
                asdict(
                    backend().check_access(
                        subject=actor, action="read", resource=ObjectRef("sample/result", str(pk))
                    )
                )
            )
        except PermissionDepthExceeded as error:
            decisions.append({"error": type(error).__name__, "message": str(error)})
    return {"held" if held else "denied": decisions}


SCENARIOS = {
    "every_link": page,
    "broad": broad,
    "count": count,
    "granting": granting,
    "bounded": bounded,
    "embedded_twice": embedded_twice,
    "point_held": lambda bench, actor: point(bench, actor, held=True),
    "point_denied": lambda bench, actor: point(bench, actor, held=False),
}
