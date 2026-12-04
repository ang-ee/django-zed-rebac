"""CEL evaluation with provenance for absent parameters; imported lazily.

cel-python represents absent variables as error values. Preserve their names
through CEL operations and discard them only at a decided boolean branch.
Parsing, values, functions and operators remain owned by CEL.
"""

from __future__ import annotations

from typing import Any

from celpy import Runner, celtypes
from celpy.evaluation import Activation, CELEvalError, Evaluator
from lark import Tree


class _Unknown(CELEvalError):
    def __init__(self, names: frozenset[str]) -> None:
        super().__init__("missing caveat parameters")
        self.names = names


class _Partial(Evaluator):
    def __init__(self, ast: Any, activation: Activation, missing: frozenset[str]) -> None:
        super().__init__(ast, activation)
        self.missing = missing
        self.dependencies: list[set[str]] = []

    def sub_evaluator(self, ast: Any) -> _Partial:
        return _Partial(ast, self.activation, self.missing)

    def ident_value(self, name: str, root_scope: bool = False) -> Any:
        try:
            return super().ident_value(name, root_scope)
        except KeyError:
            if name in self.missing:
                return _Unknown(frozenset({name}))
            raise

    def visit_children(self, tree: Any) -> list[Any]:
        # Lark's default bypasses visit(). Include grammar wrappers in the
        # provenance boundary as well as explicit CEL evaluator visits.
        return [self.visit(child) if isinstance(child, Tree) else child for child in tree.children]

    def visit(self, tree: Any) -> Any:
        dependencies: set[str] = set()
        self.dependencies.append(dependencies)
        try:
            result = super().visit(tree)
        except CELEvalError as error:
            # map/filter macros raise their subexpression's error. Keep it as
            # a value so an enclosing decided boolean arm can discard it.
            result = error
        finally:
            self.dependencies.pop()
        if isinstance(result, _Unknown):
            dependencies.update(result.names)
        # Error-value equality and has() must not manufacture a definite bool
        # from an absent parameter. Only the logical operators may settle it.
        if tree.data in {"conditionaland", "conditionalor"} and isinstance(
            result, celtypes.BoolType
        ):
            dependencies.clear()
        if dependencies:
            if self.dependencies:
                self.dependencies[-1].update(dependencies)
            # Operator/argument grammar wrappers return lists, which CEL
            # unpacks; their parent owns the resulting value.
            if not isinstance(result, list):
                return _Unknown(frozenset(dependencies))
        return result

    def _logical(self, tree: Any, *, conjunction: bool) -> Any:
        return self._combine(self.visit_children(tree), conjunction=conjunction)

    def _combine(self, values: list[Any], *, conjunction: bool) -> Any:
        if len(values) == 1:
            return values[0]
        left, right = values
        decisive = not conjunction
        if any(isinstance(v, celtypes.BoolType) and bool(v) == decisive for v in values):
            return celtypes.BoolType(decisive)
        missing = frozenset().union(*(v.names for v in values if isinstance(v, _Unknown)))
        if missing:
            return _Unknown(missing)
        function = celtypes.logical_and if conjunction else celtypes.logical_or
        try:
            return function(left, right)
        except TypeError as exc:
            return CELEvalError("invalid boolean operands", type(exc))

    def conditionaland(self, tree: Any) -> Any:
        return self._logical(tree, conjunction=True)

    def conditionalor(self, tree: Any) -> Any:
        return self._logical(tree, conjunction=False)

    def member_dot_arg(self, tree: Any) -> Any:
        name = str(tree.children[1])
        if name not in {"all", "exists"}:
            return super().member_dot_arg(tree)
        members = self.visit(tree.children[0])
        if isinstance(members, CELEvalError):
            return members
        # CEL owns macro binding and body evaluation. Its default reduction
        # turns two error values into an unlabelled type error; keep the union
        # of absent inputs instead, just as for ordinary && / ||.
        predicate = self.build_ss_macro_eval(tree)
        conjunction = name == "all"
        result: Any = celtypes.BoolType(conjunction)
        for member in members:
            result = self._combine([result, predicate(member)], conjunction=conjunction)
        return result

    def expr(self, tree: Any) -> Any:
        if len(tree.children) != 3:
            return super().expr(tree)
        condition = self.visit(tree.children[0])
        if isinstance(condition, CELEvalError):
            return condition
        if not isinstance(condition, celtypes.BoolType):
            return CELEvalError("invalid conditional operand")
        return self.visit(tree.children[1 if condition else 2])


def evaluate_partial(
    program: Runner, activation: dict[str, Any], missing: frozenset[str]
) -> tuple[Any, tuple[str, ...]]:
    evaluator = _Partial(program.ast, program.new_activation(), missing)
    try:
        return evaluator.evaluate(activation), ()
    except _Unknown as unresolved:
        return None, tuple(sorted(unresolved.names))
