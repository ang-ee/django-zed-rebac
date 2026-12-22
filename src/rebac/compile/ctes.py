"""Collect frozen permission id sets at an explicitly owned SELECT boundary.

Only our query factories install the compiler wrapper. Kept statements embed
SQL and parameters, never query graphs. django-cte renders the WITH prefix;
its local recursive helpers are not candidates for collection.
"""

from __future__ import annotations

import pickle
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from itertools import accumulate, chain
from typing import Any, NamedTuple, cast

from django.apps import apps
from django.core.exceptions import EmptyResultSet
from django.db import connections, models
from django.db.models import QuerySet
from django.db.models.expressions import Col, ExpressionList
from django.db.models.fields.json import HasKeyLookup, KeyTransform
from django.db.models.functions.text import ConcatPair
from django.db.models.lookups import Exact, In, Lookup
from django.db.models.sql.compiler import (
    SQLCompiler,
    SQLDeleteCompiler,
    SQLInsertCompiler,
    SQLUpdateCompiler,
)
from django.db.models.sql.constants import LOUTER
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django_cte import CTE, with_cte

# All django-cte private integration lives in this module. See the named
# adapter debt and its pinned compatibility tests in ARCHITECTURE.md.
from django_cte.jitmixin import JITMixin, jit_mixin, jit_mixin_type
from django_cte.join import QJoin
from django_cte.meta import CTEColumn, CTEColumnRef
from django_cte.query import CTECompiler, _ignore_with_col_aliases

from .. import clock as application_clock
from ..codec import _Conversion
from ..errors import SchemaError

type SQL = tuple[str, tuple[Any, ...]]

# These recursive walks stop at a UNION fixed point or their own depth column.
# MySQL's default 1,000 iterations must not impose an additional semantic bound.
_RECURSION_HINT = "/*+ SET_VAR(cte_max_recursion_depth = 4294967295) */"


def _recursion_hint(sql: str) -> str:
    # Frozen fragments can carry the same hint more than once. Keep one at
    # the first SELECT of the assembled statement, without changing its body
    # or parameters. MySQL accepts SET_VAR in nested SELECTs too.
    sql = sql.replace(f" {_RECURSION_HINT}", "")
    return re.sub(r"\bSELECT\b", f"SELECT {_RECURSION_HINT}", sql, count=1)


class Marker:
    __slots__ = ("label",)

    def __init__(self, label: str) -> None:
        self.label = label

    def __repr__(self) -> str:
        return f"<{self.label}>"


@dataclass(frozen=True, slots=True)
class ActorNative:
    """Placeholder for the actor's id as a value of ``field``."""

    field: models.Field[Any, Any]


def _encode(value: Any) -> bytes:
    buffer = BytesIO()
    encoder = pickle.Pickler(buffer, protocol=5)
    # Equality must not depend on Python object sharing.
    encoder.fast = True
    encoder.dump(value)
    return buffer.getvalue()


def _parameter(value: Any) -> Any:
    if isinstance(value, Marker):
        return type(value), value.label
    if isinstance(value, ActorNative):
        # The registered field identifies the conversion. Its creation default
        # (possibly a lambda) and validators do not participate in SQL binding.
        return type(value), value.field.model._meta.label_lower, value.field.name
    if isinstance(value, Mapping):
        pairs = [(_parameter(key), _parameter(item)) for key, item in value.items()]
        return type(value), tuple(sorted(pairs, key=lambda pair: _encode(pair[0])))
    if isinstance(value, (list, tuple)):
        return type(value), tuple(map(_parameter, value))
    if isinstance(value, (set, frozenset)):
        return type(value), tuple(sorted(_encode(_parameter(v)) for v in value))
    if isinstance(value, (memoryview, bytearray)):
        return bytes(value)
    return value


def signature(sql: str, params: tuple[Any, ...]) -> bytes:
    """Full template digest; names use a short prefix, checked on collection."""
    return sha256(_encode((sql, _parameter(params)))).digest()


def id_sql(query: Query, using: str) -> SQL:
    # Freeze the same compact aliases Django assigns when embedding a query.
    # A fresh outer query makes the names independent of the eventual scope.
    # Resolution clones the Query, UNION branches and nested expression queries;
    # django-cte also clones its helper queries. Django's Query.clone() copies
    # the table_map dict but shares its lists: alias relabeling updates those
    # lists on the caller too. This is not a deep copy of the query graph.
    query = query.resolve_expression(Query(None))
    # Match django-cte's column naming for UNION bodies, on our own clone.
    _ignore_with_col_aliases(query)
    sql, params = query.get_compiler(using=using).as_sql()
    return sql, tuple(params)


def id_name(key: bytes) -> str:
    return "rebac_ids_" + key.hex()[:16]


def table_names() -> set[str]:
    return {model._meta.db_table for model in apps.get_models(include_auto_created=True)}


def safe_name(name: str, tables: set[str]) -> str:
    while name in tables:
        name = "_" + name
    if len(name) > 63:
        raise SchemaError("Cannot allocate a REBAC CTE name within the identifier limit")
    return name


@dataclass(frozen=True, slots=True)
class Definition:
    name: str
    sql: str
    params: tuple[Any, ...]
    template: bytes
    materialized: bool | None = None
    independent: bool = False


class _CompiledQuery(Query):
    """A frozen Django-produced fragment, consumed through public with_cte."""

    def __init__(self, result: SQL) -> None:
        super().__init__(None)
        self.result = result

    def get_compiler(
        self, using: Any = None, connection: Any = None, elide_empty: bool = True
    ) -> Any:
        return _CompiledCompiler(self, connection, using)


class _CompiledCompiler(SQLCompiler):
    def as_sql(self, *args: Any, **kwargs: Any) -> SQL:
        return cast(_CompiledQuery, self.query).result


def assemble(
    body: SQL,
    definitions: tuple[Definition, ...],
    connection: Any,
    explain: Any = None,
    *,
    second: bool = False,
) -> SQL:
    """Reuse django-cte's assembled text; bind fresh parameters in the order of the text.

    ``second`` marks another binding of id sets that the statement around it
    already names (``embedded``).
    """
    if not body[0]:
        return body
    if definitions and (texts := _placement(body, definitions, connection, second)):
        body, definitions = _in_place(body, definitions, texts)
    if not definitions and not explain:
        if _RECURSION_HINT in body[0]:
            return _recursion_hint(body[0]), body[1]
        return body
    sql = _assembled_sql(
        connection.alias,
        connection.vendor,
        body[0],
        tuple((item.name, item.sql, item.materialized) for item in definitions),
        _encode(explain) if explain else None,
    )
    if _RECURSION_HINT in sql:
        sql = _recursion_hint(sql)
    return sql, (*chain.from_iterable(item.params for item in definitions), *body[1])


# ---------- Id sets and fences in place, where SQLite counts CTE copies ----------

# SQLite 3.54 copies a CTE at every FROM item that names it, and refuses the
# statement ("VIEWs and/or subqueries nested too deep") when the cursors it has
# allocated reach SQLITE_LIMIT_EXPR_DEPTH as it resolves a CTE's name. A
# statement that names no CTE is not held to that count.
_SQLITE_COUNTS_CTE_COPIES = (3, 54)
# From this many cursors a statement's id sets are written in place. SQLite's
# limit is 1000 on a standard build. The count is taken from the text and is
# SQLite's own for text the library writes; the margin is for the few cursors
# a text does not show (the tables behind a view). A connection that lowers
# the limit is not followed: compiling a statement opens none.
_CURSOR_BUDGET = 900
# Past either of these a statement stays as it is written, for SQLite to
# refuse. Every copy of a set repeats its cursors and its text, so a policy
# whose paths multiply unfolds without bound: SQLite takes seconds and half a
# gigabyte to prepare 12,000 cursors written in place. The widest statement of
# the policy benchmark has 3,800 and is 0.5 MB long.
_CURSOR_CEILING = 8_000
_IN_PLACE_SIZE = 2_000_000
_FROM_ITEM = re.compile(r"\b(?:FROM|JOIN)\b")
# One text of a statement: an id set or fence's quoted name (None for an application
# CTE and for the body), its SQL and how many values it binds.
type _Text = tuple[str | None, str, int]
# A text cut at a reference it makes: the text before it with the positions of
# its values, then what opens the set referred to, that set and what closes it.
type _Piece = tuple[str, tuple[int, ...], tuple[str, int, str] | None]


def counts_cte_copies(connection: Any) -> bool:
    """Whether expanding CTE references can hit a vendor's implementation limit."""
    if connection.vendor == "mysql":
        return True
    # Asked of SQLite alone: its version is the linked library's, read without a connection.
    return connection.vendor == "sqlite" and bool(
        connection.get_database_version() >= _SQLITE_COUNTS_CTE_COPIES
    )


def _texts(
    body: SQL,
    definitions: tuple[Definition, ...],
    quote: Callable[[str], str],
    keep: frozenset[str] = frozenset(),
) -> tuple[_Text, ...]:
    return (
        *(
            (None if item.name in keep else quote(item.name), item.sql, len(item.params))
            for item in definitions
        ),
        (None, body[0], len(body[1])),
    )


def _placement(
    body: SQL,
    definitions: tuple[Definition, ...],
    connection: Any,
    second: bool = False,
) -> tuple[_Text, ...] | None:
    """One vendor decision for assembly and measurement. Unnamed inputs stay in place."""
    quote = connection.ops.quote_name
    budget = None
    if connection.vendor == "postgresql":
        keep = _single_use(body, definitions, quote)
        if keep is None:
            return None
    elif counts_cte_copies(connection):
        # A second binding must not shadow names used by the outer statement.
        budget = 0 if second else _CURSOR_BUDGET
        keep = frozenset(item.name for item in definitions if not item.template)
    else:
        return None
    texts = _texts(body, definitions, quote, keep)
    unfolded = _unfolded(texts)
    if unfolded is None:
        return None
    if budget is not None and (
        not budget <= unfolded.cursors <= _CURSOR_CEILING or unfolded.length > _IN_PLACE_SIZE
    ):
        return None
    return texts


