"""AST-derived public API surface snapshots for Phase 3A."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol


class SourceParser(Protocol):
    """Parse one selected source path, returning no tree for an unreadable source."""

    def __call__(self, path: Path) -> ast.Module | None: ...


class ModuleNameResolver(Protocol):
    """Resolve one source path to the module name used in the surface snapshot."""

    def __call__(self, path: Path) -> str: ...


class RelativePathLabeler(Protocol):
    """Produce stable repository-relative labels stored in the snapshot."""

    def __call__(self, path: Path) -> str: ...


class BaseNameResolver(Protocol):
    """Resolve statically named bases of one class expression."""

    def __call__(self, node: ast.expr) -> Iterable[str]: ...


class RuntimeRelativeImportResolver(Protocol):
    """Resolve one relative import using the caller's package rules."""

    def __call__(
        self,
        current_module: str,
        module: str | None,
        level: int,
        *,
        is_package: bool = False,
    ) -> str: ...


class LiteralStringResolver(Protocol):
    """Return a string only when the expression is a supported literal."""

    def __call__(self, node: ast.expr) -> str | None: ...


class _PublicSurfaceBindingVisitor(ast.NodeVisitor):
    """Find names rebound by one module-scope statement without entering callables."""

    def __init__(self) -> None:
        self.names: set[str] = set()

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

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.names.add(node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.names.add(node.name)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.names.add(node.name)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.names.add(node.name)
        for child in node.body:
            self.visit(child)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        return


def _public_surface_definition_record(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    *,
    name: str,
    module: str,
    line: int,
    base_names: BaseNameResolver,
) -> dict[str, Any]:
    if isinstance(node, ast.ClassDef):
        bases = (
            sorted(set().union(*(base_names(base) for base in node.bases))) if node.bases else []
        )
        return {
            "kind": "class",
            "name": name,
            "fqn": f"{module}.{name}",
            "bases": bases,
            "pydantic": "BaseModel" in bases,
            "line": line,
        }
    return {
        "kind": "function" if isinstance(node, ast.FunctionDef) else "async_function",
        "name": name,
        "fqn": f"{module}.{name}",
        "signature": _signature(node),
        "line": line,
    }


def _collect_public_surface_bindings(
    module: str,
    tree: ast.Module,
    bindings: dict[tuple[str, str], tuple[str, object, int]],
    *,
    is_package: bool,
    relative_import: RuntimeRelativeImportResolver,
) -> None:
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings[(module, node.name)] = ("definition", node, node.lineno)
        elif isinstance(node, ast.ImportFrom):
            imported_module = relative_import(
                module, node.module, node.level, is_package=is_package
            )
            for alias in node.names:
                if alias.name != "*":
                    local_name = alias.asname or alias.name
                    bindings[(module, local_name)] = (
                        "import",
                        (imported_module, alias.name),
                        node.lineno,
                    )
        else:
            visitor = _PublicSurfaceBindingVisitor()
            visitor.visit(node)
            for name in visitor.names:
                bindings[(module, name)] = ("unknown", None, node.lineno)


def _resolve_public_surface_definition(
    module: str,
    name: str,
    bindings: Mapping[tuple[str, str], tuple[str, object, int]],
    seen: frozenset[tuple[str, str]] = frozenset(),
) -> ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | None:
    key = (module, name)
    if key in seen:
        return None
    binding = bindings.get(key)
    if binding is None:
        return None
    kind, value, _ = binding
    if kind == "definition" and isinstance(
        value,
        (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
    ):
        return value
    if kind == "import" and isinstance(value, tuple) and len(value) == 2:
        target_module, target_name = value
        if isinstance(target_module, str) and isinstance(target_name, str):
            return _resolve_public_surface_definition(
                target_module,
                target_name,
                bindings,
                seen | {key},
            )
    return None


def _public_surface_module_objects(
    module: str,
    tree: ast.Module,
    bindings: Mapping[tuple[str, str], tuple[str, object, int]],
    *,
    base_names: BaseNameResolver,
    literal_string: LiteralStringResolver,
) -> tuple[list[str], list[dict[str, Any]]]:
    exports = _literal_all(tree, literal_string=literal_string)
    objects: list[dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("_"):
                objects.append(
                    _public_surface_definition_record(
                        node,
                        name=node.name,
                        module=module,
                        line=node.lineno,
                        base_names=base_names,
                    )
                )
    for name in exports:
        if name.startswith("_"):
            continue
        binding = bindings.get((module, name))
        if binding is None or binding[0] != "import":
            continue
        definition = _resolve_public_surface_definition(module, name, bindings)
        if definition is not None:
            objects.append(
                _public_surface_definition_record(
                    definition,
                    name=name,
                    module=module,
                    line=binding[2],
                    base_names=base_names,
                )
            )
    objects.sort(key=lambda item: item["line"])
    return exports, objects


def build_public_surface_snapshot(
    *,
    source_root: Path,
    parse_python: SourceParser,
    module_fqn: ModuleNameResolver,
    relative_path: RelativePathLabeler,
    base_names: BaseNameResolver,
    relative_import: RuntimeRelativeImportResolver,
    literal_string: LiteralStringResolver,
) -> dict[str, Any]:
    """Snapshot source declarations and statically resolved exported aliases."""
    packages: list[dict[str, Any]] = []
    root = source_root / "polisyos"
    module_sources: dict[str, tuple[Path, ast.Module]] = {}
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = parse_python(path)
        if tree is not None:
            module_sources[module_fqn(path)] = (path, tree)

    bindings: dict[tuple[str, str], tuple[str, object, int]] = {}
    for module, (path, tree) in module_sources.items():
        _collect_public_surface_bindings(
            module,
            tree,
            bindings,
            is_package=path.name == "__init__.py",
            relative_import=relative_import,
        )

    for package_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        if not (package_dir / "__init__.py").exists():
            continue
        package = f"polisyos.{package_dir.name}"
        modules: list[dict[str, Any]] = []
        for module_fqn, (path, tree) in sorted(module_sources.items()):
            if not path.is_relative_to(package_dir):
                continue
            exports, objects = _public_surface_module_objects(
                module_fqn,
                tree,
                bindings,
                base_names=base_names,
                literal_string=literal_string,
            )
            if exports or objects:
                modules.append(
                    {
                        "module": module_fqn,
                        "source_file": relative_path(path),
                        "__all__": exports,
                        "objects": objects,
                    }
                )
        packages.append({"package": package, "modules": modules})
    return {
        "version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "packages": packages,
    }


def _literal_all(
    tree: ast.Module,
    *,
    literal_string: LiteralStringResolver,
) -> list[str]:
    exports: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets
        ):
            continue
        if isinstance(node.value, (ast.Tuple, ast.List)):
            for item in node.value.elts:
                literal = literal_string(item)
                if literal is not None:
                    exports.append(literal)
    return sorted(exports)


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    try:
        return f"({ast.unparse(node.args)})"
    except Exception:
        return "()"
