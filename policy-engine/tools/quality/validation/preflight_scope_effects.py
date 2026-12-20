"""Reconcile dynamic source paths, writes, reflection and deferred scopes."""

from __future__ import annotations

import ast
import os
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path

from tools.quality.validation.decomposition_preflight_scope_bindings import (
    _scope_local_bindings,
)
from tools.quality.validation.preflight_import_provenance import (
    _dynamic_type_checking_module_owner,
)
from tools.quality.validation.preflight_import_values import (
    _DYNAMIC_TYPE_CHECKING_MODULES,
    _DYNAMIC_UNKNOWN,
    _DynamicImportBinding,
)
from tools.quality.validation.preflight_namespace_values import (
    _dynamic_ast_literal_key_value,
    _dynamic_binding_for_import,
    _dynamic_builtin_binding,
    _dynamic_builtin_dual_namespace_binding,
    _dynamic_sys_modules_binding,
)


def _dynamic_source_paths(*scopes: str, repo_root: Path | None = None) -> list[Path]:
    """Enumerate all selected Python paths, surfacing missing roots and walk errors."""
    from tools.quality.validation import decomposition_preflight as preflight

    ignored_parts = {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
        "_build",
        "_cache",
        ".venv",
        "node_modules",
    }
    selected: list[Path] = []
    selected_root = repo_root if repo_root is not None else preflight.REPO_ROOT
    for scope in scopes:
        root = selected_root / scope
        try:
            root_mode = os.lstat(root).st_mode
        except OSError as error:
            raise preflight.DynamicImportCollectionError(
                f"source root {scope!r} is unavailable: {type(error).__name__}: {error}"
            ) from error
        if stat.S_ISLNK(root_mode):
            raise preflight.DynamicImportCollectionError(
                f"source root {scope!r} is a directory symlink"
            )
        if not stat.S_ISDIR(root_mode):
            raise preflight.DynamicImportCollectionError(f"source root {scope!r} is unavailable")
        walk_errors: list[OSError] = []

        def record_walk_error(error: OSError, errors: list[OSError] = walk_errors) -> None:
            errors.append(error)

        for current, directories, filenames in os.walk(
            root,
            topdown=True,
            onerror=record_walk_error,
            followlinks=False,
        ):
            selected_directories: list[str] = []
            for name in sorted(directories):
                if name in ignored_parts:
                    continue
                directory_path = Path(current) / name
                try:
                    directory_mode = os.lstat(directory_path).st_mode
                except OSError as error:
                    label = preflight._import_source_path(directory_path, repo_root=repo_root)
                    raise preflight.DynamicImportCollectionError(
                        "source directory inspection failed under "
                        f"{scope!r}: {label}: "
                        f"{type(error).__name__}: {error}"
                    ) from error
                if stat.S_ISLNK(directory_mode):
                    label = preflight._import_source_path(directory_path, repo_root=repo_root)
                    raise preflight.DynamicImportCollectionError(
                        f"non-ignored directory symlink under {scope!r}: {label}"
                    )
                selected_directories.append(name)
            directories[:] = selected_directories
            for filename in sorted(filenames):
                if Path(filename).suffix == ".py":
                    selected.append(Path(current) / filename)
        if walk_errors:
            error = walk_errors[0]
            raise preflight.DynamicImportCollectionError(
                f"source traversal failed under {scope!r}: {type(error).__name__}: {error}"
            ) from error
    return sorted(selected)


def _dynamic_source_label(path: Path, *, repo_root: Path | None = None) -> str:
    """Validate a selected source path and return its lexical repository label.

    Source symlinks are permitted only when their resolved target remains inside the
    repository. Keeping the label lexical preserves the selected path in diagnostics,
    while the resolved containment check prevents reading through an external link.
    """
    from tools.quality.validation import decomposition_preflight as preflight

    repository = (repo_root if repo_root is not None else preflight.REPO_ROOT).absolute()
    try:
        lexical_path = path.absolute().relative_to(repository)
    except ValueError as error:
        raise preflight.DynamicImportSourcePathError(
            f"selected source path is outside repository: {path.as_posix()}"
        ) from error

    try:
        resolved_repository = repository.resolve(strict=True)
        resolved_path = path.resolve(strict=True)
        resolved_path.relative_to(resolved_repository)
    except ValueError as error:
        raise preflight.DynamicImportSourcePathError(
            f"{lexical_path.as_posix()}: selected source resolves outside repository"
        ) from error
    except (OSError, RuntimeError) as error:
        raise preflight.DynamicImportSourcePathError(
            f"{lexical_path.as_posix()}: selected source path cannot be resolved: "
            f"{type(error).__name__}: {error}"
        ) from error
    return lexical_path.as_posix()