def _in_place(
    body: SQL,
    definitions: tuple[Definition, ...],
    texts: tuple[_Text, ...],
) -> tuple[SQL, tuple[Definition, ...]]:
    """Bind once per occurrence, retaining the unnamed definitions in order."""
    pool = (*chain.from_iterable(item.params for item in definitions), *body[1])
    *applications, (sql, order) = _placed(texts)
    kept = tuple(
        replace(item, sql=placed_sql, params=tuple(pool[position] for position in placed_order))
        for item, (placed_sql, placed_order) in zip(
            (item for index, item in enumerate(definitions) if texts[index][0] is None),
            applications,
            strict=True,
        )
    )
    # A pending observation can name a set just written in place. Give its
    # fragment the identical placement, without caching measurement text or
    # changing the statement. Application CTEs can carry scopes too.
    from ..evaluator import _counting

    if (counts := _counting()) and counts._pending:
        for index, (fragment, key) in enumerate(counts._pending):
            if fragment in body[0] or any(
                fragment in item.sql for item in definitions if not item.template
            ):
                placed, _ = _placed.__wrapped__((*texts[:-1], (None, fragment, 0)))[-1]
                counts._pending[index] = placed, key
    return (sql, tuple(pool[position] for position in order)), kept


def _references(texts: tuple[_Text, ...]) -> tuple[re.Pattern[str], dict[str, int]]:
    """Match placeholders and references to id sets or fences in ``texts``.

    Groups: the FROM or JOIN keyword, the name and the alias of a reference;
    or the name alone and the dot that makes it a column's qualifier (also
    after a FROM that is an operator's, as in IS DISTINCT FROM).
    """
    sets = {name: index for index, (name, _sql, _count) in enumerate(texts) if name}
    names = "|".join(map(re.escape, sets))
    return (
        re.compile(
            rf'%%|%s|\b(FROM|JOIN)\s+({names})(?!\.)(?:\s+(?:AS\s+)?("[^"]*"|`[^`]*`))?|({names})(\.)?'
        ),
        sets,
    )


@lru_cache(maxsize=512)
def _reference_counts(texts: tuple[_Text, ...]) -> tuple[int, ...] | None:
    token, sets = _references(texts)
    counts = [0] * len(texts)
    for _name, sql, _count in texts:
        for match in token.finditer(sql):
            if match[2]:
                counts[sets[match[2]]] += 1
            elif match[4] and not match[5]:
                # A nested WITH owns another binding of this name.
                return None
    return tuple(counts)


def _single_use(
    body: SQL, definitions: tuple[Definition, ...], quote: Callable[[str], str]
) -> frozenset[str] | None:
    """Identify which names survive placement of PostgreSQL's single-use id sets before planning expands their chains.

    Only model-candidate conversions and a compiled read's uncorrelated scope set
    request MATERIALIZED during compilation; multiply referenced sets retain the
    planner's default. Application CTEs,
    policy fences and explicit materialization choices keep their names.
    A nested binding that shadows a name keeps its existing placement.
    """
    counts = _reference_counts(_texts(body, definitions, quote))
    if counts is None:
        return None
    return frozenset(
        item.name
        for item, count in zip(definitions, counts[:-1], strict=True)
        if not _place_once(item, count)
    )


def _place_once(item: Definition, count: int) -> bool:
    return bool(item.template and not item.independent and item.materialized is None and count == 1)


# An expression's parsed height, the deepest resolution below it and the
# widest single compound. A SELECT supplies its complete resolution cost
# in the second slot, ready for the IN or EXISTS containing it.
type _Height = tuple[int, int, int]


