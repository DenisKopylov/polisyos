"""Selected-source helpers for the decomposition preflight: resolve lazy bindings and selected module lookups."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight


class _DynamicImportLazyBindings:
    """Resolve lazy bindings and selected module lookups."""

    def _selected_source_module_names(self) -> frozenset[str]:
        return self._selected_source_modules

    def invalidate_source_classes(self, source_names: Iterable[str]) -> None:
        """Discard field summaries after source-visible class effects or escapes."""
        invalidated = {
            source_name for source_name in source_names if source_name.startswith("polisyos.")
        }
        self.invalidated_source_classes.update(invalidated)
        for source_name in invalidated:
            self._source_root_model_effects.pop(source_name, None)

    def record_source_mapping_effect(self, binding: preflight._DynamicImportBinding) -> None:
        """Record a selected-source map mutation or opaque escape by owner identity."""
        from tools.quality.validation import decomposition_preflight as preflight

        if (
            preflight._dynamic_is_source_lazy_export_map_binding(
                binding,
                self._selected_source_module_names(),
            )
            and binding.origin_name is not None
        ):
            self._source_mapping_effects.add(binding.origin_name)

    def import_binding(
        self,
        module: str,
        name: str | None,
        *,
        current_module: str | None = None,
        is_package: bool = False,
        stack: tuple[tuple[str, str], ...] = (),
    ) -> preflight._DynamicImportBinding:
        """Resolve one imported value, conservatively bounding internal sources."""
        from tools.quality.validation import decomposition_preflight as preflight

        target_module = module
        if module.startswith("."):
            if current_module is None:
                return preflight._DYNAMIC_AMBIGUOUS
            level = len(module) - len(module.lstrip("."))
            target_module = preflight._runtime_relative_import(
                current_module,
                module[level:] or None,
                level,
                is_package=is_package,
            )
        if target_module == "polisyos" and name:
            child_module = f"{target_module}.{name}"
            if self._has_module(child_module):
                return preflight._DynamicImportBinding("module", child_module)
            return preflight._DYNAMIC_AMBIGUOUS
        if target_module.startswith("polisyos."):
            if name is None:
                return (
                    preflight._DynamicImportBinding("module", target_module)
                    if self._has_module(target_module)
                    else preflight._DYNAMIC_AMBIGUOUS
                )
            return self._export_binding(target_module, name, stack=stack)
        binding = preflight._dynamic_binding_for_import(target_module, name)
        return self._module_namespace_effect_binding(target_module, name, binding)

    def _lazy_export_call_contract(
        self,
        node: ast.Call,
        environment: Mapping[str, preflight._DynamicImportBinding],
        module: str,
        stack: tuple[tuple[str, str], ...],
        *,
        callee: preflight._DynamicImportBinding | None = None,
    ) -> tuple[preflight._DynamicImportBinding, preflight._DynamicImportBinding] | None:
        """Prove a lazy-export call uses the owner resolver and its source-owned map."""
        from tools.quality.validation import decomposition_preflight as preflight

        if callee is None:
            callee = self._expression_binding(node.func, environment, module, stack)
        if (
            callee.kind != "callable"
            or callee.name != preflight._DYNAMIC_LAZY_EXPORT_RESOLVER_FQN
            or len(node.args) != 1
            or isinstance(node.args[0], ast.Starred)
            or any(keyword.arg is None for keyword in node.keywords)
        ):
            return None

        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        if len(keywords) != len(node.keywords) or set(keywords) != {"namespace", "exports"}:
            return None

        name_node = node.args[0]
        if not isinstance(name_node, ast.Name | ast.Constant) or (
            isinstance(name_node, ast.Constant) and not isinstance(name_node.value, str)
        ):
            return None

        namespace = keywords["namespace"]
        if (
            not isinstance(namespace, ast.Call)
            or not isinstance(namespace.func, ast.Name)
            or namespace.func.id != "globals"
            or namespace.args
            or namespace.keywords
        ):
            return None
        namespace_callee = self._expression_binding(namespace.func, environment, module, stack)
        if namespace_callee.kind != "callable" or namespace_callee.name != "builtins.globals":
            return None

        exports = self._expression_binding(keywords["exports"], environment, module, stack)
        if (
            exports.kind != "mapping"
            or exports.guarded
            or exports.items is None
            or exports.values is None
            or not self._source_literal_mapping_is_current(exports)
        ):
            return None
        return self._expression_binding(name_node, environment, module, stack), exports

    def _lazy_dir_call_contract(
        self,
        node: ast.Call,
        environment: Mapping[str, preflight._DynamicImportBinding],
        module: str,
        stack: tuple[tuple[str, str], ...],
        *,
        callee: preflight._DynamicImportBinding | None = None,
    ) -> preflight._DynamicImportBinding | None:
        from tools.quality.validation import decomposition_preflight as preflight

        if callee is None:
            callee = self._expression_binding(node.func, environment, module, stack)
        if (
            callee.kind != "other"
            or callee.origin_name != preflight._DYNAMIC_LAZY_DIR_FQN
            or len(node.args) != 2
            or node.keywords
            or any(isinstance(argument, ast.Starred) for argument in node.args)
        ):
            return None
        namespace = node.args[0]
        if (
            not isinstance(namespace, ast.Call)
            or not isinstance(namespace.func, ast.Name)
            or namespace.func.id != "globals"
            or namespace.args
            or namespace.keywords
        ):
            return None
        namespace_callee = self._expression_binding(namespace.func, environment, module, stack)
        if namespace_callee.kind != "callable" or namespace_callee.name != "builtins.globals":
            return None
        owner = preflight._DYNAMIC_LAZY_DIR_FQN.rpartition(".")[0]
        if owner not in self._selected_source_module_names():
            return None
        tree = self._module_tree(owner)
        if tree is None:
            return None
        definitions = [
            statement
            for statement in tree.body
            if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef)
            and statement.name == "lazy_dir"
        ]
        if len(definitions) != 1 or not preflight._dynamic_lazy_dir_contract_matches(
            definitions[0]
        ):
            return None
        exports = self._expression_binding(node.args[1], environment, module, stack)
        return exports if self._source_literal_mapping_is_current(exports) else None

    def _source_mapping_origin_is_unchanged(self, origin: str | None) -> bool:
        """Check exact owner selection and recorded namespace or alias effects."""
        if origin is None or origin in self._source_mapping_effects:
            return False
        owner, separator, symbol = origin.rpartition(".")
        path = self.module_paths.get(owner)
        if (
            separator != "."
            or not symbol
            or path is None
            or owner in self.ambiguous_modules
            or (self.selected_source_paths is not None and path not in self.selected_source_paths)
        ):
            return False
        if self.source_context is not None:
            namespace_effects = dict(self.source_context.module_namespace_effects or ())
            if owner in namespace_effects:
                written_names = namespace_effects[owner]
                if written_names is None or symbol in written_names:
                    return False
        return True

    def _source_literal_mapping_is_current(self, binding: preflight._DynamicImportBinding) -> bool:
        from tools.quality.validation import decomposition_preflight as preflight

        origin = binding.origin_name
        if (
            origin is None
            or binding.mapping_allocation is None
            or not preflight._dynamic_is_source_lazy_export_map_binding(
                binding, self._selected_source_module_names()
            )
            or not self._source_mapping_origin_is_unchanged(origin)
        ):
            return False
        owner, _, symbol = origin.rpartition(".")
        snapshot = self._module_execution_snapshot(owner)
        if snapshot is None or not snapshot.namespace_complete:
            return False
        current = dict(snapshot.namespace).get(symbol)
        if (
            current is None
            or current.kind != "mapping"
            or current.guarded
            or current.mapping_allocation != binding.mapping_allocation
        ):
            return False
        if binding.grouped_string_map is not None:
            return current == binding and self._source_mapping_origin_is_unchanged(
                binding.grouped_string_map.group_origin
            )
        entries = preflight._dynamic_source_lazy_export_map_entries(binding)
        return (
            entries is not None
            and preflight._dynamic_source_lazy_export_map_entries(current) == entries
        )

    def _resolve_lazy_export_call(
        self,
        node: ast.Call,
        environment: Mapping[str, preflight._DynamicImportBinding],
        module: str,
        stack: tuple[tuple[str, str], ...],
        *,
        callee: preflight._DynamicImportBinding | None = None,
    ) -> preflight._DynamicImportBinding:
        """Resolve one verified call through the source-owned lazy export map."""
        from tools.quality.validation import decomposition_preflight as preflight

        contract = self._lazy_export_call_contract(
            node,
            environment,
            module,
            stack,
            callee=callee,
        )
        if contract is None:
            return preflight._DYNAMIC_AMBIGUOUS
        name, exports = contract
        if name.kind != "string" or name.name is None:
            return preflight._DYNAMIC_AMBIGUOUS

        target = preflight._dynamic_mapping_lookup(exports, name, default=preflight._DYNAMIC_NONE)
        if target.kind == "none":
            return preflight._DYNAMIC_NONE
        if target.kind not in {"sequence", "iterable"} or target.items is None:
            return preflight._DYNAMIC_AMBIGUOUS
        if len(target.items) != 2:
            return preflight._DYNAMIC_AMBIGUOUS
        target_module, target_symbol = target.items
        if (
            target_module.kind != "string"
            or target_module.name is None
            or target_symbol.kind != "string"
            or target_symbol.name is None
        ):
            return preflight._DYNAMIC_AMBIGUOUS
        path = self.module_paths.get(module)
        if path is None:
            return preflight._DYNAMIC_AMBIGUOUS
        return self.import_binding(
            target_module.name,
            target_symbol.name,
            current_module=module,
            is_package=path.name == "__init__.py",
            stack=stack,
        )

    def _has_module(self, module: str) -> bool:
        return module in self.module_paths and module not in self.ambiguous_modules

    def _module_tree(self, module: str) -> ast.Module | None:
        from tools.quality.validation import decomposition_preflight as preflight

        if module in self.trees:
            return self.trees[module]
        path = self.module_paths.get(module)
        if path is None or module in self.ambiguous_modules:
            self.trees[module] = None
            return None
        if self.source_context is not None:
            if path not in self.selected_source_paths:
                self.trees[module] = None
                return None
            return self.source_context.tree_for_path(path)
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(
                source, filename=preflight._dynamic_source_label(path, repo_root=self.repo_root)
            )
        except OSError, SyntaxError, UnicodeError, ValueError, RecursionError:
            tree = None
        self.trees[module] = tree
        return tree
