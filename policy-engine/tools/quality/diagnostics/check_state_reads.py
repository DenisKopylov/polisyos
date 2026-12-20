#!/usr/bin/env python3
from __future__ import annotations

import ast
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

from tools.lib.fs import (
    FileReadMeasurement,
    measure_file_reads,
    measured_is_dir,
    measured_is_file,
    measured_read_text,
)
from tools.lib.imports import repo_root_from

REPO_ROOT = repo_root_from(__file__)
SRC_ROOT = REPO_ROOT / "src"

_STATE_BUCKETS = {"inputs", "artifacts_index", "reports_index", "params", "budgets"}
_SKIP_FILES = {"__init__.py", "errors.py", "state_keys.py"}
_NODE_SPEC_CONSTRUCTORS = {"NodeSpec", "InputAwareNodeSpec", "OutputAwareNodeSpec"}


@dataclass(frozen=True)
class NodeFileSelection:
    roots: tuple[Path, ...]
    denominator: tuple[Path, ...]
    selected: tuple[Path, ...]
    excluded: tuple[Path, ...]
    absent_roots: tuple[Path, ...]
    unresolved: tuple[str, ...]


@dataclass(frozen=True)
class ReadCheckResult:
    verdict: str
    findings: tuple[str, ...]
    unresolved: tuple[str, ...]
    contract_files: tuple[Path, ...] = ()