class _Expansion(NamedTuple):
    cursors: int
    length: int
    binds: int
    nesting: int
    named: int
    selects: int = 0

    @staticmethod
    def expression_height(
        node: Any, connection: Any, definitions: Mapping[str, _Height]
    ) -> _Height:
        """SQLite exprSetHeight and sqlite3ResolveExprNames on Django's tree.

        The parser includes a SELECT's tallest expression in its parent.
        The resolver then *adds* the enclosing expression's entire height
        while visiting that SELECT. A FROM item, named or written in place,
        is resolved before the local WHERE, at the incoming height.
        """

        def height(expr: Any) -> _Height:
            if isinstance(expr, tuple):
                # A child already measured by the keys description.
                return cast(_Height, expr)
            if isinstance(expr, QuerySet):
                expr = expr.query
            if isinstance(expr, Query):
                width = len(expr.combined_queries)
                peak = 0
                for cte in getattr(expr, "_with_ctes", ()):
                    # Local recursive helpers keep their own binding. The
                    # recursive reference is a table, not another expansion.
                    _, below, terms = height(cte.query)
                    peak, width = max(peak, below), max(width, terms)
                if expr.combined_queries:
                    tallest = 0
                    for branch in expr.combined_queries:
                        h, below, terms = height(branch)
                        tallest, peak, width = max(tallest, h), max(peak, below), max(width, terms)
                    return tallest, peak, width
                parsed, nested, terms = height(expr.where)
                width = max(width, terms)
                resolved = parsed
                for alias, table in expr.alias_map.items():
                    if not expr.alias_refcount[alias]:
                        continue
                    if table.table_name in definitions:
                        _, below, terms = definitions[table.table_name]
                        peak, width = max(peak, below), max(width, terms)
                    if table.join_type:
                        # SQLite moves each ON to the end of WHERE before
                        # name resolution, after parsing the enclosing IN.
                        on, below, terms = height(getattr(table, "on_clause", (3, 0, 0)))
                        resolved = max(resolved, on) + bool(resolved)
                        nested, width = max(nested, below), max(width, terms)
                peak = max(peak, resolved + nested)
                # A qualified column and LIMIT with a literal both have
                # height two. Each projection resolves independently.
                tallest = max(2, parsed)
                for field in (*expr.select, *expr.annotation_select.values()):
                    h, below, terms = height(field)
                    tallest, peak, width = max(tallest, h), max(peak, h + below), max(width, terms)
                return tallest, max(tallest, peak), width
            if isinstance(expr, (WhereNode, models.Q)):
                # WhereNode joins children in order. Both connectors parse
                # left-associatively, even with no inner parentheses.
                h = nested = width = 0
                for child in expr.children:
                    operand, below, terms = height(child)
                    h = max(h, operand) + bool(h)
                    nested, width = max(nested, below), max(width, terms)
                return h + expr.negated, nested, width
            if isinstance(expr, _Conversion):
                return height(expr._expression(expr.get_source_expressions()[0], connection))
            if isinstance(expr, (Col, models.F, CTEColumn, CTEColumnRef)):
                return 2, 0, 0  # table.column is a DOT over two leaves.
            if not hasattr(expr, "get_source_expressions"):
                return 1, 0, 0
            h = nested = width = 0
            for part in expr.get_source_expressions():
                operand, below, terms = height(part)
                if (
                    isinstance(part, Query)
                    and isinstance(expr, Lookup)
                    and not isinstance(expr, In)
                ):
                    operand += 1  # Scalar subquery in a comparison.
                h, nested, width = max(h, operand), max(nested, below), max(width, terms)
            # WHEN and expression lists contribute operands, not operators.
            extra = int(
                not isinstance(expr, (models.When, models.ExpressionWrapper, ExpressionList))
            )
            if (
                isinstance(expr, Exact)
                and expr.rhs is True
                and isinstance(expr.lhs, (models.Exists, Lookup, WhereNode))
            ):
                extra = 0
            elif isinstance(expr, KeyTransform):
                # CASE over JSON_TYPE ... IN, JSON_TYPE and JSON_EXTRACT.
                extra = 3
            elif isinstance(expr, ConcatPair):
                # Django coalesces both operands of SQLite concatenation.
                extra = 2
            elif (
                isinstance(expr, In)
                and isinstance(expr.lhs, Col)
                and isinstance(expr.lhs.output_field, models.JSONField)
            ):
                extra = 4
            elif isinstance(expr, HasKeyLookup):
                extra = 2 + (len(expr.rhs) - 1 if isinstance(expr.rhs, (list, tuple)) else 0)
            return h + extra, nested, width

        return height(node)


def _frame(match: re.Match[str]) -> tuple[str, str]:
    # An unaliased set keeps its name, which its columns are qualified by.
    return f"{match[1]} (", f") {match[3] or match[2]}"


_SELECT = re.compile(r"\bSELECT\b|[()]")


def _levels(sql: str, positions: list[int]) -> tuple[int, list[int]]:
    """SELECT nesting at each reference and the deepest SELECT in this text.

    Parentheses around expressions don't count. UNION siblings share a
    level. This measures query nesting, not a backend's expression depth.
    """
    depth = deepest = 0
    selects: list[int] = []
    levels: list[int] = []
    for token in _SELECT.finditer(sql):
        while len(levels) < len(positions) and positions[len(levels)] < token.start():
            levels.append(len(selects))
        if token[0] == "(":
            depth += 1
        elif token[0] == ")":
            if selects and selects[-1] == depth:
                selects.pop()
            depth -= 1
        elif not selects or selects[-1] != depth:
            selects.append(depth)
            deepest = max(deepest, len(selects))
    levels.extend([len(selects)] * (len(positions) - len(levels)))
    return deepest, levels


def measure(
    definitions: Sequence[Definition], references: Sequence[tuple[str, int, int]], connection: Any
) -> _Expansion | None:
    """Place the surviving projections, without producing expanded SQL.

    A second binding can require every definition in place. Count that
    worst case on vendors that copy, even below the usual cursor budget.
    """
    quote = connection.ops.quote_name
    texts: tuple[_Text, ...] = (
        *((quote(d.name), d.sql, len(d.params)) for d in definitions),
        *((None, sql, binds) for sql, binds, _ in references),
    )
    once = (
        tuple(_place_once(d, 1) for d in definitions) if connection.vendor == "postgresql" else ()
    )
    return _unfolded(
        texts, tuple(level for _, _, level in references), counts_cte_copies(connection), once
    )