def _dynamic_sys_modules_mapping(
    node: ast.AST,
    environment: Mapping[str, _DynamicImportBinding],
) -> bool:
    if isinstance(node, ast.Name):
        binding = environment.get(node.id)
        return binding is not None and binding.origin_name == "sys.modules"
    if (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
    ):
        binding = environment.get(node.value.id)
        return binding is not None and binding.kind == "module" and binding.name == "sys"
    return False


def _dynamic_sys_modules_write_owners(
    node: ast.AST,
    environment: Mapping[str, _DynamicImportBinding],
) -> set[str]:
    if not isinstance(node, ast.Subscript) or not _dynamic_sys_modules_mapping(
        node.value, environment
    ):
        return set()
    key_known, key_value = _dynamic_ast_literal_key_value(node.slice)
    if key_known and isinstance(key_value, str) and key_value in _DYNAMIC_TYPE_CHECKING_MODULES:
        return {key_value}
    return set(_DYNAMIC_TYPE_CHECKING_MODULES)


def _dynamic_module_object_owners(
    node: ast.AST,
    environment: Mapping[str, _DynamicImportBinding],
) -> set[str]:
    """Find source-bound typing modules that an expression can carry or expose."""
    if isinstance(node, ast.Name):
        binding = environment.get(node.id)
        owner = _dynamic_type_checking_module_owner(binding) if binding is not None else None
        return {owner} if owner in _DYNAMIC_TYPE_CHECKING_MODULES else set()
    if isinstance(node, ast.Attribute):
        if node.attr == "__dict__":
            return _dynamic_module_object_owners(node.value, environment)
        return set()
    if isinstance(node, ast.Call):
        owners: set[str] = set()
        if isinstance(node.func, ast.Attribute):
            owners.update(_dynamic_module_object_owners(node.func.value, environment))
        for argument in (*node.args, *(keyword.value for keyword in node.keywords)):
            owners.update(_dynamic_module_object_owners(argument, environment))
        return owners
    if isinstance(node, ast.Subscript):
        if _dynamic_sys_modules_mapping(node.value, environment):
            key_known, key_value = _dynamic_ast_literal_key_value(node.slice)
            if (
                key_known
                and isinstance(key_value, str)
                and key_value in _DYNAMIC_TYPE_CHECKING_MODULES
            ):
                return {key_value}
            return set(_DYNAMIC_TYPE_CHECKING_MODULES)
        return _dynamic_module_object_owners(node.value, environment)
    if isinstance(node, ast.Lambda):
        parameters = {
            argument.arg
            for argument in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
                *((node.args.vararg,) if node.args.vararg else ()),
                *((node.args.kwarg,) if node.args.kwarg else ()),
            )
        }
        outer = {name: value for name, value in environment.items() if name not in parameters}
        return _dynamic_module_object_owners(node.body, outer)
    owners: set[str] = set()
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.expr):
            owners.update(_dynamic_module_object_owners(child, environment))
    return owners


def _dynamic_scope_statement_nodes(statements: Sequence[ast.stmt]) -> tuple[ast.stmt, ...]:
    """Walk one lexical block while leaving nested scopes for their own summary."""
    found: list[ast.stmt] = []

    def visit(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.stmt):
                found.append(child)
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
            visit(child)

    for statement in statements:
        found.append(statement)
        if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            visit(statement)
    return tuple(found)