class _RecognizedStateReadVisitor(ast.NodeVisitor):
    """Collect direct state reads in execute bodies and local aliases."""

    def __init__(
        self,
        tree: ast.Module,
        source_path: Path,
        resolver: _StaticReadPathResolver,
        *,
        aliases: dict[str, str] | None = None,
        state_aliases: set[str] | None = None,
        literal_bindings: dict[str, str] | None = None,
        dynamic_names: set[str] | None = None,
    ) -> None:
        self.tree = tree
        self.source_path = source_path
        self.resolver = resolver
        self.aliases = dict(aliases or {})
        self.state_aliases = set({"state"} if state_aliases is None else state_aliases)
        self.literal_bindings = dict(literal_bindings or {})
        self.dynamic_names = set(dynamic_names or ())
        self.exact: set[str] = set()
        self.prefix: set[str] = set()

    def _string_value(self, expression: ast.AST) -> str | None:
        if isinstance(expression, ast.Name):
            if expression.id in self.literal_bindings:
                return self.literal_bindings[expression.id]
            if expression.id in self.dynamic_names:
                return None
        return self.resolver.string_value(
            expression,
            self.tree,
            self.source_path,
            bindings=self.literal_bindings,
        )

    def _state_access(self, expression: ast.AST) -> tuple[str, str] | None:
        if (
            isinstance(expression, ast.Attribute)
            and isinstance(expression.value, ast.Name)
            and expression.value.id in self.state_aliases
        ):
            if expression.attr == "run_id":
                return "run_id", "exact"
            if expression.attr in _STATE_BUCKETS:
                return expression.attr, "container"
        if isinstance(expression, ast.Name) and expression.id in self.aliases:
            return self.aliases[expression.id], "container"
        if isinstance(expression, ast.Subscript):
            base = self._state_path(expression.value)
            if base is None:
                return None
            key = self._string_value(expression.slice)
            return (f"{base}.{key}", "exact") if key is not None else (base, "prefix")
        if (
            isinstance(expression, ast.Call)
            and isinstance(expression.func, ast.Attribute)
            and expression.func.attr == "get"
        ):
            base = self._state_path(expression.func.value)
            if base is None:
                return None
            key = self._string_value(expression.args[0]) if expression.args else None
            return (f"{base}.{key}", "exact") if key is not None else (base, "prefix")
        if (
            isinstance(expression, ast.Call)
            and isinstance(expression.func, ast.Name)
            and expression.func.id == "dict"
            and len(expression.args) == 1
            and not expression.keywords
        ):
            base = self._state_path(expression.args[0])
            if base is not None:
                return base, "container"
        return None

    def _state_path(self, expression: ast.AST) -> str | None:
        access = self._state_access(expression)
        return access[0] if access is not None else None

    def _record_access(self, path: str, kind: str) -> None:
        if kind == "exact":
            self.exact.add(path)
        else:
            self.prefix.add(path)

    def _bind_assignment_aliases(self, node: ast.Assign | ast.AnnAssign) -> bool:
        value = node.value
        if value is None:
            return False
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        simple_targets = [target for target in targets if isinstance(target, ast.Name)]
        if isinstance(value, ast.Name) and value.id in self.state_aliases:
            for target in simple_targets:
                self.aliases.pop(target.id, None)
                self.literal_bindings.pop(target.id, None)
                self.dynamic_names.discard(target.id)
                self.state_aliases.add(target.id)
            return bool(simple_targets)

        access = self._state_access(value)
        if access is None:
            literal = self._string_value(value)
            if literal is not None:
                for target in simple_targets:
                    self.aliases.pop(target.id, None)
                    self.state_aliases.discard(target.id)
                    self.dynamic_names.discard(target.id)
                    self.literal_bindings[target.id] = literal
                return bool(simple_targets)
            for target in simple_targets:
                self.aliases.pop(target.id, None)
                self.literal_bindings.pop(target.id, None)
                self.state_aliases.discard(target.id)
                self.dynamic_names.add(target.id)
            return False

        path, kind = access
        if kind in {"exact", "prefix"}:
            self._record_access(path, kind)
        for target in simple_targets:
            self.literal_bindings.pop(target.id, None)
            self.state_aliases.discard(target.id)
            if kind == "container":
                self.aliases[target.id] = path
                self.dynamic_names.discard(target.id)
            else:
                self.aliases.pop(target.id, None)
                self.dynamic_names.add(target.id)
        if isinstance(value, ast.Call) and value.args:
            whole_container_copy = (
                isinstance(value.func, ast.Name)
                and value.func.id == "dict"
                and len(value.args) == 1
                and not value.keywords
                and self._state_access(value.args[0]) == (path, "container")
            )
            if not whole_container_copy:
                for argument in value.args:
                    self.visit(argument)
        elif isinstance(value, ast.Subscript):
            self.visit(value.slice)
        return bool(simple_targets)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.value, ast.Name) and node.value.id in self.state_aliases:
            if node.attr == "run_id":
                self.exact.add("run_id")
            elif node.attr in _STATE_BUCKETS:
                self.prefix.add(node.attr)
        elif isinstance(node.value, ast.Name) and node.value.id in self.aliases:
            self.prefix.add(self.aliases[node.value.id])
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in self.aliases:
            self.prefix.add(self.aliases[node.id])

    def visit_Assign(self, node: ast.Assign) -> None:
        if self._bind_assignment_aliases(node):
            return
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if self._bind_assignment_aliases(node):
            return
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            base = self._state_path(node.func.value)
            if base is not None:
                key = self._string_value(node.args[0]) if node.args else None
                if key is None:
                    self.prefix.add(base)
                else:
                    self.exact.add(f"{base}.{key}")
                for argument in node.args:
                    self.visit(argument)
                for keyword in node.keywords:
                    self.visit(keyword.value)
                return
        if isinstance(node.func, ast.Attribute) and node.func.attr in {
            "items",
            "keys",
            "values",
            "copy",
        }:
            base = self._state_path(node.func.value)
            if base is not None:
                self.prefix.add(base)
                for argument in node.args:
                    self.visit(argument)
                return
        if isinstance(node.func, ast.Name) and node.func.id == "dict" and len(node.args) == 1:
            base = self._state_path(node.args[0])
            if base is not None:
                self.prefix.add(base)
                return
        if isinstance(node.func, ast.Name) and node.func.id in {"isinstance", "issubclass"}:
            for index, argument in enumerate(node.args):
                if index == 0:
                    access = self._state_access(argument)
                    if access is not None:
                        if access[1] != "container":
                            self._record_access(*access)
                        continue
                self.visit(argument)
            for keyword in node.keywords:
                self.visit(keyword.value)
            return
        if isinstance(node.func, ast.Name) and node.func.id == "branch_state":
            for argument in node.args[1:]:
                self.visit(argument)
            for keyword in node.keywords:
                if keyword.arg != "state":
                    self.visit(keyword.value)
            return
        if (
            isinstance(node.func, ast.Name)
            and node.func.id in {"id", "type"}
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in self.state_aliases
        ):
            return
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        if (
            len(node.ops) == 1
            and isinstance(node.ops[0], (ast.Is, ast.IsNot))
            and len(node.comparators) == 1
        ):
            left_access = self._state_access(node.left)
            right = node.comparators[0]
            right_access = self._state_access(right)
            if (
                left_access is not None
                and left_access[1] == "container"
                and isinstance(right, ast.Constant)
                and right.value is None
            ) or (
                right_access is not None
                and right_access[1] == "container"
                and isinstance(node.left, ast.Constant)
                and node.left.value is None
            ):
                return
        if (
            len(node.ops) == 1
            and isinstance(node.ops[0], (ast.In, ast.NotIn))
            and len(node.comparators) == 1
        ):
            base = self._state_path(node.comparators[0])
            if base is not None:
                key = self._string_value(node.left)
                if key is None:
                    self.prefix.add(base)
                else:
                    self.exact.add(f"{base}.{key}")
                self.visit(node.left)
                return
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        access = self._state_access(node)
        if access is not None:
            self._record_access(*access)
            self.visit(node.slice)
            return
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        if isinstance(node.target, ast.Name):
            values = self.resolver.literal_values(
                node.iter,
                self.tree,
                self.source_path,
                bindings=self.literal_bindings,
            )
            if values is not None:
                prior_literal = self.literal_bindings.get(node.target.id)
                was_dynamic = node.target.id in self.dynamic_names
                for value in values:
                    self.literal_bindings[node.target.id] = value
                    self.dynamic_names.discard(node.target.id)
                    for statement in node.body:
                        self.visit(statement)
                if prior_literal is None:
                    self.literal_bindings.pop(node.target.id, None)
                else:
                    self.literal_bindings[node.target.id] = prior_literal
                if was_dynamic:
                    self.dynamic_names.add(node.target.id)
                for statement in node.orelse:
                    self.visit(statement)
                return
            self.literal_bindings.pop(node.target.id, None)
            self.dynamic_names.add(node.target.id)
        access = self._state_access(node.iter)
        if access is not None:
            self._record_access(*access)
        else:
            self.visit(node.iter)
        for statement in node.body:
            self.visit(statement)
        for statement in node.orelse:
            self.visit(statement)