@lru_cache(maxsize=512)
def _unfolded(
    texts: tuple[_Text, ...],
    levels: tuple[int, ...] = (),
    copies: bool = True,
    once: tuple[bool, ...] = (),
    *,
    details: bool = False,
) -> _Expansion | None:
    """Sum a definition graph in order. No text is copied and no value is kept.

    Assembly supplies a body and possibly application CTEs (unnamed here).
    Preflight supplies one root per surviving reference with its enclosing
    depth. Discard definitions belonging only to discarded arms.
    """
    token, sets = _references(texts)
    if not sets and not levels and not details:
        return None
    edges: list[list[tuple[int, int]]] = []
    heights: list[int] = []
    framing: dict[int, int] = {}
    for index, (_name, sql, count) in enumerate(texts):
        referred: list[int] = []
        positions: list[int] = []
        bound = 0
        if sets:
            for match in token.finditer(sql):
                if match[0] == "%s":
                    bound += 1
                elif match[2]:
                    referred.append(sets[match[2]])
                    positions.append(match.start())
                    if details:
                        opening, closing = _frame(match)
                        framing[index] = (
                            framing.get(index, 0)
                            + len((opening + closing).encode())
                            - len(match[0].encode())
                        )
                elif match[4] and not match[5]:
                    # A nested WITH shadows a name.
                    return None
            if bound != count or any(other >= index for other in referred):
                return None
        height, offsets = _levels(sql, positions)
        heights.append(height)
        edges.append(list(zip(referred, offsets, strict=True)))

    uses = [int(name is None) for name, _, _ in texts]
    for index in reversed(range(len(texts))):
        if uses[index]:
            for other, _ in edges[index]:
                uses[other] += 1

    cursors = length = binds = nesting = named = selects = 0
    placed: dict[int, _Expansion] = {}
    for index, (name, sql, count) in enumerate(texts):
        if not uses[index]:
            continue
        named += count
        items = len(_FROM_ITEM.findall(sql))
        # Ordinary placement uses its existing character budget. The
        # observer counts UTF-8 bytes including the actual replacement frame.
        size = len(sql.encode()) + framing.get(index, 0) if details else len(sql)
        queries = sql.count("SELECT ") if details else 0
        height = heights[index]
        for other, offset in edges[index]:
            if other in placed:
                child = placed[other]
                items += child.cursors
                size += child.length
                queries += child.selects
                count += child.binds
                height = max(height, offset + child.nesting)
        if name and (copies or (once and once[index] and uses[index] == 1)):
            placed[index] = _Expansion(items, size, count, height, 0, queries)
        else:
            cursors += items
            length += size
            selects += queries
            binds += count
            level = levels[index - len(sets)] if levels and name is None else 0
            nesting = max(nesting, level + height)
    return _Expansion(cursors, length, binds, nesting, named, selects)


def figures(body: SQL, definitions: tuple[Definition, ...], connection: Any) -> dict[str, Any]:
    """Count the template in each placement. Never write out a copy of a referenced set."""

    def cost(texts: tuple[_Text, ...]) -> dict[str, int] | None:
        expanded = _unfolded.__wrapped__(texts, details=True)
        if expanded is None:
            return None  # A nested WITH shadows a name.
        # Only the frame belongs to django-cte. Ask it for that overhead
        # with the original definitions, before inserting any copies.
        kept = tuple(
            (item.name, item.sql, item.materialized)
            for index, item in enumerate(definitions)
            if texts[index][0] is None
        )
        length = expanded.length
        if kept:
            sql = _assembled_sql(connection.alias, connection.vendor, body[0], kept, None)
            length += (
                len(sql.encode())
                - len(body[0].encode())
                - sum(len(text.encode()) for _, text, _ in kept)
            )
        return dict(
            bytes=length,
            binds=expanded.binds,
            cursors=expanded.cursors,
            nesting=expanded.nesting,
            selects=expanded.selects,
        )

    quote = connection.ops.quote_name
    named = cost(_texts(body, definitions, quote, frozenset(item.name for item in definitions)))
    inline = placed = named
    if definitions:
        copies = _texts(body, definitions, quote)
        inline = cost(copies)
        placement = _placement(body, definitions, connection)
        if placement:
            placed = inline if placement == copies else cost(placement)
    return dict(definitions=len(definitions), named=named, in_place=inline, placed=placed)


@lru_cache(maxsize=64)
def _placed(texts: tuple[_Text, ...]) -> tuple[tuple[str, tuple[int, ...]], ...]:
    """The texts that keep their place (application CTEs, then the body), id sets written in.

    Each is paired with the positions of the values it binds, in text order,
    among the values of ``texts`` taken in their order. Text alone is kept
    here, never a bound value. ``_unfolded`` has accepted ``texts``.
    """
    token, sets = _references(texts)
    starts = tuple(accumulate((count for _name, _sql, count in texts), initial=0))
    cut: list[list[_Piece]] = []
    for index, (_name, sql, _count) in enumerate(texts):
        pieces: list[_Piece] = []
        positions: list[int] = []
        start = 0
        taken = starts[index]
        for match in token.finditer(sql):
            if match[0] == "%s":
                positions.append(taken)
                taken += 1
            elif match[2]:
                opening, closing = _frame(match)
                reference = (opening, sets[match[2]], closing)
                pieces.append((sql[start : match.start()], tuple(positions), reference))
                positions = []
                start = match.end()
        pieces.append((sql[start:], tuple(positions), None))
        cut.append(pieces)

    def written(index: int) -> tuple[str, tuple[int, ...]]:
        # One pass over the unfolded text, without a copy of each set on the way.
        parts: list[str] = []
        order: list[int] = []
        unfinished = [(iter(cut[index]), "")]
        while unfinished:
            rest, closing = unfinished[-1]
            for text, bound, reference in rest:
                parts.append(text)
                order += bound
                if reference is not None:
                    opening, inner, inner_closing = reference
                    parts.append(opening)
                    unfinished.append((iter(cut[inner]), inner_closing))
                    break
            else:
                parts.append(closing)
                unfinished.pop()
        return "".join(parts), tuple(order)

    return tuple(written(index) for index, (name, _sql, _count) in enumerate(texts) if name is None)


@lru_cache(maxsize=512)
def _assembled_sql(
    using: str,
    vendor: str,
    body: str,
    definitions: tuple[tuple[str, str, bool | None], ...],
    explain: bytes | None,
) -> str:
    # Only text and rendering options enter this cache, never bound values or
    # query graphs. The cache key includes the database's quoting convention.
    connection = connections[using]
    # Consumers can install a different 5.0.x patch without running our pins.
    # Sentinels verify parameter order independently of text containing nested
    # definitions with the same names. Nothing here executes these parameters.
    order = tuple(object() for _ in range(len(definitions) + 1))
    query = _CompiledQuery((body, (order[-1],)))
    query.explain_info = pickle.loads(explain) if explain else None
    rows: QuerySet[Any] = QuerySet(query=query)
    attached = [
        CTE(
            QuerySet(query=_CompiledQuery((sql, (order[index],)))),
            name=name,
            materialized=materialized,
        )
        for index, (name, sql, materialized) in enumerate(definitions)
    ]
    if not attached:
        # The frozen body's compiler doesn't render EXPLAIN itself.
        if info := query.explain_info:
            prefix = connection.ops.explain_query_prefix(info.format, **info.options)
            return f"{prefix} {body}"
        return body
    selected = with_cte(*attached, select=rows)
    sql, params = selected.query.get_compiler(connection=connection).as_sql()
    if tuple(params) != order or not sql.endswith(body):
        raise SchemaError("django-cte changed statement assembly; review the adapter")
    position = 0
    for name, _sql, _materialized in definitions:
        marker = f"{connection.ops.quote_name(name)} AS "
        found = sql.find(marker, position)
        if found < 0:
            raise SchemaError("django-cte changed definition order; review the adapter")
        position = found + len(marker)
    return cast(str, sql)


def _same_params(left: Sequence[Any], right: Sequence[Any]) -> bool:
    return len(left) == len(right) and all(
        _same_value(a, b) for a, b in zip(left, right, strict=True)
    )


def _same_value(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, (tuple, list)):
        return _same_params(left, right)
    if isinstance(left, Mapping):
        return len(left) == len(right) and all(
            key in right
            and _same_value(value, right[key])
            and any(_same_value(key, other) for other in right)
            for key, value in left.items()
        )
    if isinstance(left, (set, frozenset)):
        return len(left) == len(right) and all(
            any(_same_value(value, other) for other in right) for value in left
        )
    return bool(left == right)


@dataclass
class _Statement:
    now: datetime
    definitions: dict[str, Definition] = field(default_factory=dict)

    def add(self, definitions: tuple[Definition, ...]) -> bool:
        """Atomically accept one binding, or keep its whole nested WITH.

        A dependent set can have unchanged parameters while one of its
        dependencies has a different actor. Never register a partial binding.
        """
        compatible = True
        seen = dict(self.definitions)
        for item in definitions:
            previous = seen.get(item.name)
            if previous is not None:
                if previous.template != item.template:
                    raise SchemaError("Conflicting REBAC id-set CTE definitions")
                if not _same_params(item.params, previous.params):
                    compatible = False
            seen[item.name] = item
        if compatible:
            for item in definitions:
                self.definitions.setdefault(item.name, item)
        return compatible


_current: ContextVar[_Statement | None] = ContextVar("rebac_cte_statement", default=None)


@contextmanager
def isolated() -> Iterator[None]:
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def collecting() -> Iterator[_Statement]:
    statement = _Statement(statement_now())
    token = _current.set(statement)
    try:
        yield statement
    finally:
        _current.reset(token)


def statement_now() -> datetime:
    """One clock for all embeddings; isolated executions get a new instant."""
    statement = _current.get()
    return statement.now if statement is not None else application_clock.application_now()


def register(definitions: tuple[Definition, ...]) -> bool:
    statement = _current.get()
    return statement is not None and statement.add(definitions)


