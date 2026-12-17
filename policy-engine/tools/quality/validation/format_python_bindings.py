"""Conservative name and loader bindings for the workspace Python census."""

from __future__ import annotations

import ast
import re
from typing import Any

IMPORT_CALLS = frozenset(
    {
        "importlib.import_module",
        "builtins.__import__",
        "__import__",
    }
)
PLUGIN_DISCOVERY_CALLS = frozenset(
    {
        "importlib.metadata.entry_points",
        "metadata.entry_points",
        "pkg_resources.iter_entry_points",
        "pkgutil.iter_modules",
        "pkgutil.walk_packages",
        "pkgutil.find_loader",
        "pkgutil.get_loader",
        "pkgutil.extend_path",
    }
)
MODULE_PROBE_CALLS = frozenset(
    {
        "importlib.util.find_spec",
        "importlib.util.spec_from_file_location",
        "importlib.util.module_from_spec",
        "runpy.run_module",
        "runpy.run_path",
    }
)
DYNAMIC_EVAL_CALLS = frozenset({"builtins.eval", "builtins.exec", "eval", "exec"})
DYNAMIC_GETATTR_CALLS = frozenset({"builtins.getattr", "getattr"})
DYNAMIC_HASATTR_CALLS = frozenset({"builtins.hasattr", "hasattr"})
DYNAMIC_SETATTR_CALLS = frozenset({"builtins.setattr", "setattr"})
_LOADER_NAME_RE = re.compile(r"(?:import|loader|plugin|entry_point|dispatch)", re.IGNORECASE)

_CONDITIONAL = (
    ast.If,
    ast.IfExp,
    ast.BoolOp,
    ast.Match,
    ast.Try,
    ast.TryStar,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.With,
    ast.AsyncWith,
    ast.ListComp,
    ast.SetComp,
    ast.GeneratorExp,
    ast.DictComp,
)
_LOADERS = (
    IMPORT_CALLS
    | MODULE_PROBE_CALLS
    | PLUGIN_DISCOVERY_CALLS
    | DYNAMIC_EVAL_CALLS
    | DYNAMIC_GETATTR_CALLS
    | DYNAMIC_HASATTR_CALLS
    | DYNAMIC_SETATTR_CALLS
    | {
        "importlib",
        "importlib.util",
        "importlib.metadata",
        "runpy",
        "pkgutil",
        "builtins",
        "<unknown-loader>",
    }
)


class PythonBindings(ast.NodeVisitor):
    """Propagate straight-line literals without selecting a winning branch.

    Conditional writes may not execute, including zero-trip loops and short
    circuits. Forget the literal at each such write. A possible loader on
    either side must remain visible even when the other binding is ordinary.
    """

    def __init__(self) -> None:
        self._conditional = 0
        self.alias_scopes: list[dict[str, str | None]] = [{}]
        self.literal_scopes: list[dict[str, str | None]] = [{}]
        self.plugin_scopes: list[set[str]] = [set()]

    def visit(self, node: ast.AST) -> Any:
        if not isinstance(node, _CONDITIONAL):
            return super().visit(node)
        self._conditional += 1
        try:
            return super().visit(node)
        finally:
            self._conditional -= 1

    def _assign(self, name: str, alias: str | None, literal: str | None) -> None:
        if self._conditional:
            literal = None
            previous = self._lookup_alias(name)
            if any(
                value in _LOADERS or (value and value.startswith("<unknown-loader>."))
                for value in (alias, previous)
            ):
                alias = "<unknown-loader>"
            elif previous != alias:
                # Either path may bind an indirect callable. The call visitor
                # retains unknown invocations regardless of the variable name.
                alias = None
        self.alias_scopes[-1][name] = alias
        self.literal_scopes[-1][name] = literal

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self.generic_visit(node)
        self._bind_target(node.target, ast.Constant(None))

    def visit_comprehension(self, node: ast.comprehension) -> None:
        self._bind_target(node.target, ast.Constant(None))
        self.generic_visit(node)

    def visit_withitem(self, node: ast.withitem) -> None:
        self.visit(node.context_expr)
        if node.optional_vars is not None:
            self._bind_target(node.optional_vars, ast.Constant(None))
            self.visit(node.optional_vars)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name:
            self._assign(node.name, None, None)
        self.generic_visit(node)

    def _lookup_alias(self, name: str) -> str | None:
        for scope in reversed(self.alias_scopes):
            if name in scope:
                return scope[name]
        if name == "__import__":
            return "builtins.__import__"
        if name in {"getattr", "hasattr", "setattr", "eval", "exec"}:
            return f"builtins.{name}"
        return name

    def _lookup_literal(self, name: str) -> str | None:
        for scope in reversed(self.literal_scopes):
            if name in scope:
                return scope[name]
        return None

    def _literal(self, node: ast.AST | None) -> str | None:
        if isinstance(node, ast.Constant) and type(node.value) is str:
            return node.value
        if isinstance(node, ast.Name):
            return self._lookup_literal(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self._literal(node.left)
            right = self._literal(node.right)
            if left is not None and right is not None:
                return left + right
        if isinstance(node, ast.JoinedStr):
            parts: list[str] = []
            for value in node.values:
                if not isinstance(value, ast.Constant) or type(value.value) is not str:
                    return None
                parts.append(value.value)
            return "".join(parts)
        return None

    def _resolve(self, node: ast.AST | None) -> str | None:
        if isinstance(node, ast.Name):
            return self._lookup_alias(node.id)
        if isinstance(node, ast.Attribute):
            base = self._resolve(node.value)
            return f"{base}.{node.attr}" if base else None
        if isinstance(node, ast.Call):
            target = self._resolve(node.func)
            if target in DYNAMIC_GETATTR_CALLS and len(node.args) >= 2:
                attribute = self._literal(node.args[1])
                receiver = self._resolve(node.args[0])
                if attribute and receiver:
                    return f"{receiver}.{attribute}"
            if target in DYNAMIC_GETATTR_CALLS and len(node.args) >= 2:
                if self._resolve(node.args[0]) in {"builtins", "__builtins__"}:
                    attribute = self._literal(node.args[1])
                    if attribute == "__import__":
                        return "builtins.__import__"
            if target in IMPORT_CALLS and node.args:
                imported = self._literal(node.args[0])
                if imported:
                    return imported
        return None

    def _bind_name(self, name: str, value: ast.AST) -> None:
        alias = self._resolve(value)
        literal = self._literal(value)
        if alias is None and _LOADER_NAME_RE.search(name):
            alias = "<unknown-loader>"
        self._assign(name, alias, literal)
        if (
            isinstance(value, ast.Call) and self._is_plugin_discovery(self._resolve(value.func))
        ) or (isinstance(value, ast.Name) and self._is_plugin_value(value.id)):
            self.plugin_scopes[-1].add(name)
        elif not self._conditional:
            self.plugin_scopes[-1].discard(name)

    def _bind_target(self, target: ast.AST, value: ast.AST) -> None:
        if isinstance(target, ast.Name):
            self._bind_name(target.id, value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._bind_target(element, ast.Constant(None))
        elif isinstance(target, ast.Starred):
            self._bind_target(target.value, ast.Constant(None))

    def _is_plugin_value(self, name: str) -> bool:
        return any(name in scope for scope in reversed(self.plugin_scopes))

    @staticmethod
    def _is_plugin_discovery(target: str | None) -> bool:
        return target in PLUGIN_DISCOVERY_CALLS or bool(
            target and target.endswith("entry_points.select")
        )
