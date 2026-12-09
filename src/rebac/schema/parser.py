"""Parser for SpiceDB-native .zed files.

Hand-written recursive-descent. Covers the SpiceDB-canonical subset relevant
to Django projects (per docs/ZED.md § Reference): definitions, relations with
type unions and subject sets, permissions with `+`/`&`/`-`/arrows, caveats,
wildcards, `use expiration`, `use typechecking`. Does NOT cover composable
schemas (`use import`), `use self`, or the `nil` shortcut beyond keyword.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .ast import (
    BUILTIN_ACTOR_TYPES,
    AllowedSubject,
    Backing,
    Caveat,
    CaveatParam,
    Definition,
    FieldBinding,
    LineageBinding,
    PermArrow,
    PermBinOp,
    PermExpr,
    Permission,
    PermNil,
    PermRef,
    Relation,
    Schema,
    backing_from_dict,
    backing_to_dict,
    is_builtin_reference,
    member,
)

_HEADER_RE = re.compile(r"^//\s*@(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?P<value>.+?)\s*$")
_BACKING_DIRECTIVE_RE = re.compile(r"//\s*rebac:(field|const|attribute|lineage)\s*=\s*(.*?)\s*$")
_TYPE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z_][A-Za-z0-9_]*)*")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ParseError(Exception):
    pass


@dataclass(frozen=True)
class ReferenceIssue:
    resource_type: str
    permission: str
    kind: str
    name: str

    def message(self) -> str:
        if self.kind == "arrow":
            return f"{self.resource_type}: arrow walks via undefined relation {self.name!r}"
        return f"{self.resource_type}: undefined reference {self.name!r} in expression"


# ---------- Tokenizer ----------


@dataclass
class Token:
    kind: str  # "ident", "type", "punct", "keyword", "string", "eof"
    value: str
    line: int
    col: int


_KEYWORDS = {"definition", "relation", "permission", "caveat", "use", "with", "nil"}
# Punct includes characters that legally appear inside caveat CEL bodies so
# the tokenizer can sweep past them; the caveat parser re-reads the body
# from raw source via offset scanning.
_PUNCT = set("{}|+&-=:>,()*#.<[];!?/%")


def _tokenize(text: str) -> list[Token]:
    tokens: list[Token] = []
    i = 0
    line, col = 1, 1
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\n":
            i += 1
            line += 1
            col = 1
            continue
        if c.isspace():
            i += 1
            col += 1
            continue
        # Line comment
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        # Block comment
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            if j == -1:
                raise ParseError(f"Unterminated block comment at line {line}")
            for ch in text[i : j + 2]:
                if ch == "\n":
                    line += 1
                    col = 1
                else:
                    col += 1
            i = j + 2
            continue
        # Identifiers / type names / keywords
        if (c.isascii() and c.isalpha()) or c == "_":
            m = _TYPE_NAME_RE.match(text, i)
            assert m
            value = m.group(0)
            kind = "keyword" if value in _KEYWORDS else ("type" if "/" in value else "ident")
            tokens.append(Token(kind, value, line, col))
            consumed = len(value)
            i += consumed
            col += consumed
            continue
        # Numbers in opaque CEL bodies must survive the lexical sweep. They
        # remain invalid as schema identifiers; the caveat parser reads raw CEL.
        if c.isdigit():
            j = i + 1
            while j < n and text[j].isdigit():
                j += 1
            tokens.append(Token("number", text[i:j], line, col))
            col += j - i
            i = j
            continue
        # Multi-char punct: "->"
        if c == "-" and i + 1 < n and text[i + 1] == ">":
            tokens.append(Token("punct", "->", line, col))
            i += 2
            col += 2
            continue
        # Single-char punct
        if c in _PUNCT:
            tokens.append(Token("punct", c, line, col))
            i += 1
            col += 1
            continue
        # String literals (used in caveat expressions if they appear inline — uncommon)
        if c in ('"', "'"):
            quote = c
            j = i + 1
            while j < n and text[j] != quote:
                if text[j] == "\\":
                    j += 2
                else:
                    j += 1
            if j >= n:
                raise ParseError(f"Unterminated string at line {line}")
            tokens.append(Token("string", text[i + 1 : j], line, col))
            col += j + 1 - i
            i = j + 1
            continue
        raise ParseError(f"Unexpected character {c!r} at line {line}, col {col}")
    tokens.append(Token("eof", "", line, col))
    return tokens


# ---------- Parser ----------


class _Parser:
    def __init__(self, text: str):
        self.text = text
        self.tokens = _tokenize(text)
        self.pos = 0
        self.backing_directives_by_line = self._extract_backing_directives()

    # ----- helpers -----
    def peek(self, offset: int = 0) -> Token:
        idx = self.pos + offset
        if idx >= len(self.tokens):
            return self.tokens[-1]
        return self.tokens[idx]

    def consume(self) -> Token:
        t = self.tokens[self.pos]
        self.pos += 1
        return t

    def expect(self, kind: str, value: str | None = None) -> Token:
        t = self.consume()
        if t.kind != kind or (value is not None and t.value != value):
            want = f"{kind}={value!r}" if value else kind
            raise ParseError(
                f"Expected {want} at line {t.line}, col {t.col}; got {t.kind}={t.value!r}"
            )
        return t

    def expect_name(self) -> Token:
        t = self.consume()
        if t.kind not in ("ident", "keyword"):
            raise ParseError(
                f"Expected identifier at line {t.line}, col {t.col}; got {t.kind}={t.value!r}"
            )
        return t

    def at(self, kind: str, value: str | None = None) -> bool:
        t = self.peek()
        return t.kind == kind and (value is None or t.value == value)

    # ----- top-level -----
    def parse(self) -> Schema:
        schema = Schema(headers=self._extract_headers())
        while not self.at("eof"):
            if self.at("keyword", "use"):
                self.consume()
                pieces: list[str] = ["use"]
                while not self.at("eof") and not (
                    self.at("keyword", "definition")
                    or self.at("keyword", "caveat")
                    or self.at("keyword", "use")
                ):
                    pieces.append(self.consume().value)
                schema.directives.append(" ".join(pieces))
            elif self.at("keyword", "definition"):
                schema.definitions.append(self._parse_definition())
            elif self.at("keyword", "caveat"):
                schema.caveats.append(self._parse_caveat())
            else:
                t = self.peek()
                raise ParseError(f"Unexpected token at line {t.line}, col {t.col}: {t.value!r}")
        return schema

    def parse_permission_expression(self) -> PermExpr:
        """Parse only a permission expression from the token stream."""
        expr = self._parse_expr_exclusion()
        if not self.at("eof"):
            t = self.peek()
            raise ParseError(f"Unexpected token at line {t.line}, col {t.col}: {t.value!r}")
        return expr

    def _extract_headers(self) -> dict[str, str]:
        # Re-scan source for `// @key: value` header comments — tokenizer drops comments.
        headers: dict[str, str] = {}
        for line in self.text.splitlines():
            m = _HEADER_RE.match(line.strip())
            if m:
                headers[m.group("key")] = m.group("value")
        return headers

    def _extract_backing_directives(
        self,
    ) -> dict[int, Backing]:
        directives: dict[int, Backing] = {}
        for lineno, line in enumerate(self.text.splitlines(), start=1):
            comment_start = line.find("//")
            if comment_start == -1:
                continue
            comment = line[comment_start:].strip()
            match = _BACKING_DIRECTIVE_RE.fullmatch(comment)
            if match is None:
                if re.match(r"//\s*rebac:(field|const|attribute|lineage)\b", comment):
                    raise ParseError(f"Malformed relation backing directive at line {lineno}")
                continue
            kind, raw = match.groups()
            try:
                if kind == "const" and not raw.startswith("{"):
                    data = {"kind": "const", "target_id": raw}
                elif kind == "field" and not raw.startswith("{"):
                    data = {"kind": "fk", "path": raw}
                else:
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ValueError("backing directive must be a JSON object")
                    if "kind" in data:
                        raise ValueError("the directive name owns its backing kind")
                    if kind == "field" and "path" not in data:
                        raise ValueError("field backing JSON requires path")
                    data["kind"] = "fk" if kind == "field" else kind
                backing = backing_from_dict(data)
            except (ValueError, TypeError) as exc:
                raise ParseError(f"Invalid rebac:{kind} directive at line {lineno}: {exc}") from exc
            if backing is not None:
                directives[lineno] = backing
        return directives

    def _backing_between(self, *, start_line: int, end_line: int) -> Backing | None:
        matches = [
            (line, backing)
            for line, backing in self.backing_directives_by_line.items()
            if start_line <= line <= end_line
        ]
        if len(matches) > 1:
            lines = ", ".join(str(line) for line, _ in matches)
            raise ParseError(f"Multiple backing directives on relation at lines {lines}")
        return matches[0][1] if matches else None

    # ----- definition -----
    def _parse_definition(self) -> Definition:
        self.expect("keyword", "definition")
        type_tok = self.consume()
        if type_tok.kind not in ("type", "ident"):
            raise ParseError(
                f"Expected definition type name at line {type_tok.line}; got {type_tok.value!r}"
            )
        resource_type = type_tok.value
        self.expect("punct", "{")
        relations: list[Relation] = []
        permissions: list[Permission] = []
        while not self.at("punct", "}"):
            if self.at("keyword", "relation"):
                relations.append(self._parse_relation())
            elif self.at("keyword", "permission"):
                permissions.append(self._parse_permission())
            else:
                t = self.peek()
                raise ParseError(f"Expected relation/permission at line {t.line}; got {t.value!r}")
        self.expect("punct", "}")
        return Definition(resource_type, tuple(relations), tuple(permissions))

    def _parse_relation(self) -> Relation:
        relation_tok = self.expect("keyword", "relation")
        name = self.expect_name().value
        self.expect("punct", ":")
        subjects = []
        with_expiration = False
        while True:
            subjects.append(self._parse_subject_term())
            if self.at("keyword", "with"):
                self.consume()
                ident = self.consume()
                if ident.value != "expiration":
                    raise ParseError(
                        f"Expected 'expiration' after 'with' at line {ident.line}; got {ident.value!r}"
                    )
                with_expiration = True
            if not self.at("punct", "|"):
                break
            self.consume()
        last_token = self.tokens[self.pos - 1]
        backing = self._backing_between(start_line=relation_tok.line, end_line=last_token.line)
        return Relation(name, tuple(subjects), with_expiration, backing)

    def _parse_subject_term(self) -> AllowedSubject:
        type_tok = self.consume()
        if type_tok.kind not in ("type", "ident"):
            raise ParseError(f"Expected subject type at line {type_tok.line}")
        type_name = type_tok.value
        relation = ""
        wildcard = False
        with_caveat = ""
        specific_id = ""
        if self.at("punct", ":"):
            # Three shapes after `:`
            #   `auth/user:*`                  → wildcard
            #   `angee/role:admin`             → specific id, no subject-set
            #   `angee/role:admin#member`      → specific id + subject-set
            self.consume()
            next_tok = self.consume()
            if next_tok.kind == "punct" and next_tok.value == "*":
                wildcard = True
            elif next_tok.kind in ("ident", "keyword"):
                # Schema-side specific-ids are constrained to identifier shape
                # — `[A-Za-z_][A-Za-z0-9_]*`. See `AllowedSubject.id`. The
                # tokenizer never emits an `ident` that violates this, so the
                # parser side has nothing extra to check; bare-`type` tokens
                # (containing `/`) are rejected below because a specific id
                # cannot contain a namespace separator.
                specific_id = next_tok.value
                if self.at("punct", "#"):
                    self.consume()
                    relation = self.expect_name().value
            else:
                # Common authoring mistakes: `role:42` (digit-start, fails at
                # tokenizer level — caller never reaches here); `role:obj-admin`
                # (hyphen splits at tokenizer); `auth/sub/type:something`
                # (namespace separator in id, lands here as kind="type").
                raise ParseError(
                    f"Expected '*' or identifier-shaped resource id after ':' in "
                    f"subject term at line {next_tok.line}; got "
                    f"{next_tok.kind}={next_tok.value!r}. Specific ids in type "
                    f"unions must match [A-Za-z_][A-Za-z0-9_]*."
                )
        elif self.at("punct", "#"):
            self.consume()
            relation = self.expect_name().value
        if self.at("keyword", "with") and self.tokens[self.pos + 1].value != "expiration":
            # `... with caveat_name`. Leave the expiration modifier for
            # _parse_relation; it is not a caveat literally named expiration.
            self.consume()
            with_caveat = self.expect("ident").value
        return AllowedSubject(type_name, relation, wildcard, with_caveat, specific_id)

    def _parse_permission(self) -> Permission:
        self.expect("keyword", "permission")
        name = self.expect_name().value
        self.expect("punct", "=")
        # Capture raw text: re-stitch tokens until end of expression
        start = self.pos
        expr = self._parse_expr_exclusion()
        # Reconstruct raw text from consumed tokens — best-effort.
        raw_pieces: list[str] = []
        for tok in self.tokens[start : self.pos]:
            raw_pieces.append(tok.value)
        return Permission(name, expr, " ".join(raw_pieces))

    # Expression parsing — operator precedence: + (tightest) < & < -
    # (left-associative, per SpiceDB).
    def _parse_expr_exclusion(self) -> PermExpr:
        left = self._parse_expr_intersection()
        while self.at("punct", "-"):
            self.consume()
            right = self._parse_expr_intersection()
            left = PermBinOp("-", left, right)
        return left

    def _parse_expr_intersection(self) -> PermExpr:
        left = self._parse_expr_union()
        while self.at("punct", "&"):
            self.consume()
            right = self._parse_expr_union()
            left = PermBinOp("&", left, right)
        return left

    def _parse_expr_union(self) -> PermExpr:
        left = self._parse_expr_atom()
        while self.at("punct", "+"):
            self.consume()
            right = self._parse_expr_atom()
            left = PermBinOp("+", left, right)
        return left

    def _parse_expr_atom(self) -> PermExpr:
        if self.at("punct", "("):
            self.consume()
            inner = self._parse_expr_exclusion()
            self.expect("punct", ")")
            return inner
        if self.at("keyword", "nil"):
            self.consume()
            return PermNil()
        # ident or type — first token of arrow / ref
        t = self.consume()
        if t.kind not in ("ident", "type", "keyword"):
            raise ParseError(
                f"Expected identifier or '(' in expression at line {t.line}; got {t.value!r}"
            )
        # arrow?
        if self.at("punct", "->"):
            self.consume()
            target = self.expect_name().value
            return PermArrow(t.value, target)
        return PermRef(t.value)

    # ----- caveat -----
    def _parse_caveat(self) -> Caveat:
        self.expect("keyword", "caveat")
        name = self.expect("ident").value
        self.expect("punct", "(")
        params: list[CaveatParam] = []
        if not self.at("punct", ")"):
            params.append(self._parse_caveat_param())
            while self.at("punct", ","):
                self.consume()
                params.append(self._parse_caveat_param())
        self.expect("punct", ")")
        # Caveat body is CEL — too rich to tokenize. Find its source span by
        # scanning the original text from the position of the opening `{`.
        open_brace = self.peek()
        if not (open_brace.kind == "punct" and open_brace.value == "{"):
            raise ParseError(
                f"Expected '{{' to open caveat body at line {open_brace.line}; "
                f"got {open_brace.value!r}"
            )
        body_start = self._absolute_offset_of(open_brace)
        body_text, body_end = self._scan_braced_block(body_start)
        # Re-synchronise the token stream past the closing `}`.
        self._advance_past_offset(body_end)
        return Caveat(name, tuple(params), body_text.strip())

    # ----- helpers used by caveat body scanning -----

    def _absolute_offset_of(self, tok: Token) -> int:
        """Compute byte offset of `tok` in the source by walking line/col."""
        # Simpler: rebuild from line indices.
        offset = 0
        line_no = 1
        for line in self.text.splitlines(keepends=True):
            if line_no == tok.line:
                return offset + tok.col - 1
            offset += len(line)
            line_no += 1
        return offset

    def _scan_braced_block(self, start_offset: int) -> tuple[str, int]:
        """Scan from `start_offset` (positioned on `{`) to matching `}`.

        Returns (body_text_without_braces, end_offset_after_close_brace).
        Honours string literals so `}` inside a quoted string isn't a close.
        """
        if self.text[start_offset] != "{":
            raise ParseError(f"expected '{{' at offset {start_offset}")
        i = start_offset + 1
        body_start = i
        depth = 1
        n = len(self.text)
        while i < n:
            c = self.text[i]
            if c in ('"', "'"):
                quote = c
                # consume string
                i += 1
                while i < n and self.text[i] != quote:
                    if self.text[i] == "\\":
                        i += 2
                    else:
                        i += 1
                i += 1
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return self.text[body_start:i], i + 1
            i += 1
        raise ParseError("Unterminated caveat body")

    def _advance_past_offset(self, target_offset: int) -> None:
        """Move the token cursor to the first token whose start offset >= target."""
        for idx, tok in enumerate(self.tokens[self.pos :], start=self.pos):
            if tok.kind == "eof":
                self.pos = idx
                return
            if self._absolute_offset_of(tok) >= target_offset:
                self.pos = idx
                return
        self.pos = len(self.tokens) - 1

    def _parse_caveat_param(self) -> CaveatParam:
        name = self.expect("ident").value
        # Type may be a simple ident like `int`, `string`, `ipaddress`, `timestamp`,
        # or a generic like `list<string>` — accept any sequence of idents/punct
        # until comma or close paren.
        type_pieces: list[str] = []
        while not self.at("eof") and not self.at("punct", ",") and not self.at("punct", ")"):
            type_pieces.append(self.consume().value)
        if not type_pieces:
            t = self.peek()
            raise ParseError(f"Expected caveat parameter type at line {t.line}")
        return CaveatParam(name, " ".join(type_pieces).strip())


def parse_zed(text: str) -> Schema:
    """Parse a .zed file into a Schema AST."""
    return _Parser(text).parse()


def parse_permission_expression(text: str) -> PermExpr:
    """Public API to parse a single permission expression."""
    return _Parser(text).parse_permission_expression()


def _caveat_identifier_errors(caveat_name: str, expression: str, declared: set[str]) -> list[str]:
    """Find free CEL identifiers in cel-python's syntax tree."""
    from typing import Any

    from ..caveats import _environment
    from ..errors import CaveatUnsupportedError

    # CEL language definition: KEYWORD and RESERVED are not identifiers,
    # even when cel-python's activation happens to accept their spelling.
    reserved = set(
        "true false null in as break const continue else for function if import "
        "let loop package namespace return var void while".split()
    )
    if forbidden := declared & reserved:
        return [
            f"caveat {caveat_name}: parameter {name!r} is a CEL reserved word"
            for name in sorted(forbidden)
        ]
    try:
        environment = _environment()
        tree = environment.compile(expression)
    except CaveatUnsupportedError as exc:
        return [f"caveat {caveat_name}: {exc}"]
    except Exception as exc:
        # Broad on purpose: cel-python decides what its parser raises, and
        # validation reports an expression it rejects as an error of the schema.
        return [f"caveat {caveat_name}: invalid CEL expression: {exc}"]

    builtins = {
        "bool",
        "bytes",
        "double",
        "duration",
        "dyn",
        "int",
        "list",
        "map",
        "null_type",
        "string",
        "timestamp",
        "type",
        "uint",
    }
    free: set[str] = set()
    invalid: set[str] = set()
    # Use the evaluator's binding path, without evaluating caller expressions.
    # Package containers can win over values even when the name is declared.
    activation = environment.program(tree).new_activation()
    sentinel = object()
    activation.identifiers.load_values(dict.fromkeys(sorted(declared), sentinel))
    for name in sorted(declared):
        if activation.resolve_variable(name) is not sentinel:
            invalid.add(f"parameter {name!r} cannot be bound by CEL (reserved package prefix)")

    def bare_binding(node: Any) -> str | None:
        if getattr(node, "data", None) == "ident":
            return str(node.children[0])
        children = list(getattr(node, "children", ()))
        if len(children) == 1 and hasattr(children[0], "data"):
            return bare_binding(children[0])
        return None

    def visit(node: Any, bound: frozenset[str]) -> None:
        kind = getattr(node, "data", None)
        if kind == "ident":
            name = str(node.children[0])
            if name not in declared | builtins | bound:
                free.add(name)
            return
        if kind == "dot_ident":
            invalid.add("leading-dot identifier")
            return
        if kind == "member_dot_arg" and len(node.children) >= 3:
            receiver, method, arguments = node.children[:3]
            visit(receiver, bound)
            args = list(getattr(arguments, "children", ()))
            if str(method) == "reduce":
                invalid.add("unsupported CEL macro 'reduce'")
            elif str(method) in {"exists", "exists_one", "all", "map", "filter"}:
                binder_name = bare_binding(args[0]) if args else None
                if binder_name is None:
                    invalid.add(f"{method} macro requires a bare binder name")
                for arg in args[1:]:
                    visit(arg, bound | ({binder_name} if binder_name is not None else set()))
            else:
                visit(arguments, bound)
            return
        if kind == "ident_arg":
            for child in node.children[1:]:
                visit(child, bound)
            return
        for child in getattr(node, "children", ()):
            visit(child, bound)

    visit(tree, frozenset())
    return [
        *(f"caveat {caveat_name}: {issue}" for issue in sorted(invalid)),
        *(f"caveat {caveat_name}: undeclared identifier {name!r}" for name in sorted(free)),
    ]


