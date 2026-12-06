"""Bounded input tables built from Django constant SELECTs."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from django.db import models
from django.db.models.query import ValuesIterable
from django.db.models.sql import Query
from django.db.models.sql.datastructures import BaseTable
from django_cte import CTE


def constant_rows(
    model: type[models.Model],
    rows: Iterable[Mapping[str, str | int]],
    *,
    using: str,
    name: str,
) -> tuple[CTE, models.QuerySet[Any]]:
    """Return a nonempty input CTE and its plain, typed projection.

    Query(None) is Django's table-free SELECT, also used for candidate field
    values. One scalar probe over this table compiles once per batch instead
    of rebuilding the same registry lookup for every input identity.
    """
    inputs = []
    fields: tuple[str, ...] = ()
    for values in rows:
        fields = tuple(values)
        query = Query(None)
        query.default_cols = False
        for field, value in values.items():
            query.add_annotation(models.Value(value), field)
        query.selected = {field: field for field in fields}
        row: models.QuerySet[Any] = models.QuerySet(model=model, query=query, using=using)
        row._iterable_class = ValuesIterable
        inputs.append(row)
    if not inputs:
        raise ValueError("A constant input table needs at least one row")
    table = CTE(inputs[0].union(*inputs[1:], all=True), name=name)
    outer = Query(model)
    outer.join(BaseTable(table.name, None))
    outer.default_cols = False
    for field in fields:
        outer.add_annotation(getattr(table.col, field), field)
    return table, models.QuerySet(model=model, query=outer, using=using)