def _extract_execute_requirements(
    tree: ast.Module, source_path: Path, resolver: _StaticReadPathResolver
) -> tuple[set[str], set[str]]:
    exact: set[str] = set()
    prefix: set[str] = set()
    for parsed in ast.walk(tree):
        if isinstance(parsed, (ast.FunctionDef, ast.AsyncFunctionDef)) and parsed.name == "execute":
            dynamic_names = {
                argument.arg
                for argument in [
                    *parsed.args.posonlyargs,
                    *parsed.args.args,
                    *parsed.args.kwonlyargs,
                ]
            }
            if parsed.args.vararg is not None:
                dynamic_names.add(parsed.args.vararg.arg)
            if parsed.args.kwarg is not None:
                dynamic_names.add(parsed.args.kwarg.arg)
            visitor = _RecognizedStateReadVisitor(
                tree,
                source_path,
                resolver,
                dynamic_names=dynamic_names,
            )
            visitor.visit(parsed)
            exact.update(visitor.exact)
            prefix.update(visitor.prefix)
    return exact, prefix


class _StaticReadPathResolver:
    """Resolve literal state-read declarations without importing product modules."""

    def __init__(self, source_root: Path, measurement: FileReadMeasurement) -> None:
        self.source_root = source_root.resolve()
        self.measurement = measurement
        self._trees: dict[Path, ast.Module | None] = {}
        self.unresolved: list[str] = []

    def read_tree(self, path: Path) -> ast.Module | None:
        key = path.resolve()
        if key in self._trees:
            return self._trees[key]
        try:
            if not measured_is_file(path):
                self.unresolved.append(f"static declaration source is absent: {path}")
                self._trees[key] = None
                return None
            source = measured_read_text(path, encoding="utf-8")
        except (OSError, UnicodeError) as error:
            self.unresolved.append(
                f"static declaration source is unreadable: {path} ({type(error).__name__})"
            )
            self._trees[key] = None
            return None
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as error:
            self.unresolved.append(
                f"static declaration source is invalid Python: {path}:{error.lineno}"
            )
            self._trees[key] = None
            return None
        self._trees[key] = tree
        return tree

    def string_value(
        self,
        expression: ast.AST,
        tree: ast.Module,
        source_path: Path,
        *,
        bindings: dict[str, str] | None = None,
        seen: frozenset[tuple[Path, str]] = frozenset(),
    ) -> str | None:
        if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
            return expression.value
        if isinstance(expression, ast.Name):
            if bindings is not None and expression.id in bindings:
                return bindings[expression.id]
            key = (source_path.resolve(), expression.id)
            if key in seen:
                return None
            next_seen = seen | {key}
            assigned = _assigned_expression(tree, expression.id)
            if assigned is not None:
                return self.string_value(
                    assigned, tree, source_path, bindings=bindings, seen=next_seen
                )
            imported = _imported_symbol(tree, expression.id)
            if imported is None:
                return None
            import_node, imported_name = imported
            module_path = self._import_source_path(import_node, source_path)
            if module_path is None:
                self.unresolved.append(
                    f"state_reads import cannot be resolved inside the source root: "
                    f"{source_path}:{expression.id}"
                )
                return None
            imported_tree = self.read_tree(module_path)
            if imported_tree is None:
                return None
            return self.string_value(
                ast.Name(id=imported_name, ctx=ast.Load()),
                imported_tree,
                module_path,
                bindings=bindings,
                seen=next_seen,
            )
        if isinstance(expression, ast.JoinedStr):
            pieces: list[str] = []
            for part in expression.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    pieces.append(part.value)
                elif (
                    isinstance(part, ast.FormattedValue)
                    and part.conversion == -1
                    and part.format_spec is None
                ):
                    value = self.string_value(
                        part.value,
                        tree,
                        source_path,
                        bindings=bindings,
                        seen=seen,
                    )
                    if value is None:
                        return None
                    pieces.append(value)
                else:
                    return None
            return "".join(pieces)
        if isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.Add):
            left = self.string_value(
                expression.left, tree, source_path, bindings=bindings, seen=seen
            )
            right = self.string_value(
                expression.right, tree, source_path, bindings=bindings, seen=seen
            )
            if left is not None and right is not None:
                return left + right
            return None
        if (
            isinstance(expression, ast.Call)
            and isinstance(expression.func, ast.Attribute)
            and expression.func.attr == "replace"
            and len(expression.args) == 2
            and not expression.keywords
        ):
            base = self.string_value(
                expression.func.value, tree, source_path, bindings=bindings, seen=seen
            )
            old = self.string_value(
                expression.args[0], tree, source_path, bindings=bindings, seen=seen
            )
            new = self.string_value(
                expression.args[1], tree, source_path, bindings=bindings, seen=seen
            )
            if base is not None and old is not None and new is not None:
                return base.replace(old, new)
            return None

        return None

    def literal_values(
        self,
        expression: ast.AST,
        tree: ast.Module,
        source_path: Path,
        *,
        bindings: dict[str, str] | None = None,
        seen: frozenset[tuple[Path, str]] = frozenset(),
    ) -> list[str] | None:
        if isinstance(expression, (ast.List, ast.Tuple)):
            values: list[str] = []
            for entry in expression.elts:
                value = self.string_value(
                    entry.value if isinstance(entry, ast.Starred) else entry,
                    tree,
                    source_path,
                    bindings=bindings,
                )
                if value is None:
                    return None
                values.append(value)
            return values
        if not isinstance(expression, ast.Name):
            return None
        if bindings is not None and expression.id in bindings:
            return [bindings[expression.id]]
        key = (source_path.resolve(), expression.id)
        if key in seen:
            return None
        assigned = _assigned_expression(tree, expression.id)
        if assigned is not None:
            return self.literal_values(
                assigned, tree, source_path, bindings=bindings, seen=seen | {key}
            )
        imported = _imported_symbol(tree, expression.id)
        if imported is None:
            return None
        import_node, imported_name = imported
        module_path = self._import_source_path(import_node, source_path)
        imported_tree = self.read_tree(module_path) if module_path is not None else None
        if imported_tree is None:
            return None
        return self.literal_values(
            ast.Name(id=imported_name, ctx=ast.Load()),
            imported_tree,
            module_path,
            bindings=bindings,
            seen=seen | {key},
        )

    def paths_for(
        self,
        expression: ast.AST,
        tree: ast.Module,
        source_path: Path,
        *,
        seen: frozenset[tuple[Path, str]] = frozenset(),
    ) -> list[str]:
        if isinstance(expression, (ast.Constant, ast.JoinedStr)):
            path = self.string_value(expression, tree, source_path, seen=seen)
            if path is not None:
                return [path]
        if isinstance(expression, (ast.List, ast.Tuple)):
            paths: list[str] = []
            for entry in expression.elts:
                item = entry.value if isinstance(entry, ast.Starred) else entry
                if isinstance(item, ast.GeneratorExp):
                    paths.extend(self._generator_paths(item, tree, source_path, seen=seen))
                    continue
                if isinstance(item, ast.Name):
                    paths.extend(self._name_paths(item.id, tree, source_path, seen=seen))
                else:
                    literal_path = self.string_value(item, tree, source_path, seen=seen)
                    if literal_path is not None:
                        paths.append(literal_path)
                        continue
                    self.unresolved.append(
                        f"unsupported state_reads expression in {source_path}: {ast.unparse(item)}"
                    )
            return paths
        if (
            isinstance(expression, ast.Call)
            and isinstance(expression.func, ast.Name)
            and expression.func.id in {"list", "tuple"}
            and len(expression.args) == 1
            and not expression.keywords
        ):
            return self.paths_for(expression.args[0], tree, source_path, seen=seen)
        if isinstance(expression, ast.Name):
            return self._name_paths(expression.id, tree, source_path, seen=seen)
        if isinstance(expression, ast.GeneratorExp):
            return self._generator_paths(expression, tree, source_path, seen=seen)
        self.unresolved.append(
            f"unsupported state_reads expression in {source_path}: {ast.unparse(expression)}"
        )
        return []

    def _generator_paths(
        self,
        expression: ast.GeneratorExp,
        tree: ast.Module,
        source_path: Path,
        *,
        seen: frozenset[tuple[Path, str]],
    ) -> list[str]:
        if len(expression.generators) != 1 or expression.generators[0].ifs:
            self.unresolved.append(
                f"unsupported state_reads generator in {source_path}: {ast.unparse(expression)}"
            )
            return []
        clause = expression.generators[0]
        if not isinstance(clause.target, ast.Name):
            self.unresolved.append(
                f"unsupported state_reads generator target in {source_path}: {ast.unparse(expression)}"
            )
            return []
        values = self.paths_for(clause.iter, tree, source_path, seen=seen)
        paths: list[str] = []
        for value in values:
            rendered = _render_static_string(expression.elt, {clause.target.id: value})
            if rendered is not None:
                paths.append(rendered)
                continue
            self.unresolved.append(
                f"unsupported state_reads generator result in {source_path}: {ast.unparse(expression.elt)}"
            )
        return paths

    def _name_paths(
        self,
        name: str,
        tree: ast.Module,
        source_path: Path,
        *,
        seen: frozenset[tuple[Path, str]],
    ) -> list[str]:
        key = (source_path.resolve(), name)
        if key in seen:
            self.unresolved.append(f"cyclic state_reads declaration name: {source_path}:{name}")
            return []
        next_seen = seen | {key}
        expression = _assigned_expression(tree, name)
        if expression is not None:
            literal_path = self.string_value(expression, tree, source_path, seen=next_seen)
            if literal_path is not None:
                return [literal_path]
            return self.paths_for(expression, tree, source_path, seen=next_seen)
        imported = _imported_symbol(tree, name)
        if imported is None:
            self.unresolved.append(
                f"state_reads name is not statically bound: {source_path}:{name}"
            )
            return []
        import_node, imported_name = imported
        module_path = self._import_source_path(import_node, source_path)
        if module_path is None:
            self.unresolved.append(
                f"state_reads import is outside the selected source root: {source_path}:{name}"
            )
            return []
        imported_tree = self.read_tree(module_path)
        if imported_tree is None:
            return []
        return self._name_paths(imported_name, imported_tree, module_path, seen=next_seen)

    def _import_source_path(self, node: ast.ImportFrom, current_path: Path) -> Path | None:
        module_parts = node.module.split(".") if node.module else []
        if node.level:
            try:
                relative = current_path.resolve().relative_to(self.source_root)
            except ValueError:
                return None
            current_parts = list(relative.with_suffix("").parts)
            package_parts = (
                current_parts if current_path.name == "__init__.py" else current_parts[:-1]
            )
            package_length = len(package_parts) - (node.level - 1)
            if package_length < 0:
                return None
            module_parts = package_parts[:package_length] + module_parts
        if not module_parts:
            return None
        module_base = self.source_root.joinpath(*module_parts)
        candidates = (module_base.with_suffix(".py"), module_base / "__init__.py")
        for candidate in candidates:
            try:
                if measured_is_file(candidate):
                    return candidate
            except OSError as error:
                self.unresolved.append(
                    f"state_reads import source is unreadable: {candidate} ({type(error).__name__})"
                )
                return None
        return None


def _render_static_string(expression: ast.AST, bindings: dict[str, str]) -> str | None:
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        return expression.value
    if isinstance(expression, ast.Name):
        return bindings.get(expression.id)
    if isinstance(expression, ast.JoinedStr):
        pieces: list[str] = []
        for part in expression.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                pieces.append(part.value)
            elif isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name):
                value = bindings.get(part.value.id)
                if value is None or part.format_spec is not None:
                    return None
                pieces.append(value)
            else:
                return None
        return "".join(pieces)
    return None


def _assigned_expression(tree: ast.Module, name: str) -> ast.expr | None:
    expression: ast.expr | None = None
    for statement in tree.body:
        if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
            continue
        targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        if any(isinstance(target, ast.Name) and target.id == name for target in targets):
            expression = statement.value
    return expression


def _imported_symbol(tree: ast.Module, name: str) -> tuple[ast.ImportFrom, str] | None:
    for statement in tree.body:
        if not isinstance(statement, ast.ImportFrom):
            continue
        for alias in statement.names:
            if (alias.asname or alias.name) == name:
                return statement, alias.name
    return None


def _extract_node_spec_state_read_declarations(
    tree: ast.Module,
    source_path: Path,
    resolver: _StaticReadPathResolver,
) -> tuple[set[str], set[str], list[str], bool]:
    exact: set[str] = set()
    prefix: set[str] = set()
    unresolved: list[str] = []
    has_spec = False
    for parsed in ast.walk(tree):
        if not isinstance(parsed, (ast.Assign, ast.AnnAssign)):
            continue
        targets = parsed.targets if isinstance(parsed, ast.Assign) else [parsed.target]
        spec_targets = [
            target
            for target in targets
            if isinstance(target, ast.Name)
            and target.id.startswith("_")
            and target.id.endswith("_SPEC")
        ]
        if not spec_targets:
            continue
        if not isinstance(parsed.value, ast.Call) or not isinstance(parsed.value.func, ast.Name):
            unresolved.append(f"unsupported node spec declaration in {source_path}")
            continue
        constructor = parsed.value.func.id
        if constructor not in _NODE_SPEC_CONSTRUCTORS:
            if constructor.endswith("NodeSpec"):
                unresolved.append(
                    f"unsupported node spec constructor in {source_path}: {constructor}"
                )
            continue
        has_spec = True
        state_reads = next(
            (keyword.value for keyword in parsed.value.keywords if keyword.arg == "state_reads"),
            None,
        )
        if state_reads is None:
            continue
        paths = resolver.paths_for(state_reads, tree, source_path)
        for path in paths:
            exact.add(path)
            prefix.add(path)
    return exact, prefix, unresolved, has_spec


def _covers_prefix(spec_exact: set[str], spec_prefix: set[str], path: str) -> bool:
    return path in spec_prefix


def _declares_exact_or_bucket_coverage(
    spec_exact: set[str], spec_prefix: set[str], path: str
) -> bool:
    if path in spec_exact:
        return True
    parts = path.split(".")
    return any(".".join(parts[:index]) in spec_prefix for index in range(1, len(parts)))


def _iter_node_files(
    source_root: Path = SRC_ROOT,
    measurement: FileReadMeasurement | None = None,
) -> NodeFileSelection:
    roots = (
        source_root / "polisyos" / "scientist" / "nodes" / "builtins",
        source_root / "polisyos" / "scientist" / "orchestration" / "engine" / "builtins",
    )
    denominator: list[Path] = []
    selected: list[Path] = []
    excluded: list[Path] = []
    absent_roots: list[Path] = []
    unresolved: list[str] = []

    for root in roots:
        try:
            present = measured_is_dir(root) if measurement is not None else root.is_dir()
        except OSError as error:
            unresolved.append(f"selector root is unreadable: {root} ({type(error).__name__})")
            continue
        if not present:
            absent_roots.append(root)
            unresolved.append(f"required selector root is absent: {root}")
            continue

        def onerror(error: OSError, fallback_root: Path = root) -> None:
            location = Path(error.filename) if error.filename else fallback_root
            unresolved.append(
                f"selector directory is unreadable: {location} ({type(error).__name__})"
            )
            if measurement is not None:
                measurement.record(
                    location,
                    "enumerate_python_sources",
                    status="unreadable",
                    error=type(error).__name__,
                )

        for directory, child_directories, filenames in os.walk(root, onerror=onerror):
            child_directories.sort()
            python_names = sorted(name for name in filenames if name.endswith(".py"))
            if measurement is not None:
                names = sorted([*child_directories, *filenames])
                digest = hashlib.sha256("\0".join(names).encode("utf-8")).hexdigest()
                measurement.record(
                    Path(directory),
                    "enumerate_python_sources",
                    status="read",
                    entry_count=len(names),
                    names_sha256=digest,
                )
            for name in python_names:
                path = Path(directory) / name
                denominator.append(path)
                if name in _SKIP_FILES:
                    excluded.append(path)
                else:
                    selected.append(path)

    return NodeFileSelection(
        roots=roots,
        denominator=tuple(sorted(denominator)),
        selected=tuple(sorted(selected)),
        excluded=tuple(sorted(excluded)),
        absent_roots=tuple(absent_roots),
        unresolved=tuple(unresolved),
    )


def _check_files(
    file_paths: tuple[Path, ...] | list[Path],
    *,
    source_root: Path,
    measurement: FileReadMeasurement,
) -> ReadCheckResult:
    findings: list[str] = []
    unresolved: list[str] = []
    contract_files: list[Path] = []
    resolver = _StaticReadPathResolver(source_root, measurement)
    for file_path in file_paths:
        try:
            if not measured_is_file(file_path):
                unresolved.append(f"selected source member is absent: {file_path}")
                continue
            source = measured_read_text(file_path, encoding="utf-8")
        except (OSError, UnicodeError) as error:
            unresolved.append(
                f"selected source member is unreadable: {file_path} ({type(error).__name__})"
            )
            continue
        try:
            tree = ast.parse(source, filename=str(file_path))
        except SyntaxError as error:
            unresolved.append(
                f"selected source member is invalid Python: {file_path}:{error.lineno}"
            )
            continue
        spec_exact, spec_prefix, declaration_unresolved, has_spec = (
            _extract_node_spec_state_read_declarations(tree, file_path, resolver)
        )
        unresolved.extend(declaration_unresolved)
        has_execute = any(
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "execute"
            for item in ast.walk(tree)
        )
        if not has_spec and not has_execute and not declaration_unresolved:
            continue
        contract_files.append(file_path)
        required_exact, required_prefix = _extract_execute_requirements(tree, file_path, resolver)
        for prefix in sorted(required_prefix):
            if not _covers_prefix(spec_exact, spec_prefix, prefix):
                findings.append(f"{file_path}: missing state_reads prefix '{prefix}'")
        for exact in sorted(required_exact):
            if not _declares_exact_or_bucket_coverage(spec_exact, spec_prefix, exact):
                findings.append(f"{file_path}: missing state_reads path '{exact}'")
    unresolved.extend(resolver.unresolved)
    deduplicated_unresolved = tuple(dict.fromkeys(unresolved))
    deduplicated_findings = tuple(dict.fromkeys(findings))
    if deduplicated_unresolved:
        verdict = "UNRUN"
    elif deduplicated_findings:
        verdict = "FAIL"
    else:
        verdict = "PASS"
    return ReadCheckResult(
        verdict,
        deduplicated_findings,
        deduplicated_unresolved,
        tuple(contract_files),
    )