def keep_local(definitions: tuple[Definition, ...]) -> tuple[Definition, ...]:
    """Share independent fences after a whole binding was refused; keep the rest.

    Fences have no id-set dependencies, so compatible ones can still share
    while another actor's dependent id sets shadow the outer binding together.
    Without a collector every definition stays local.
    """
    return tuple(item for item in definitions if not (item.independent and register((item,))))


def embedded() -> bool:
    """Whether what compiles now is part of a statement that collects id sets."""
    return _current.get() is not None


def _compile(compiler: Any, method: Callable[[], Any], body: Callable[[], Any]) -> Any:
    query = compiler.query
    own = getattr(query, "_rebac_id_sets", ())
    for fence, key in getattr(query, "_rebac_fences", ()):
        # A kept template captures placeholders here; an ordinary predicate
        # captures live values, using the enclosing collector's clock if present.
        sql, params = id_sql(fence.query, compiler.using or compiler.connection.alias)
        own += (Definition(fence.name, sql, params, key, independent=True),)
    if _current.get() is not None:
        if not own or register(own):
            return method()
        # Another binding already owns these names. Its dependencies must
        # shadow the outer binding together, including any embedded scopes.
        return _render(compiler, body, keep_local(own))
    if compiler._rebac_cte_root or own:
        return _render(compiler, body, own)
    return method()


def _render(compiler: Any, body_method: Callable[[], Any], own: tuple[Definition, ...]) -> Any:
    query = compiler.query
    attached = getattr(query, "_with_ctes", ())
    explain = query.explain_info
    # Rendered inside a collecting statement only for a binding that statement refused.
    second = embedded()
    # Exactly the metadata bracket used by django-cte. It is restored even
    # on failure; no query graph or compiler.query substitution is involved.
    query.explain_info = None
    try:
        with collecting() as statement:
            if not statement.add(own):
                raise SchemaError("Conflicting REBAC id-set bindings at one query boundary")
            application = []
            for cte in attached:
                body = cte.query.clone()
                _ignore_with_col_aliases(body)
                alias = query.alias_map.get(cte.name)
                child = body.get_compiler(
                    connection=compiler.connection,
                    elide_empty=not isinstance(alias, QJoin) or alias.join_type != LOUTER,
                )
                try:
                    sql, params = child.as_sql()
                except EmptyResultSet:
                    # Django still needs selection metadata for an empty CTE.
                    body_method()
                    raise
                application.append(Definition(cte.name, sql, tuple(params), b"", cte.materialized))
            result = body_method()
            if not result[0]:
                return result
            if any(item.name in statement.definitions for item in application):
                raise SchemaError("An application CTE conflicts with a REBAC id-set name")
            return assemble(
                (result[0], tuple(result[1])),
                (*statement.definitions.values(), *application),
                compiler.connection,
                explain,
                second=second,
            )
    finally:
        query.explain_info = explain


class CompilerMixin(JITMixin):  # type: ignore[misc]  # django-cte is untyped
    """Package seam for compiler mixins; JIT construction stays in this adapter."""


class _RecursiveCompiler(CompilerMixin):
    _jit_mixin_prefix = "RebacRecursionHint"

    def as_sql(self, *args: Any, **kwargs: Any) -> SQL:
        sql, params = cast(Any, super()).as_sql(*args, **kwargs)
        connection = cast(Any, self).connection
        if (
            connection.vendor == "mysql"
            and not connection.mysql_is_mariadb
            and (cast(Any, self).query._rebac_force_recursion_hint or _RECURSION_HINT in sql)
        ):
            sql = _recursion_hint(sql)
        return sql, tuple(params)


class _RecursiveQuery(JITMixin):  # type: ignore[misc]  # django-cte is untyped
    _jit_mixin_prefix = "RebacRecursive"
    _rebac_force_recursion_hint = True

    def get_compiler(self, *args: Any, **kwargs: Any) -> Any:
        compiler = cast(Any, super()).get_compiler(*args, **kwargs)
        return jit_mixin(compiler, _RecursiveCompiler)


class _ContainedRecursionQuery(_RecursiveQuery):
    _jit_mixin_prefix = "RebacContainedRecursion"
    _rebac_force_recursion_hint = False


def coalesce_recursion_hints[T: QuerySet[Any]](queryset: T) -> T:
    """Keep one existing hint when an owner nests independently bound queries."""
    connection = connections[queryset.db]
    if connection.vendor == "mysql" and not getattr(connection, "mysql_is_mariadb", False):
        jit_mixin(queryset.query, _ContainedRecursionQuery)
    return queryset


def recursive(make: Callable[[CTE], QuerySet[Any]], *, name: str, using: str) -> CTE:
    """One construction owner for the library's bounded/fixed-point recursion."""
    cte = CTE.recursive(make, name=name)
    connection = connections[using]
    if connection.vendor == "mysql" and not getattr(connection, "mysql_is_mariadb", False):
        jit_mixin(cte.query, _RecursiveQuery)
    return cte