def validate_schema(schema: Schema, *, allow_undefined_types: bool = False) -> list[str]:
    """Cross-check references inside the schema. Returns a list of error strings.

    Empty list means valid. Fragments may defer types supplied by other apps.
    """
    errors = subject_relation_errors(schema, allow_undefined_types=allow_undefined_types)
    errors.extend(wildcard_arrow_errors(schema))
    errors.extend(backing_errors(schema))
    errors.extend(builtin_relation_errors(schema))
    caveat_names = {c.name for c in schema.caveats}
    for caveat in schema.caveats:
        declared = {param.name for param in caveat.params}
        errors.extend(_caveat_identifier_errors(caveat.name, caveat.expression, declared))

    for definition in schema.definitions:
        if definition.resource_type in BUILTIN_ACTOR_TYPES:
            errors.append(
                f"{definition.resource_type!r} is a reserved built-in actor "
                "and cannot be declared as a definition"
            )
        relation_names = {r.name for r in definition.relations}
        permission_names = {p.name for p in definition.permissions}
        if len(relation_names) != len(definition.relations):
            errors.append(f"{definition.resource_type}: duplicate relation name")
        if len(permission_names) != len(definition.permissions):
            errors.append(f"{definition.resource_type}: duplicate permission name")

        for relation in definition.relations:
            for sub in relation.allowed_subjects:
                if sub.type in BUILTIN_ACTOR_TYPES:
                    errors.append(
                        f"{definition.resource_type}#{relation.name}: "
                        f"reserved built-in actor {sub.type!r} is valid only "
                        "inside permission expressions"
                    )
                # An unresolved target definition may belong to another package,
                # so fragment validation defers it until the effective schema is
                # loaded. When the target is present, however, its
                # relation/permission namespace is authoritative. We also check
                # that caveat names referenced inline exist in this schema.
                if sub.with_caveat and sub.with_caveat not in caveat_names:
                    errors.append(
                        f"{definition.resource_type}#{relation.name}: "
                        f"unknown caveat {sub.with_caveat!r}"
                    )

        for perm in definition.permissions:
            errors.extend(
                issue.message()
                for issue in _validate_expr(
                    perm.expression, definition, perm.name, relation_names, permission_names
                )
            )
        # Detect duplicate names within a definition.
        all_names = list(relation_names) + list(permission_names)
        if len(all_names) != len(set(all_names)):
            errors.append(
                f"{definition.resource_type}: name collision between relations and permissions"
            )

    return errors


