"""Source Analysis responsibilities for the Fabric baseline inventory."""

from __future__ import annotations

import ast
import tomllib
from collections.abc import Sequence  # noqa: F401
from pathlib import Path
from typing import Any

from tools.lib.fs import (
    measured_is_file,
    measured_read_text,
)
from tools.lib.imports import resolve_polisyos_source_module_file
from tools.quality.validation.fabric_best_in_class_common import _path_exists


def _parse_ast(path: Path) -> ast.Module | None:
    if not _path_exists(path):
        return None
    try:
        return ast.parse(measured_read_text(path, encoding="utf-8"), filename=str(path))
    except SyntaxError:
        return None


def _string_list_assignment(path: Path, name: str) -> list[str]:
    tree = _parse_ast(path)
    if tree is None:
        return []

    def _matches(target: ast.AST) -> bool:
        return isinstance(target, ast.Name) and target.id == name

    for node in tree.body:
        value: ast.AST | None = None
        is_named_assign = isinstance(node, ast.Assign) and any(
            _matches(target) for target in node.targets
        )
        is_named_annotated_assign = isinstance(node, ast.AnnAssign) and _matches(node.target)
        if is_named_assign or is_named_annotated_assign:
            value = node.value
        if isinstance(value, (ast.List, ast.Tuple)):
            return [
                item.value
                for item in value.elts
                if isinstance(item, ast.Constant) and isinstance(item.value, str)
            ]
    return []


def _assigned_target_names(target: ast.AST) -> set[str]:
    """Return names bound by a simple assignment target."""
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*(_assigned_target_names(item) for item in target.elts))
    if isinstance(target, ast.Starred):
        return _assigned_target_names(target.value)
    return set()


def _literal_string_list(tree: ast.Module | None, name: str) -> tuple[list[str], bool, str]:
    """Return literal members, completeness, and a bounded reason when unresolved."""
    if tree is None:
        return [], False, "dynamic_or_non_string_public_export_list"
    assignments: list[ast.AST] = []
    target_node_ids: set[int] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            node_targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            node_targets = [node.target]
        else:
            continue
        matching_targets = [
            target for target in node_targets if name in _assigned_target_names(target)
        ]
        if matching_targets:
            assignments.append(node)
            target_node_ids.update(
                id(target)
                for matching_target in matching_targets
                for target in ast.walk(matching_target)
                if isinstance(target, ast.Name)
                and target.id == name
                and isinstance(target.ctx, ast.Store)
            )
    if len(assignments) != 1:
        return [], False, "dynamic_or_non_string_public_export_list"

    assignment = assignments[0]
    targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
    if len(targets) != 1 or not isinstance(targets[0], ast.Name) or targets[0].id != name:
        return [], False, "aliased_or_multi_target_public_export_assignment"

    uses_are_closed = all(
        isinstance(node.ctx, ast.Store) and id(node) in target_node_ids
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == name
    )
    if not uses_are_closed:
        return [], False, "dynamic_or_non_string_public_export_list"

    for node in tree.body:
        value: ast.AST | None = None
        targets: Sequence[ast.AST] = ()
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = (node.target,)
            value = node.value
        if not any(name in _assigned_target_names(target) for target in targets):
            continue
        if not isinstance(value, (ast.List, ast.Tuple)):
            return [], False, "dynamic_or_non_string_public_export_list"
        members = [
            item.value
            for item in value.elts
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        ]
        complete = len(members) == len(value.elts)
        return members, complete, "" if complete else "dynamic_or_non_string_public_export_list"
    return [], False, "dynamic_or_non_string_public_export_list"


def _parse_ast_detail(path: Path) -> tuple[ast.Module | None, str | None]:
    if not _path_exists(path):
        return None, "file_missing"
    try:
        return ast.parse(measured_read_text(path, encoding="utf-8"), filename=str(path)), None
    except SyntaxError:
        return None, "syntax_error"
    except (OSError, UnicodeError) as error:
        return None, f"unreadable:{type(error).__name__}"


def _module_file(repo_root: Path, module_name: str) -> tuple[Path | None, str | None]:
    return resolve_polisyos_source_module_file(
        repo_root,
        module_name,
        is_file=measured_is_file,
    )


def _module_source_locator(repo_root: Path, module_name: str) -> Path:
    """Return the resolved module file or its conventional source locator.

    Callers that use the path as evidence must separately require a successful
    ``_module_file`` resolution; this fallback is for stable report locations.
    """
    module_path, _ = _module_file(repo_root, module_name)
    if module_path is not None:
        return module_path
    return (repo_root / "src").joinpath(*module_name.split(".")).with_suffix(".py")