def _dynamic_scope_module_environment(
    scope: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    outer: Mapping[str, _DynamicImportBinding],
) -> tuple[dict[str, _DynamicImportBinding], tuple[ast.stmt, ...]]:
    """Resolve only source-owned typing module aliases in one lexical scope."""
    statements = _dynamic_scope_statement_nodes(scope.body)
    environment = dict(outer)
    local_names, global_names, nonlocal_names = _scope_local_bindings(scope.body)
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        arguments = scope.args
        parameter_names = {
            argument.arg
            for argument in (
                *arguments.posonlyargs,
                *arguments.args,
                *arguments.kwonlyargs,
                *((arguments.vararg,) if arguments.vararg else ()),
                *((arguments.kwarg,) if arguments.kwarg else ()),
            )
        }
        local_names.update(parameter_names)
    for name in local_names - global_names - nonlocal_names:
        environment[name] = _DYNAMIC_UNKNOWN

    for statement in statements:
        if isinstance(statement, ast.Import):
            for imported in statement.names:
                bound = imported.asname or imported.name.split(".", 1)[0]
                module = imported.name if imported.asname else imported.name.split(".", 1)[0]
                environment[bound] = _dynamic_binding_for_import(module)
        elif isinstance(statement, ast.ImportFrom):
            module = ("." * statement.level) + (statement.module or "")
            for imported in statement.names:
                if imported.name == "*":
                    continue
                bound = imported.asname or imported.name
                environment[bound] = _dynamic_binding_for_import(module, imported.name)
        elif isinstance(statement, ast.Assign):
            value: _DynamicImportBinding | None = None
            if isinstance(statement.value, ast.Name):
                value = environment.get(statement.value.id)
                if value is None:
                    value = (
                        _dynamic_builtin_dual_namespace_binding()
                        if statement.value.id == "__builtins__"
                        else _dynamic_builtin_binding(statement.value.id)
                    )
            elif (
                isinstance(statement.value, ast.Attribute)
                and statement.value.attr == "modules"
                and isinstance(statement.value.value, ast.Name)
            ):
                owner = environment.get(statement.value.value.id)
                if owner is not None and owner.kind == "module" and owner.name == "sys":
                    value = _dynamic_sys_modules_binding()
            for target in statement.targets:
                if isinstance(target, ast.Name) and value is not None:
                    environment[target.id] = value
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
            if isinstance(statement.value, ast.Name):
                value = environment.get(statement.value.id)
                if value is None:
                    value = _dynamic_builtin_binding(statement.value.id)
                environment[statement.target.id] = value
            elif statement.value is not None:
                environment[statement.target.id] = _DYNAMIC_UNKNOWN
    return environment, statements


def _dynamic_statement_expression_roots(node: ast.stmt) -> tuple[ast.AST, ...]:
    """Return expressions evaluated by a statement, excluding nested bodies."""
    roots: list[ast.AST] = []
    if isinstance(node, ast.Assign):
        roots.extend(node.targets)
        roots.append(node.value)
    elif isinstance(node, ast.AnnAssign):
        roots.append(node.target)
        roots.append(node.annotation)
        if node.value is not None:
            roots.append(node.value)
    elif isinstance(node, ast.AugAssign):
        roots.extend((node.target, node.value))
    elif isinstance(node, ast.Delete):
        roots.extend(node.targets)
    elif isinstance(node, ast.Expr):
        roots.append(node.value)
    elif isinstance(node, ast.If):
        roots.append(node.test)
    elif isinstance(node, (ast.For, ast.AsyncFor)):
        roots.extend((node.target, node.iter))
    elif isinstance(node, ast.While):
        roots.append(node.test)
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        roots.extend(node.decorator_list)
        roots.extend(node.args.defaults)
        roots.extend(value for value in node.args.kw_defaults if value is not None)
        roots.extend(
            node.args.args[i].annotation
            for i in range(len(node.args.args))
            if node.args.args[i].annotation is not None
        )
        roots.extend(
            argument.annotation
            for argument in (*node.args.posonlyargs, *node.args.kwonlyargs)
            if argument.annotation is not None
        )
        roots.extend(
            argument.annotation
            for argument in (node.args.vararg, node.args.kwarg)
            if argument is not None and argument.annotation is not None
        )
        if node.returns is not None:
            roots.append(node.returns)
    elif isinstance(node, ast.ClassDef):
        roots.extend((*node.decorator_list, *node.bases))
        roots.extend(keyword.value for keyword in node.keywords)
    elif isinstance(node, ast.Return) and node.value is not None:
        roots.append(node.value)
    elif isinstance(node, ast.Raise):
        roots.extend(value for value in (node.exc, node.cause) if value is not None)
    elif isinstance(node, ast.Assert):
        roots.append(node.test)
        if node.msg is not None:
            roots.append(node.msg)
    elif isinstance(node, (ast.With, ast.AsyncWith)):
        for item in node.items:
            roots.append(item.context_expr)
            if item.optional_vars is not None:
                roots.append(item.optional_vars)
    elif isinstance(node, ast.Match):
        roots.append(node.subject)
        roots.extend(case.guard for case in node.cases if case.guard is not None)
    return tuple(roots)