def builtin_relation_errors(schema: Schema) -> list[str]:
    """Refuse declarations that expression resolution treats as actor tests."""
    return [
        f"{definition.resource_type}#{relation.name}: relation {relation.name!r} "
        "collides with a reserved built-in subject reference; rename the relation"
        for definition in schema.definitions
        for relation in definition.relations
        if is_builtin_reference(relation.name)
    ]


def backing_errors(schema: Schema) -> list[str]:
    """Runtime and source validation share the same backing contracts."""
    errors: list[str] = []
    for definition in schema.definitions:
        for relation in definition.relations:
            if relation.backing is not None:
                try:
                    backing_from_dict(backing_to_dict(relation.backing))
                except (ValueError, TypeError) as exc:
                    errors.append(f"{definition.resource_type}#{relation.name}: {exc}")
                if len(relation.allowed_subjects) != 1 and not (
                    relation.allowed_subjects
                    and isinstance(relation.backing, FieldBinding)
                    and relation.backing.generic
                ):
                    errors.append(
                        f"{definition.resource_type}#{relation.name}: "
                        'backed relation must declare exactly one subject type unless its field backing has "generic": true'
                    )
                if relation.with_expiration:
                    errors.append(
                        f"{definition.resource_type}#{relation.name}: "
                        "backed relation cannot use expiration"
                    )
                if isinstance(relation.backing, LineageBinding) and any(
                    sub.type != definition.resource_type for sub in relation.allowed_subjects
                ):
                    errors.append(
                        f"{definition.resource_type}#{relation.name}: "
                        "lineage-backed relation must name its own type"
                    )
            for sub in relation.allowed_subjects:
                if relation.backing is not None:
                    if sub.wildcard or sub.relation or sub.id:
                        errors.append(
                            f"{definition.resource_type}#{relation.name}: "
                            "backed relation must point at one concrete type"
                        )
                    if sub.with_caveat:
                        errors.append(
                            f"{definition.resource_type}#{relation.name}: "
                            "backed relation cannot use a caveat"
                        )
    return errors