class _StatementCompiler(CompilerMixin):
    """Own the statement boundary before django-cte's prefix renderer."""

    _jit_mixin_prefix = "RebacStatement"

    def as_sql(self, *args: Any, **kwargs: Any) -> Any:
        return _compile(
            self,
            lambda: cast(Any, super(_StatementCompiler, self)).as_sql(*args, **kwargs),
            # Skip only django-cte's prefix; preserve the Django compiler's
            # query and mutation state, including MTI update keys.
            lambda: cast(Any, super(CTECompiler, cast(Any, self))).as_sql(*args, **kwargs),
        )

    def execute_sql(self, *args: Any, **kwargs: Any) -> Any:
        # An execution during compilation owns a separate statement.
        with isolated():
            return cast(Any, super()).execute_sql(*args, **kwargs)


def hook(compiler: Any, *, root: bool) -> Any:
    # Writes keep their original nested WITH on every vendor. In particular
    # MySQL doesn't support WITH ... INSERT, and MTI UPDATE must retain its
    # own related_ids between pre_sql_setup() and get_related_updates().
    if isinstance(compiler, (SQLInsertCompiler, SQLUpdateCompiler, SQLDeleteCompiler)):
        return compiler
    # Apply CTECompiler here, so a later CTEQuery.get_compiler() is a no-op.
    # _StatementCompiler must precede CTECompiler in the final MRO.
    jit_mixin(compiler, CTECompiler)
    jit_mixin(compiler, _StatementCompiler)
    compiler._rebac_cte_root = root
    return compiler


def outer_compiler_mixin(compiler: Any, mixin: type[CompilerMixin], *, root: bool) -> Any:
    """Install an observer outside the final statement/CTE compiler methods."""
    if isinstance(compiler.query, RootQuery):
        hook(compiler, root=root)
    elif hasattr(compiler.query, "_with_ctes"):
        jit_mixin(compiler, CTECompiler)
    return jit_mixin(compiler, mixin)


def root_call(args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
    # Django supplies a connection when compiling expressions and UNION
    # branches. Top-level factories and an AggregateQuery's inner SELECT
    # supply only the database alias. The latter owns a local WITH boundary.
    using = args[0] if args else kwargs.get("using")
    connection = args[1] if len(args) > 1 else kwargs.get("connection")
    return using is not None and connection is None


class RootQuery:
    _with_ctes: tuple[Any, ...] = ()

    def get_compiler(self, *args: Any, **kwargs: Any) -> Any:
        compiler = super().get_compiler(*args, **kwargs)  # type: ignore[misc]
        return hook(compiler, root=root_call(args, kwargs))

    def get_aggregation(self, *args: Any, **kwargs: Any) -> Any:
        # Django's AggregateQuery wrapper does not inherit our compiler.
        with isolated():
            return super().get_aggregation(*args, **kwargs)  # type: ignore[misc]


class _SharedRootQuery(JITMixin, RootQuery):  # type: ignore[misc]  # django-cte is untyped
    _jit_mixin_prefix = "RebacIds"


class _IdSetQuery(_SharedRootQuery):
    _jit_mixin_prefix = "RebacIdSet"
    _rebac_id_sets: tuple[Definition, ...] = ()
    _rebac_fences: tuple[tuple[CTE, bytes], ...] = ()

    def combine(self, rhs: Any, connector: Any) -> None:
        cast(Any, super()).combine(rhs, connector)
        self._rebac_id_sets += getattr(rhs, "_rebac_id_sets", ())
        self._rebac_fences += getattr(rhs, "_rebac_fences", ())


def rebase_query(query: Any, base: type[Query]) -> None:
    """Give a plain Query an execution owner, preserving any JIT opt-ins."""
    if type(query) is Query:
        query.__class__ = base
    elif isinstance(query, JITMixin) and cast(Any, query)._jit_mixin_base is Query:
        query.__class__ = jit_mixin_type(base, *cast(Any, query)._jit_mixins)


def attach(
    rows: QuerySet[Any],
    definitions: tuple[Definition, ...],
    *,
    fence: tuple[CTE, bytes] | None = None,
) -> QuerySet[Any]:
    rows = rows.all()
    query = rows.query
    jit_mixin(query, _IdSetQuery)
    owned = cast(Any, query)
    owned._rebac_id_sets = getattr(query, "_rebac_id_sets", ()) + definitions
    if fence is not None:
        owned._rebac_fences = (*getattr(query, "_rebac_fences", ()), fence)
    return rows


def share_id_sets[T: QuerySet[Any]](queryset: T) -> T:
    """Opt a plain SELECT root (including with_cte) into permission CTE sharing.

    Return a clone. This changes SQL assembly only, not actor scope or audits.
    REBAC querysets already share; they do not need this helper. Django's Query
    class swaps for update()/delete() lose the opt-in; writes keep nested WITHs.
    Pickling preserves the opt-in on roots without embedded permission scopes;
    those scopes retain unpicklable backend state. REBAC queryset pickling still
    strips authority. Custom Query roots need an explicit opt-in when executed
    during compilation of another statement; they are not automatically owned.
    """
    result = queryset.all()
    jit_mixin(result.query, _SharedRootQuery)
    return result