def _relative_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def main() -> int:
    with measure_file_reads(REPO_ROOT) as measurement:
        selection = _iter_node_files(SRC_ROOT, measurement)
        if not selection.denominator:
            selection = NodeFileSelection(
                selection.roots,
                selection.denominator,
                selection.selected,
                selection.excluded,
                selection.absent_roots,
                (*selection.unresolved, "selector matched no Python source files"),
            )
        result = _check_files(
            selection.selected,
            source_root=SRC_ROOT,
            measurement=measurement,
        )
        unresolved = tuple(dict.fromkeys((*selection.unresolved, *result.unresolved)))
        verdict = "UNRUN" if unresolved else result.verdict
        for finding in result.findings:
            print(finding)
        for issue in unresolved:
            print(f"UNRUN: {issue}")
        message = {"PASS": "passed", "FAIL": "failed", "UNRUN": "unrun"}[verdict]
        print(f"state_reads contract check {message}")
        selector = {
            "roots": [_relative_path(path) for path in selection.roots],
            "enumerated_denominator": [_relative_path(path) for path in selection.denominator],
            "excluded_files": [_relative_path(path) for path in selection.excluded],
            "candidate_python_files": [_relative_path(path) for path in selection.selected],
            "state_read_contract_files": list(map(_relative_path, result.contract_files)),
        }
        measured = measurement.snapshot(complete_verdict=verdict != "UNRUN")
        measured["selectors"] = selector
        measured["unresolved_by_construction"] = [
            *measured["unresolved_by_construction"],
            "Selected files with execute bodies are checked; files without execute bodies are outside the direct-read predicate.",
            "State reads are inspected in execute bodies only; local and imported helper bodies are not traversed.",
            "branch_state is treated as a declared-write-path pass-through helper, not as a node read contract.",
            "Declarations use supported NodeSpec constructors and static source paths; unsupported syntax remains UNRUN.",
        ]
        receipt = {
            "verdict": verdict,
            "findings": list(result.findings),
            "unresolved": list(unresolved),
            "measurement": measured,
        }
        print(json.dumps(receipt, sort_keys=True, separators=(",", ":")))
        return {"PASS": 0, "FAIL": 1, "UNRUN": 2}[verdict]


if __name__ == "__main__":
    raise SystemExit(main())