def _dynamic_type_checking_module_effects(
    node: ast.stmt,
    environment: Mapping[str, _DynamicImportBinding],
) -> set[str]:
    """Find source-visible mutation or escape of a proven typing module object."""
    invalidated: set[str] = set()
    for root in _dynamic_statement_expression_roots(node):
        for child in ast.walk(root):
            if isinstance(child, ast.Attribute) and (
                child.attr == "__dict__" or isinstance(child.ctx, (ast.Store, ast.Del))
            ):
                invalidated.update(_dynamic_module_object_owners(child.value, environment))
            elif isinstance(child, ast.Subscript) and isinstance(child.ctx, (ast.Store, ast.Del)):
                invalidated.update(_dynamic_sys_modules_write_owners(child, environment))
            elif isinstance(child, ast.Call):
                if isinstance(child.func, ast.Attribute):
                    invalidated.update(
                        set(_DYNAMIC_TYPE_CHECKING_MODULES)
                        if _dynamic_sys_modules_mapping(child.func.value, environment)
                        else set()
                    )
                for argument in (*child.args, *(keyword.value for keyword in child.keywords)):
                    if _dynamic_sys_modules_mapping(argument, environment):
                        invalidated.update(_DYNAMIC_TYPE_CHECKING_MODULES)
                callee: _DynamicImportBinding | None = None
                if isinstance(child.func, ast.Name):
                    callee = environment.get(child.func.id)
                    if callee is None:
                        callee = _dynamic_builtin_binding(child.func.id)
                elif isinstance(child.func, ast.Attribute) and isinstance(
                    child.func.value, ast.Name
                ):
                    base = environment.get(child.func.value.id)
                    if base is not None and base.kind == "module" and base.name == "builtins":
                        callee = _dynamic_builtin_binding(child.func.attr)
                if callee is not None and callee.name in {
                    "builtins.eval",
                    "builtins.exec",
                    "builtins.globals",
                    "builtins.locals",
                    "builtins.vars",
                }:
                    invalidated.update(
                        owner
                        for binding in environment.values()
                        if (owner := _dynamic_type_checking_module_owner(binding)) is not None
                    )
                invalidated.update(_dynamic_module_object_owners(child, environment))
            elif isinstance(child, (ast.Yield, ast.YieldFrom)) and child.value is not None:
                invalidated.update(_dynamic_module_object_owners(child.value, environment))

    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
        value = node.value
        if value is not None:
            owners = _dynamic_module_object_owners(value, environment)
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            if owners and (
                not isinstance(value, ast.Name)
                or any(not isinstance(target, ast.Name) for target in targets)
            ):
                invalidated.update(owners)
    elif isinstance(node, ast.Return) and node.value is not None:
        invalidated.update(_dynamic_module_object_owners(node.value, environment))
    return invalidated


def _dynamic_reflection_callee(
    node: ast.Call,
    environment: Mapping[str, _DynamicImportBinding],
) -> _DynamicImportBinding | None:
    if isinstance(node.func, ast.Name):
        binding = environment.get(node.func.id)
        return binding if binding is not None else _dynamic_builtin_binding(node.func.id)
    if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
        base = environment.get(node.func.value.id)
        if base is not None and base.kind == "module" and base.name == "builtins":
            return _dynamic_builtin_binding(node.func.attr)
    return None


def _dynamic_type_checking_namespace_reflection(
    node: ast.stmt,
    environment: Mapping[str, _DynamicImportBinding],
) -> bool:
    """Detect source-bound builtins that can rewrite or expose namespace bindings."""
    reflective_names = {
        "builtins.eval",
        "builtins.exec",
        "builtins.globals",
        "builtins.locals",
        "builtins.vars",
    }
    for root in _dynamic_statement_expression_roots(node):
        for child in ast.walk(root):
            if isinstance(child, ast.Name) and child.id == "__builtins__":
                binding = environment.get(child.id, _dynamic_builtin_dual_namespace_binding())
                if binding.kind == "namespace" and binding.name == "builtins":
                    return True
            if isinstance(child, ast.Attribute) and child.attr == "__dict__":
                if isinstance(child.value, ast.Name):
                    binding = environment.get(child.value.id)
                    if (
                        binding is not None
                        and binding.kind == "module"
                        and binding.name == "builtins"
                    ):
                        return True
            if isinstance(child, ast.Call):
                callee = _dynamic_reflection_callee(child, environment)
                if callee is not None and callee.name in reflective_names:
                    return True
    return False


def _dynamic_deferred_scope_namespace_reflection(
    scope: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    outer: Mapping[str, _DynamicImportBinding],
) -> bool:
    environment, statements = _dynamic_scope_module_environment(scope, outer)
    for statement in statements:
        if _dynamic_type_checking_namespace_reflection(statement, environment):
            return True
        if isinstance(
            statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ) and _dynamic_deferred_scope_namespace_reflection(statement, environment):
            return True
    return False


def _dynamic_deferred_scope_module_effects(
    scope: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    outer: Mapping[str, _DynamicImportBinding],
) -> set[str]:
    """Summarize module-object effects throughout deferred lexical scopes."""
    environment, statements = _dynamic_scope_module_environment(scope, outer)
    invalidated: set[str] = set()
    nested: list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = []
    for statement in statements:
        invalidated.update(_dynamic_type_checking_module_effects(statement, environment))
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            nested.append(statement)
    for child in nested:
        invalidated.update(_dynamic_deferred_scope_module_effects(child, environment))
    return invalidated