def _references_wildcard(
    schema: Schema, type_: str, name: str, memo: dict[tuple[str, str], bool]
) -> bool:
    """Memoize the least fixed point once, including cycles and shared diamonds."""
    if not memo:
        parents: dict[tuple[str, str], set[tuple[str, str]]] = {}
        pending = []
        for definition in schema.definitions:
            for relation in definition.relations:
                key = definition.resource_type, relation.name
                memo[key] = any(subject.wildcard for subject in relation.allowed_subjects)
                if memo[key]:
                    pending.append(key)
                for subject in relation.allowed_subjects:
                    if subject.relation:
                        parents.setdefault((subject.type, subject.relation), set()).add(key)
        while pending:
            for parent in sorted(parents.get(pending.pop(), ())):
                if not memo[parent]:
                    memo[parent] = True
                    pending.append(parent)
    return memo.get((type_, name), False)


def subject_relation_errors(schema: Schema, *, allow_undefined_types: bool = False) -> list[str]:
    """Effective subject types, relation suffixes and transitive wildcards.

    Source fragments may defer absent types until every app has contributed.
    SpiceDB exempts subject-set references within the declaring type from
    its transitive-wildcard refusal; cross-type references have no exemption.
    """
    errors: list[str] = []
    wildcard_memo: dict[tuple[str, str], bool] = {}
    for definition in schema.definitions:
        for relation in definition.relations:
            for subject in relation.allowed_subjects:
                target = schema.get_definition(subject.type)
                if target is None:
                    if not allow_undefined_types:
                        errors.append(
                            f"{definition.resource_type}#{relation.name}: "
                            f"undefined subject type {subject.type!r}"
                        )
                    continue
                if not subject.relation:
                    continue
                if any(item.name == subject.relation for item in target.relations):
                    if subject.type != definition.resource_type and _references_wildcard(
                        schema, subject.type, subject.relation, wildcard_memo
                    ):
                        errors.append(
                            f"{definition.resource_type}#{relation.name}: "
                            f"{subject.type}#{subject.relation} includes a wildcard; "
                            "wildcard relations cannot be transitively included"
                        )
                    continue
                target_kind = (
                    "names a permission"
                    if any(item.name == subject.relation for item in target.permissions)
                    else "does not name a declared relation"
                )
                errors.append(
                    f"{definition.resource_type}#{relation.name}: subject relation "
                    f"{subject.type}#{subject.relation} {target_kind}; relationship subjects "
                    "may reference relations only. Store a direct object in the relation, "
                    "use relation->permission in the resource permission, and migrate existing "
                    "tuples together with the schema"
                )
    return errors


