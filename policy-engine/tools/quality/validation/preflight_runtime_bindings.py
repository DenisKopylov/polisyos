"""Track eager binding targets, lexical scope and call frame knowledge."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from tools.quality.validation.preflight_import_values import (
    _DYNAMIC_COMPREHENSION_VALUE_LIMIT,
    _DYNAMIC_UNKNOWN,
    _DynamicImportBinding,
)
from tools.quality.validation.preflight_namespace_values import (
    _dynamic_string_binding,
    _dynamic_union_binding,
    _join_dynamic_bindings,
)


def _resolve_relative_import(current_module: str, module: str | None, level: int) -> str:
    if level == 0:
        return module or ""
    current_parts = current_module.split(".")
    if current_parts[-1] != "__init__":
        current_parts = current_parts[:-1]
    base = current_parts[: max(0, len(current_parts) - level + 1)]
    if module:
        base.extend(module.split("."))
    return ".".join(base)


def _runtime_relative_import(
    current_module: str,
    module: str | None,
    level: int,
    *,
    is_package: bool,
) -> str:
    """Resolve a relative import using the source path's package identity."""
    if level == 0:
        return module or ""
    current_parts = current_module.split(".")
    if not is_package:
        current_parts = current_parts[:-1]
    base = current_parts[: max(0, len(current_parts) - level + 1)]
    if module:
        base.extend(module.split("."))
    return ".".join(base)


def _callable_definitions(
    tree: ast.Module,
    module: str,
) -> tuple[dict[tuple[str, str, int, int], ast.FunctionDef | ast.AsyncFunctionDef], set[str]]:
    """Index every function definition by module, lexical name, and source identity."""
    functions: dict[tuple[str, str, int, int], ast.FunctionDef | ast.AsyncFunctionDef] = {}
    classes: set[str] = set()

    def walk(statements: Sequence[ast.stmt], prefix: str = "") -> None:
        for statement in statements:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}.{statement.name}" if prefix else statement.name
                identity = (module, name, statement.lineno, statement.col_offset)
                functions[identity] = statement
                walk(statement.body, name)
            elif isinstance(statement, ast.ClassDef):
                name = f"{prefix}.{statement.name}" if prefix else statement.name
                classes.add(name)
                walk(statement.body, name)
            elif isinstance(statement, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                walk(statement.body, prefix)
                walk(statement.orelse, prefix)
            elif isinstance(statement, (ast.With, ast.AsyncWith)):
                walk(statement.body, prefix)
            elif isinstance(statement, (ast.Try, ast.TryStar)):
                walk(statement.body, prefix)
                walk(statement.orelse, prefix)
                walk(statement.finalbody, prefix)
                for handler in statement.handlers:
                    walk(handler.body, prefix)
            elif isinstance(statement, ast.Match):
                for case in statement.cases:
                    walk(case.body, prefix)

    walk(tree.body)
    return functions, classes


def _binding_names(target: ast.AST) -> set[str]:
    """Return names assigned by an assignment target."""
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        return (
            set().union(*(_binding_names(item) for item in target.elts)) if target.elts else set()
        )
    if isinstance(target, ast.Starred):
        return _binding_names(target.value)
    return set()


def _binding_target_owner_names(target: ast.AST) -> set[str]:
    """Return names owning attribute or subscript targets in an assignment."""
    if isinstance(target, (ast.Tuple, ast.List)):
        return (
            set().union(*(_binding_target_owner_names(item) for item in target.elts))
            if target.elts
            else set()
        )
    if isinstance(target, ast.Starred):
        return _binding_target_owner_names(target.value)
    if isinstance(target, (ast.Attribute, ast.Subscript)):
        return _expression_owner_names(target.value)
    return set()


def _expression_owner_names(node: ast.AST) -> set[str]:
    """Find a lexical name owning a stored attribute or subscript value."""
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Attribute, ast.Subscript)):
        return _expression_owner_names(node.value)
    return set()


