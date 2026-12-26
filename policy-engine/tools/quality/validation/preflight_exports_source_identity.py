"""Selected-source helpers for the decomposition preflight: resolve source function and class identities."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from tools.quality.validation.decomposition_preflight_scope_bindings import (
    _scope_local_bindings,
)

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight


class _DynamicImportSourceIdentity:
    """Resolve source function and class identities."""

    def _same_selected_node(self, module: str, left: ast.AST, right: ast.AST) -> bool:
        """Compare exact selected-source node identities across bounded reparses."""
        if left is right:
            return True
        if self.source_context is None:
            return False
        # Replaying a source boundary compares every earlier statement with
        # the same target. Different locations already rule out equal locators.
        # Only the full pinned locator and its unique replay can prove a match.
        if getattr(left, "lineno", None) != getattr(right, "lineno", None) or getattr(
            left, "col_offset", None
        ) != getattr(right, "col_offset", None):
            return False
        path = self.module_paths.get(module)
        member = self.source_context.member_for_path(path) if path is not None else None
        if member is None:
            return False
        left_locator = self.source_context.node_locator(member, left)
        right_locator = self.source_context.node_locator(member, right)
        return (
            left_locator is not None
            and left_locator == right_locator
            and self.source_context.resolve_node(left_locator) is not None
        )

    def _source_function_definition(
        self, source_name: str
    ) -> tuple[str, Path, ast.FunctionDef | ast.AsyncFunctionDef] | None:
        """Resolve one selected, unshadowed top-level source function identity."""
        source_module, separator, function_name = source_name.rpartition(".")
        if not separator or not source_module.startswith("polisyos."):
            return None
        path = self.module_paths.get(source_module)
        if (
            path is None
            or self.source_context is None
            or self.source_context.member_for_path(path) is None
        ):
            return None
        environment = self._module_environment(source_module, ())
        if environment is None:
            return None
        binding = environment.get(function_name)
        if binding is None or binding.kind != "other" or binding.origin_name != source_name:
            return None
        tree = self._module_tree(source_module)
        if tree is None:
            return None
        definitions = [
            statement
            for statement in tree.body
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
            and statement.name == function_name
        ]
        if len(definitions) != 1:
            return None
        return source_module, path, definitions[0]

    def _source_import_identity(
        self,
        module: str,
        name: str,
        *,
        before_statement: ast.stmt | None = None,
    ) -> str | None:
        """Resolve one module binding at a source statement boundary."""
        from tools.quality.validation import decomposition_preflight as preflight

        tree = self._module_tree(module)
        path = self.module_paths.get(module)
        if tree is None or path is None:
            return None
        identity: str | None = None
        is_package = path.name == "__init__.py"
        found_boundary = before_statement is None
        for statement in tree.body:
            if before_statement is not None and self._same_selected_node(
                module, statement, before_statement
            ):
                found_boundary = True
                break
            if isinstance(statement, ast.Import):
                for alias in statement.names:
                    bound_name = alias.asname or alias.name.split(".", 1)[0]
                    if bound_name == name:
                        identity = alias.name if alias.asname else alias.name.split(".", 1)[0]
            elif isinstance(statement, ast.ImportFrom):
                imported_module = preflight._runtime_relative_import(
                    module,
                    statement.module or "",
                    statement.level,
                    is_package=is_package,
                )
                for alias in statement.names:
                    if alias.name == "*":
                        continue
                    if (alias.asname or alias.name) == name:
                        identity = f"{imported_module}.{alias.name}"
            else:
                bound_names, global_names, _ = _scope_local_bindings((statement,))
                if name in bound_names or name in global_names:
                    identity = None
        return identity if found_boundary else None

    def _source_class_name_is_unshadowed(
        self,
        module: str,
        class_node: ast.ClassDef,
        name: str,
        before_statement: ast.stmt,
    ) -> bool:
        """Check class-namespace bindings established before one body statement."""
        local_names: set[str] = set()
        global_names: set[str] = set()
        for statement in class_node.body:
            if self._same_selected_node(module, statement, before_statement):
                return name not in local_names and name not in global_names
            bound_names, statement_globals, _ = _scope_local_bindings((statement,))
            local_names.update(bound_names)
            global_names.update(statement_globals)
        return False

    def _source_class_import_identity(
        self,
        module: str,
        class_node: ast.ClassDef,
        name: str,
        before_statement: ast.stmt,
        expected_identity: str,
    ) -> bool:
        """Require a module import to remain the class-body name at its use point."""
        return self._source_import_identity(
            module,
            name,
            before_statement=class_node,
        ) == expected_identity and self._source_class_name_is_unshadowed(
            module,
            class_node,
            name,
            before_statement,
        )

    def _source_class_definition(
        self,
        source_name: str,
        *,
        current_module: str,
        current_environment: Mapping[str, preflight._DynamicImportBinding],
        stack: tuple[tuple[str, str], ...],
    ) -> tuple[str, ast.ClassDef, Mapping[str, preflight._DynamicImportBinding]] | None:
        """Find a unique, still-bound source class by its fully qualified name."""
        if source_name in self.invalidated_source_classes:
            return None
        return self._source_class_identity_definition(
            source_name,
            current_module=current_module,
            current_environment=current_environment,
            stack=stack,
        )

    def _source_class_identity_definition(
        self,
        source_name: str,
        *,
        current_module: str,
        current_environment: Mapping[str, preflight._DynamicImportBinding],
        stack: tuple[tuple[str, str], ...],
    ) -> tuple[str, ast.ClassDef, Mapping[str, preflight._DynamicImportBinding]] | None:
        """Resolve nominal source identity without admitting mutable field summaries."""
        source_module, separator, class_name = source_name.rpartition(".")
        if not separator or not self._has_module(source_module):
            return None
        tree = self._module_tree(source_module)
        if tree is None:
            return None
        definitions = [
            node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name
        ]
        if len(definitions) != 1:
            return None
        environment = (
            current_environment
            if source_module == current_module
            else self.environments.get(source_module)
        )
        if environment is None:
            environment = self._module_environment(
                source_module,
                (*stack, (source_module, class_name)),
            )
        if environment is None:
            return None
        binding = environment.get(class_name)
        if binding is None or binding.origin_name != source_name:
            return None
        return source_module, definitions[0], environment