def wildcard_arrow_errors(schema: Schema) -> list[str]:
    """No arrow may walk a relation that includes a wildcard, even indirectly."""
    errors: list[str] = []
    wildcard_memo: dict[tuple[str, str], bool] = {}

    def visit(type_: str, name: str, expr: PermExpr) -> None:
        if isinstance(expr, PermArrow) and _references_wildcard(
            schema, type_, expr.via, wildcard_memo
        ):
            errors.append(
                f"{type_}#{name}: relation {expr.via!r} includes a wildcard; "
                "wildcard relations cannot be used on the left side of arrows"
            )
        elif isinstance(expr, PermBinOp):
            visit(type_, name, expr.left)
            visit(type_, name, expr.right)

    for definition in schema.definitions:
        for permission in definition.permissions:
            visit(definition.resource_type, permission.name, permission.expression)
    return errors


def _validate_expr(
    expr: PermExpr,
    definition: Definition,
    permission: str,
    relation_names: set[str],
    permission_names: set[str],
) -> list[ReferenceIssue]:
    errors: list[ReferenceIssue] = []
    if isinstance(expr, PermNil):
        return errors
    if isinstance(expr, PermRef):
        if expr.name in BUILTIN_ACTOR_TYPES:
            return errors
        if expr.name not in relation_names and expr.name not in permission_names:
            errors.append(
                ReferenceIssue(definition.resource_type, permission, "reference", expr.name)
            )
        return errors
    if isinstance(expr, PermArrow):
        if expr.via not in relation_names:
            errors.append(ReferenceIssue(definition.resource_type, permission, "arrow", expr.via))
        return errors
    if isinstance(expr, PermBinOp):
        errors.extend(
            _validate_expr(expr.left, definition, permission, relation_names, permission_names)
        )
        errors.extend(
            _validate_expr(expr.right, definition, permission, relation_names, permission_names)
        )
    return errors