def _pattern_binding_names(pattern: ast.pattern) -> set[str]:
    """Return captured names from a structural-match pattern."""
    if isinstance(pattern, ast.MatchAs):
        names = {pattern.name} if pattern.name else set()
        return names | (_pattern_binding_names(pattern.pattern) if pattern.pattern else set())
    if isinstance(pattern, ast.MatchStar):
        return {pattern.name} if pattern.name else set()
    if isinstance(pattern, ast.MatchMapping):
        names = {pattern.rest} if pattern.rest else set()
        for child in pattern.patterns:
            names.update(_pattern_binding_names(child))
        return names
    if isinstance(pattern, ast.MatchClass):
        children = [*pattern.patterns, *pattern.kwd_patterns]
        return (
            set().union(*(_pattern_binding_names(child) for child in children))
            if children
            else set()
        )
    if isinstance(pattern, ast.MatchSequence):
        return (
            set().union(*(_pattern_binding_names(child) for child in pattern.patterns))
            if pattern.patterns
            else set()
        )
    if isinstance(pattern, ast.MatchOr):
        return (
            set().union(*(_pattern_binding_names(child) for child in pattern.patterns))
            if pattern.patterns
            else set()
        )
    return set()


class _FunctionBindingCollector(ast.NodeVisitor):
    """Find bindings owned by one function scope without entering nested scopes."""

    def __init__(self) -> None:
        self.bound: set[str] = set()
        self.globals: set[str] = set()
        self.nonlocals: set[str] = set()

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bound.add(node.id)

    def visit_Import(self, node: ast.Import) -> None:
        self.bound.update(alias.asname or alias.name.split(".")[0] for alias in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.bound.update(alias.asname or alias.name for alias in node.names if alias.name != "*")

    def visit_Global(self, node: ast.Global) -> None:
        self.globals.update(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self.nonlocals.update(node.names)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.bound.add(node.name)
        if node.type is not None:
            self.visit(node.type)
        for statement in node.body:
            self.visit(statement)

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        for case in node.cases:
            self.bound.update(_pattern_binding_names(case.pattern))
            if case.guard is not None:
                self.visit(case.guard)
            for statement in case.body:
                self.visit(statement)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.bound.add(node.name)

    # ast.NodeVisitor requires these exact protocol spellings.
    visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.bound.add(node.name)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        return


def _function_scope_bindings(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[set[str], set[str], set[str]]:
    """Return local, module-global, and enclosing-scope writes separately."""
    collector = _FunctionBindingCollector()
    arguments = function.args
    for argument in (
        *arguments.posonlyargs,
        *arguments.args,
        *arguments.kwonlyargs,
    ):
        collector.bound.add(argument.arg)
    if arguments.vararg is not None:
        collector.bound.add(arguments.vararg.arg)
    if arguments.kwarg is not None:
        collector.bound.add(arguments.kwarg.arg)
    for statement in function.body:
        collector.visit(statement)
    global_writes = collector.bound & collector.globals
    nonlocal_writes = collector.bound & collector.nonlocals
    local_names = collector.bound - collector.globals - collector.nonlocals
    return local_names, global_writes, nonlocal_writes


def _global_writes_in_statements(statements: Sequence[ast.stmt]) -> set[str]:
    """Find explicit global names assigned in one class/module statement block."""
    names: set[str] = set()
    globals_declared: set[str] = set()

    class GlobalWrites(ast.NodeVisitor):
        def visit_Name(self, node: ast.Name) -> None:
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                names.add(node.id)

        def visit_Global(self, node: ast.Global) -> None:
            globals_declared.update(node.names)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            return

        # ast.NodeVisitor requires these exact protocol spellings.
        visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            return

        def visit_Lambda(self, node: ast.Lambda) -> None:
            return

    visitor = GlobalWrites()
    for statement in statements:
        visitor.visit(statement)
    return names & globals_declared


def _type_checking_runtime_branch(
    node: ast.AST,
    *,
    bindings: Mapping[str, str],
) -> bool | None:
    """Classify only a still-live imported typing sentinel as a deferred branch."""
    if isinstance(node, ast.Name) and bindings.get(node.id) == "type_checking":
        return False
    if (
        isinstance(node, ast.Attribute)
        and node.attr == "TYPE_CHECKING"
        and isinstance(node.value, ast.Name)
        and bindings.get(node.value.id) == "typing_module"
    ):
        return False
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        branch = _type_checking_runtime_branch(node.operand, bindings=bindings)
        return None if branch is None else not branch
    return None


@dataclass(frozen=True)
class _BindingTarget:
    """One source-identified possible value target in a binding."""

    kind: str
    module: str
    symbol: str | None
    line: int = -1
    column: int = -1

    def sort_key(self) -> tuple[str, str, bool, str, int, int]:
        return (
            self.kind,
            self.module,
            self.symbol is None,
            self.symbol or "",
            self.line,
            self.column,
        )


def _source_string_alternatives(binding: _DynamicImportBinding) -> tuple[str, ...]:
    """Return exact string alternatives without dropping open/non-string members."""
    if binding.kind == "string" and binding.name is not None:
        return (binding.name,)
    if binding.kind == "union" and binding.items is not None:
        return tuple(
            sorted(
                {value for member in binding.items for value in _source_string_alternatives(member)}
            )
        )
    return ()


def _source_value_is_closed_string(binding: _DynamicImportBinding) -> bool:
    """Whether every member is a concrete string with no unknown alternative."""
    if binding.kind == "string":
        return binding.name is not None
    if binding.kind == "union" and binding.items:
        return all(_source_value_is_closed_string(member) for member in binding.items)
    return False


def _source_value_add(
    left: _DynamicImportBinding,
    right: _DynamicImportBinding,
    *,
    value_limit: int = _DYNAMIC_COMPREHENSION_VALUE_LIMIT,
    character_limit: int = 4096,
) -> _DynamicImportBinding:
    """Concatenate bounded exact strings and retain unknown/non-string paths."""
    products = {
        first + second
        for first in _source_string_alternatives(left)
        for second in _source_string_alternatives(right)
    }
    overflow = len(products) > value_limit or any(
        len(value) > character_limit for value in products
    )
    if overflow:
        products.clear()
    alternatives = [_dynamic_string_binding(value) for value in sorted(products)]
    if (
        overflow
        or not _source_value_is_closed_string(left)
        or not _source_value_is_closed_string(right)
    ):
        alternatives.append(_DYNAMIC_UNKNOWN)
    return _dynamic_union_binding(alternatives)


@dataclass(frozen=True)
class _BindingKnowledge:
    """Joined targets, source-value payload, uncertainty, and provenance."""

    known_possible_targets: frozenset[_BindingTarget] = frozenset()
    possible_unknown: bool = False
    source_value_origins: frozenset[_BindingTarget] = frozenset()
    builtin_value_kinds: frozenset[str] = frozenset()
    source_value: _DynamicImportBinding | None = None

    def join(self, other: _BindingKnowledge) -> _BindingKnowledge:
        source_values = [
            value for value in (self.source_value, other.source_value) if value is not None
        ]
        if self.possible_unknown or other.possible_unknown:
            source_values.append(_DYNAMIC_UNKNOWN)
        return _BindingKnowledge(
            self.known_possible_targets | other.known_possible_targets,
            self.possible_unknown or other.possible_unknown,
            self.source_value_origins | other.source_value_origins,
            self.builtin_value_kinds | other.builtin_value_kinds,
            _join_dynamic_bindings(source_values) if source_values else None,
        )

    def targets_for(self, kind: str) -> set[_BindingTarget]:
        return {target for target in self.known_possible_targets if target.kind == kind}

    @property
    def definitely_resolved(self) -> bool:
        return bool(self.known_possible_targets) and not self.possible_unknown


@dataclass(frozen=True)
class _CapturedDefault:
    """Abstract value captured when a source function is defined."""

    knowledge: _BindingKnowledge


_GlobalEffect = tuple[_BindingKnowledge, str | None]
_SourceCallContext = tuple[tuple[str, str, int, int], tuple[tuple[str, _BindingKnowledge], ...]]


@dataclass(frozen=True)
class _EvaluatedCallFrame:
    """Values frozen in Python's order while evaluating one call expression."""

    callable_targets: frozenset[tuple[str, str, int, int]]
    class_targets: frozenset[tuple[str, str]]
    callable_knowledge: _BindingKnowledge
    receiver_knowledge: _BindingKnowledge | None
    argument_knowledge: tuple[tuple[int, _BindingKnowledge], ...]
    builtin_symbol: str | None


def _instance_class_for_target(target: _BindingTarget) -> tuple[str, str] | None:
    """Decode the class identity carried by an instance binding target."""
    if target.kind != "instance" or target.symbol is None:
        return None
    if "::" in target.symbol:
        class_module, class_symbol = target.symbol.split("::", 1)
        return class_module, class_symbol
    # Receiver parameters retain class knowledge but lack allocation identity.
    return target.module, target.symbol