def _import_bindings(
    tree: ast.Module, module_name: str, module_path: Path
) -> dict[str, tuple[str, str]]:
    """Map top-level import aliases to their statically named targets."""
    bindings: dict[str, tuple[str, str]] = {}
    is_package = module_path.name == "__init__.py"
    package = module_name if is_package else module_name.rpartition(".")[0]
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            if node.level:
                package_parts = package.split(".")
                keep = max(0, len(package_parts) - node.level + 1)
                target_parts = package_parts[:keep]
                if node.module:
                    target_parts.extend(node.module.split("."))
                target_module = ".".join(target_parts)
            else:
                target_module = node.module or ""
            for alias in node.names:
                if alias.name == "*":
                    continue
                bindings[alias.asname or alias.name] = (
                    "symbol",
                    f"{target_module}.{alias.name}" if target_module else alias.name,
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local_name = alias.asname or alias.name.split(".", 1)[0]
                bindings[local_name] = ("module", alias.name)
    return bindings


class _ModuleBindingVisitor(ast.NodeVisitor):
    """Collect statically visible module-scope bindings without executing source."""

    def __init__(self, symbol_name: str) -> None:
        self.symbol_name = symbol_name
        self.bindings: list[str] = []
        self.has_star_import = False

    def _record(self, name: str, kind: str) -> None:
        if name == self.symbol_name:
            self.bindings.append(kind)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self._record(node.id, "assignment")

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._record(alias.asname or alias.name.split(".", 1)[0], "import")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name == "*":
                self.has_star_import = True
            else:
                self._record(alias.asname or alias.name, "import")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._record(node.name, "class")
        for expression in (*node.decorator_list, *node.bases):
            self.visit(expression)
        for keyword in node.keywords:
            self.visit(keyword.value)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._record(node.name, "function")
        for expression in (*node.decorator_list, *node.args.defaults, *node.args.kw_defaults):
            if expression is not None:
                self.visit(expression)
        for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if argument.annotation is not None:
                self.visit(argument.annotation)
        if node.args.vararg and node.args.vararg.annotation is not None:
            self.visit(node.args.vararg.annotation)
        if node.args.kwarg and node.args.kwarg.annotation is not None:
            self.visit(node.args.kwarg.annotation)
        if node.returns is not None:
            self.visit(node.returns)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for expression in (*node.args.defaults, *node.args.kw_defaults):
            if expression is not None:
                self.visit(expression)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name is not None:
            self._record(node.name, "assignment")
        if node.type is not None:
            self.visit(node.type)
        for statement in node.body:
            self.visit(statement)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name is not None:
            self._record(node.name, "assignment")
        if node.pattern is not None:
            self.visit(node.pattern)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name is not None:
            self._record(node.name, "assignment")

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest is not None:
            self._record(node.rest, "assignment")
        self.generic_visit(node)

    def visit_comprehension(self, node: ast.comprehension) -> None:
        # Comprehension targets have their own scope; walrus expressions in
        # the iterables/filters still execute in the containing module scope.
        self.visit(node.iter)
        for expression in node.ifs:
            self.visit(expression)


def _resolve_class_symbol(
    repo_root: Path,
    module_name: str,
    symbol_name: str,
    module_cache: dict[str, tuple[Path | None, ast.Module | None, str | None]],
    seen: frozenset[tuple[str, str]] = frozenset(),
) -> tuple[str, Path | None, ast.Module | None, ast.ClassDef | None, str | None]:
    """Resolve an exported symbol through literal Python imports without importing code."""
    key = (module_name, symbol_name)
    if key in seen:
        return "unknown", None, None, None, "import_cycle"
    module = module_cache.get(module_name)
    if module is None:
        module_path, path_error = _module_file(repo_root, module_name)
        if module_path is None or path_error is not None:
            module = (None, None, path_error or "module_unresolved")
        else:
            tree, parse_error = _parse_ast_detail(module_path)
            module = (module_path, tree, parse_error)
        module_cache[module_name] = module
    module_path, tree, module_error = module
    if module_error == "module_missing":
        return "unknown", None, None, None, module_error
    if module_error or module_path is None or tree is None:
        return "unknown", module_path, tree, None, module_error or "module_unreadable"

    binding_visitor = _ModuleBindingVisitor(symbol_name)
    binding_visitor.visit(tree)
    if binding_visitor.has_star_import:
        return "unknown", module_path, tree, None, "star_import_may_bind_symbol"
    if len(binding_visitor.bindings) > 1:
        return "unknown", module_path, tree, None, "symbol_rebound_in_module"

    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == symbol_name:
            return "class", module_path, tree, node, None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == symbol_name:
            return "function", module_path, tree, None, None
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            if any(isinstance(target, ast.Name) and target.id == symbol_name for target in targets):
                return "unknown", module_path, tree, None, "assigned_symbol_alias_unresolved"

    bindings = _import_bindings(tree, module_name, module_path)
    binding = bindings.get(symbol_name)
    if binding is None:
        return "unknown", module_path, tree, None, "symbol_unresolved"
    kind, target = binding
    if kind != "symbol" or "." not in target:
        return "unknown", module_path, tree, None, "module_alias_not_class_symbol"
    target_module, target_symbol = target.rsplit(".", 1)
    return _resolve_class_symbol(
        repo_root,
        target_module,
        target_symbol,
        module_cache,
        seen | {key},
    )


def _base_target(
    expression: ast.expr,
    *,
    module_name: str,
    module_path: Path,
    tree: ast.Module,
) -> tuple[str | None, str | None]:
    while isinstance(expression, ast.Subscript):
        expression = expression.value
    if isinstance(expression, ast.Name):
        name = expression.id
        bindings = _import_bindings(tree, module_name, module_path)
        binding = bindings.get(name)
        if binding is not None:
            kind, target = binding
            if kind == "symbol":
                return target, None
            return target, None
        if name in {"object", "Protocol"}:
            return f"builtins.{name}" if name == "object" else "typing.Protocol", None
        return None, f"base_name_unresolved:{name}"
    if isinstance(expression, ast.Attribute):
        parts: list[str] = []
        current: ast.expr = expression
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if not isinstance(current, ast.Name):
            return None, "dynamic_base_expression"
        parts.append(current.id)
        dotted = ".".join(reversed(parts))
        first, _, remainder = dotted.partition(".")
        binding = _import_bindings(tree, module_name, module_path).get(first)
        if binding is None:
            return None, f"base_attribute_unresolved:{dotted}"
        kind, target = binding
        if kind == "module":
            return f"{target}.{remainder}" if remainder else target, None
        return f"{target}.{remainder}" if remainder else target, None
    return None, "dynamic_base_expression"


def _declared_class_slots(class_node: ast.ClassDef) -> set[str]:
    declared: set[str] = set()
    for node in class_node.body:
        if isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.value is not None:
                declared.add(node.target.id)
        elif isinstance(node, ast.Assign):
            declared.update(target.id for target in node.targets if isinstance(target, ast.Name))
    return declared


def _base_connector_ancestry(
    repo_root: Path,
    module_name: str,
    module_path: Path,
    tree: ast.Module,
    class_node: ast.ClassDef,
    *,
    base_connector: str,
    module_cache: dict[str, tuple[Path | None, ast.Module | None, str | None]],
    seen: frozenset[str] = frozenset(),
) -> tuple[bool, list[str]]:
    class_fqn = f"{module_name}.{class_node.name}"
    if class_fqn in seen:
        return False, [f"inheritance_cycle:{class_fqn}"]
    unresolved: list[str] = []
    for expression in class_node.bases:
        target, target_error = _base_target(
            expression,
            module_name=module_name,
            module_path=module_path,
            tree=tree,
        )
        if target_error:
            unresolved.append(target_error)
            continue
        if target == base_connector:
            return True, unresolved
        if target is None or target in {"builtins.object", "typing.Protocol", "typing.Generic"}:
            continue
        if target.startswith("typing.") or target.startswith("typing_extensions."):
            continue
        if not target.startswith("polisyos."):
            unresolved.append(f"external_base_not_inspected:{target}")
            continue
        base_module, _, base_symbol = target.rpartition(".")
        kind, base_path, base_tree, base_node, resolve_error = _resolve_class_symbol(
            repo_root,
            base_module,
            base_symbol,
            module_cache,
        )
        if (
            resolve_error
            or kind != "class"
            or base_path is None
            or base_tree is None
            or base_node is None
        ):
            unresolved.append(f"base_class_unresolved:{target}:{resolve_error or kind}")
            continue
        inherited, inherited_unresolved = _base_connector_ancestry(
            repo_root,
            base_module,
            base_path,
            base_tree,
            base_node,
            base_connector=base_connector,
            module_cache=module_cache,
            seen=seen | {class_fqn},
        )
        if inherited:
            return True, unresolved + inherited_unresolved
        unresolved.extend(inherited_unresolved)
    return False, unresolved


def _source_connector_exports(
    repo_root: Path,
    source_init: Path,
) -> tuple[list[str], dict[str, Any]]:
    """Resolve literal public exports to statically declared BaseConnector classes."""
    source_module = "polisyos.fabric.connectors.sources"
    base_module = "polisyos.fabric.connectors.base"
    module_cache: dict[str, tuple[Path | None, ast.Module | None, str | None]] = {}
    unresolved: list[dict[str, str]] = []
    source_tree, source_error = _parse_ast_detail(source_init)
    exports, literal_exports_complete, literal_exports_error = _literal_string_list(
        source_tree, "__all__"
    )
    if source_error:
        unresolved.append({"export": "__all__", "reason": source_error})
    elif not literal_exports_complete:
        unresolved.append({"export": "__all__", "reason": literal_exports_error})
    if len(set(exports)) != len(exports):
        unresolved.append({"export": "__all__", "reason": "duplicate_public_export_name"})

    base_path, base_path_error = _module_file(repo_root, base_module)
    base_tree: ast.Module | None = None
    if base_path is not None:
        base_tree, base_parse_error = _parse_ast_detail(base_path)
        base_path_error = base_parse_error
    interface_slots: set[str] = set()
    base_connector_name = ""
    interface_found = False
    if base_tree is not None and base_path is not None:
        for node in base_tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "SourceConnector":
                interface_found = True
                interface_slots = {
                    item.target.id
                    for item in node.body
                    if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
                }
            elif isinstance(node, ast.ClassDef) and node.name == "BaseConnector":
                base_connector_name = node.name
    if base_path_error or not interface_found or not interface_slots or not base_connector_name:
        unresolved.append(
            {
                "export": "SourceConnector/BaseConnector interface",
                "reason": base_path_error or "canonical_connector_interface_unresolved",
            }
        )

    concrete: set[str] = set()
    excluded: list[dict[str, str]] = []
    for export in exports:
        kind, module_path, tree, class_node, resolve_error = _resolve_class_symbol(
            repo_root,
            source_module,
            export,
            module_cache,
        )
        if resolve_error:
            unresolved.append({"export": export, "reason": resolve_error})
            continue
        if kind != "class" or module_path is None or tree is None or class_node is None:
            excluded.append(
                {
                    "export": export,
                    "reason": f"resolved_symbol_is_{kind}",
                }
            )
            continue
        resolved_module = next(
            (
                module_name
                for module_name, cached in module_cache.items()
                if cached[0] == module_path and cached[1] is tree
            ),
            source_module,
        )
        is_connector, base_errors = _base_connector_ancestry(
            repo_root,
            resolved_module,
            module_path,
            tree,
            class_node,
            base_connector=f"{base_module}.{base_connector_name}",
            module_cache=module_cache,
        )
        if base_errors:
            unresolved.extend({"export": export, "reason": error} for error in base_errors)
        if not is_connector:
            if base_errors:
                continue
            excluded.append(
                {
                    "export": export,
                    "reason": "class_not_descendant_of_canonical_BaseConnector",
                }
            )
            continue
        missing_slots = sorted(interface_slots - _declared_class_slots(class_node))
        if missing_slots:
            excluded.append(
                {
                    "export": export,
                    "reason": "missing_declared_SourceConnector_slots:" + ",".join(missing_slots),
                }
            )
        else:
            concrete.add(export)

    unresolved = sorted(unresolved, key=lambda item: (item["export"], item["reason"]))
    excluded = sorted(excluded, key=lambda item: (item["export"], item["reason"]))
    complete = literal_exports_complete and not unresolved
    return sorted(exports), {
        "declared_exports": sorted(exports),
        "concrete_connector_count": len(concrete),
        "concrete_connectors": sorted(concrete),
        "excluded_exports": excluded,
        "inventory_complete": complete,
        "unresolved_exports": unresolved,
        "selection": "literal sources.__all__ entries resolving to classes that inherit the canonical BaseConnector and declare SourceConnector identity slots",
    }


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _source_profile_ids(path: Path) -> list[str]:
    tree = _parse_ast(path)
    if tree is None:
        return []
    profile_ids: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _call_name(node.func) != "SourceProfile":
            continue
        for keyword in node.keywords:
            if keyword.arg == "profile_id" and isinstance(keyword.value, ast.Constant):
                if isinstance(keyword.value.value, str):
                    profile_ids.append(keyword.value.value)
                    break
    return sorted(profile_ids)


def _fabric_connector_entrypoints(path: Path) -> dict[str, str]:
    if not _path_exists(path):
        return {}
    try:
        payload = tomllib.loads(measured_read_text(path, encoding="utf-8"))
    except tomllib.TOMLDecodeError:
        return {}
    project = payload.get("project", {})
    if not isinstance(project, dict):
        return {}
    entry_points = project.get("entry-points", {})
    if not isinstance(entry_points, dict):
        return {}
    raw = entry_points.get("polisyos.fabric_connectors", {})
    if not isinstance(raw, dict):
        return {}
    return {str(key): str(value) for key, value in sorted(raw.items())}