def reference_issues(schema: Schema) -> list[ReferenceIssue]:
    """Structured reference diagnostics for baseline/composition comparison."""
    return [
        issue
        for definition in schema.definitions
        for permission in definition.permissions
        for issue in _validate_expr(
            permission.expression,
            definition,
            permission.name,
            {relation.name for relation in definition.relations},
            {item.name for item in definition.permissions},
        )
    ]


def missing_arrow_targets(
    schema: Schema, definition: Definition, expression: PermExpr
) -> set[tuple[str, str, str]]:
    """Missing (relation, target, subject type) names, not schema refusals.

    Baseline arrows retain SpiceDB's empty-arm rule. W024 reports these names;
    override loading uses the same names to identify stale stored arms.
    """
    if isinstance(expression, PermBinOp):
        return missing_arrow_targets(schema, definition, expression.left) | missing_arrow_targets(
            schema, definition, expression.right
        )
    if not isinstance(expression, PermArrow):
        return set()
    relation = next((r for r in definition.relations if r.name == expression.via), None)
    if relation is None:
        return set()  # reference_issues owns missing left sides.
    return {
        (expression.via, expression.target, allowed.type)
        for allowed in relation.allowed_subjects
        if (subject := schema.get_definition(allowed.type)) is None
        or member(subject, expression.target) is None
    }
