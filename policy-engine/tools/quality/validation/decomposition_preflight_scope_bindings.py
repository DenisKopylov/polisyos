"""Lexical binding and read-dependency analysis for dynamic import checks."""

from __future__ import annotations

import ast
from collections.abc import Sequence


class _DynamicImportScopeNames(ast.NodeVisitor):
    """Collect lexical bindings without crossing function/class/comprehension scopes."""

    def __init__(self) -> None:
        self.names: set[str] = set()
        self.globals: set[str] = set()
        self.nonlocals: set[str] = set()

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.names.add(node.id)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.names.add(alias.asname or alias.name.split(".", 1)[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name != "*":
                self.names.add(alias.asname or alias.name)

    def visit_Global(self, node: ast.Global) -> None:
        self.globals.update(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self.nonlocals.update(node.names)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.names.add(node.name)
        self.generic_visit(node)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name:
            self.names.add(node.name)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name:
            self.names.add(node.name)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest:
            self.names.add(node.rest)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.names.add(node.name)
        self._visit_definition_expressions(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.names.add(node.name)
        self._visit_definition_expressions(node)

    def _visit_definition_expressions(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        for expression in (*node.decorator_list, *node.args.defaults):
            self.visit(expression)
        for expression in node.args.kw_defaults:
            if expression is not None:
                self.visit(expression)
        for argument in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ):
            if argument.annotation is not None:
                self.visit(argument.annotation)
        for argument in (node.args.vararg, node.args.kwarg):
            if argument is not None and argument.annotation is not None:
                self.visit(argument.annotation)
        if node.returns is not None:
            self.visit(node.returns)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for expression in (*node.args.defaults, *node.args.kw_defaults):
            if expression is not None:
                self.visit(expression)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.names.add(node.name)
        for expression in (*node.decorator_list, *node.bases):
            self.visit(expression)
        for keyword in node.keywords:
            self.visit(keyword.value)

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension_outer_bindings(node)

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension_outer_bindings(node)

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension_outer_bindings(node)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension_outer_bindings(node)

    def _visit_comprehension_outer_bindings(
        self,
        node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp,
    ) -> None:
        generators = node.generators
        if generators:
            self.visit(generators[0].iter)
        stack = list(ast.iter_child_nodes(node))
        while stack:
            child = stack.pop()
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(child, ast.NamedExpr):
                self.names.update(
                    name.id for name in ast.walk(child.target) if isinstance(name, ast.Name)
                )
                stack.extend(ast.iter_child_nodes(child.value))
                continue
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                continue
            stack.extend(ast.iter_child_nodes(child))


def _scope_local_bindings(nodes: Sequence[ast.stmt]) -> tuple[set[str], set[str], set[str]]:
    collector = _DynamicImportScopeNames()
    for node in nodes:
        collector.visit(node)
    locals_ = collector.names - collector.globals - collector.nonlocals
    return locals_, collector.globals, collector.nonlocals


class _DynamicImportScopeReadCollector(ast.NodeVisitor):
    """Collect direct reads and child scopes without executing them."""

    def __init__(self, *, future_annotations: bool = False) -> None:
        self.future_annotations = future_annotations
        self.read_names: set[str] = set()
        self.calls: list[ast.Call] = []
        self.child_scopes: list[ast.AST] = []

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.read_names.add(node.id)

    def visit_Call(self, node: ast.Call) -> None:
        self.calls.append(node)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.child_scopes.append(node)
        self._visit_definition_expressions(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.child_scopes.append(node)
        self._visit_definition_expressions(node)

    def _visit_definition_expressions(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for expression in (*node.decorator_list, *node.args.defaults):
            self.visit(expression)
        for expression in node.args.kw_defaults:
            if expression is not None:
                self.visit(expression)
        if not self.future_annotations:
            for argument in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
                *((node.args.vararg,) if node.args.vararg else ()),
                *((node.args.kwarg,) if node.args.kwarg else ()),
            ):
                if argument.annotation is not None:
                    self.visit(argument.annotation)
            if node.returns is not None:
                self.visit(node.returns)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.child_scopes.append(node)
        for expression in (*node.decorator_list, *node.bases):
            self.visit(expression)
        for keyword in node.keywords:
            self.visit(keyword.value)
        for statement in node.body:
            self.visit(statement)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.child_scopes.append(node)
        for expression in (*node.args.defaults, *node.args.kw_defaults):
            if expression is not None:
                self.visit(expression)


def _dynamic_scope_read_dependencies(
    scope: ast.AST,
    *,
    future_annotations: bool = False,
) -> tuple[frozenset[str], tuple[ast.Call, ...], tuple[ast.AST, ...]]:
    """Return free reads, calls, and deferred children for one source scope."""
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        statements = scope.body
        local_names, _, _ = _scope_local_bindings(statements)
        local_names.update(
            arg.arg
            for arg in (
                *scope.args.posonlyargs,
                *scope.args.args,
                *scope.args.kwonlyargs,
                *((scope.args.vararg,) if scope.args.vararg else ()),
                *((scope.args.kwarg,) if scope.args.kwarg else ()),
            )
        )
    elif isinstance(scope, ast.ClassDef):
        statements = scope.body
        local_names, _, _ = _scope_local_bindings(statements)
    elif isinstance(scope, ast.Lambda):
        statements = [ast.Expr(value=scope.body)]
        local_names = {
            arg.arg
            for arg in (
                *scope.args.posonlyargs,
                *scope.args.args,
                *scope.args.kwonlyargs,
                *((scope.args.vararg,) if scope.args.vararg else ()),
                *((scope.args.kwarg,) if scope.args.kwarg else ()),
            )
        }
    else:
        return frozenset(), (), ()

    collector = _DynamicImportScopeReadCollector(future_annotations=future_annotations)
    for statement in statements:
        collector.visit(statement)
    return (
        frozenset(collector.read_names - local_names),
        tuple(collector.calls),
        tuple(collector.child_scopes),
    )


def _dynamic_scope_cross_writes(
    scope: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
) -> tuple[set[str], set[str]]:
    """Return possible global/nonlocal writes across one deferred scope tree."""
    global_writes: set[str] = set()
    nonlocal_writes: set[str] = set()
    scope_types = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

    def own_writes(statements: Sequence[ast.stmt]) -> tuple[set[str], set[str]]:
        collector = _DynamicImportScopeNames()
        for statement in statements:
            collector.visit(statement)
        return collector.names & collector.globals, collector.names & collector.nonlocals

    def nested_scopes(
        statements: Sequence[ast.stmt],
    ) -> list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef]:
        found: list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = []
        stack: list[ast.AST] = list(reversed(statements))
        while stack:
            node = stack.pop()
            if isinstance(node, scope_types):
                found.append(node)
                continue
            stack.extend(reversed(list(ast.iter_child_nodes(node))))
        return found

    pending = [scope]
    while pending:
        current = pending.pop()
        own_global, own_nonlocal = own_writes(current.body)
        global_writes.update(own_global)
        nonlocal_writes.update(own_nonlocal)
        pending.extend(nested_scopes(current.body))
    return global_writes, nonlocal_writes


def _future_annotations_enabled(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )
