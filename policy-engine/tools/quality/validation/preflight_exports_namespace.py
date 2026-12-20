"""Selected-source helpers for the decomposition preflight: resolve module namespace and expression bindings."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight


class _DynamicImportModuleNamespace:
    """Resolve module namespace and expression bindings."""

    @staticmethod
    def _literal_string_choices(node: ast.AST) -> frozenset[str] | None:
        if isinstance(node, ast.Name):
            return None
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            values: list[str] = []
            for item in node.elts:
                if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
                    return None
                values.append(item.value)
            return frozenset(values)
        return None

    def record_module_namespace_write(self, module: str, name: str | None) -> None:
        """Record a reached module namespace write for cross-module source replay."""
        prior = self._cross_module_namespace_writes.get(module)
        if module not in self._cross_module_namespace_writes:
            self._cross_module_namespace_writes[module] = set()
            prior = self._cross_module_namespace_writes[module]
        if name is None:
            self._cross_module_namespace_writes[module] = None
        elif prior is not None:
            prior.add(name)

    def _module_namespace_effect_binding(
        self,
        module: str,
        name: str | None,
        binding: preflight._DynamicImportBinding,
    ) -> preflight._DynamicImportBinding:
        """Guard importer members changed through any selected module namespace."""
        from tools.quality.validation import decomposition_preflight as preflight

        if name is None or self.source_context is None:
            return binding
        effects = dict(self.source_context.module_namespace_effects or ())
        if module not in effects:
            return binding
        changed_names = effects[module]
        if changed_names is not None and name not in changed_names:
            return binding
        importer_origins = (
            set(preflight._dynamic_importer_origins(binding))
            | set(preflight._dynamic_unresolved_importer_origins(binding))
            | set(preflight._dynamic_import_namespace_origins(binding))
        )
        if (
            binding.kind == "module"
            and binding.name is not None
            and preflight._dynamic_is_importer_namespace_name(binding.name)
        ):
            importer_origins.add(binding.name)
        importer_origins.update(preflight._dynamic_temporal_callable_origins(binding))
        if not importer_origins:
            return binding
        return preflight._dynamic_unresolved_importer_binding(
            sorted(importer_origins),
            name=binding.name,
        )

    def module_namespace_effects(self) -> tuple[tuple[str, tuple[str, ...] | None], ...]:
        """Return immutable module namespace effects from this selected scan."""
        return tuple(
            (
                module,
                None if names is None else tuple(sorted(names)),
            )
            for module, names in sorted(self._cross_module_namespace_writes.items())
        )

    def stdlib_lru_cache_provider_is_current(self) -> bool:
        """Exclude selected shadow modules and reached writes to the cache provider."""
        from tools.quality.validation import decomposition_preflight as preflight

        if self.source_context is None:
            return False
        return (
            self.module_paths.keys().isdisjoint(preflight._DYNAMIC_LRU_CACHE_MODULES)
            and self._cross_module_namespace_writes.keys().isdisjoint(
                preflight._DYNAMIC_LRU_CACHE_MODULES
            )
            and all(
                module not in preflight._DYNAMIC_LRU_CACHE_MODULES
                for module, _ in self.source_context.module_namespace_effects or ()
            )
        )

    def _module_environment(
        self,
        module: str,
        stack: tuple[tuple[str, str], ...],
        *,
        before_statement: ast.stmt | None = None,
    ) -> dict[str, preflight._DynamicImportBinding] | None:
        from tools.quality.validation import decomposition_preflight as preflight

        tree = self._module_tree(module)
        path = self.module_paths.get(module)
        if tree is None or path is None:
            return None
        groups = {
            initializer.groups
            for initializer in preflight._dynamic_grouped_map_initializers(tree, module).values()
        }
        statements = tree.body
        if before_statement is not None:
            boundary = next(
                (
                    index
                    for index, statement in enumerate(tree.body)
                    if self._same_selected_node(module, statement, before_statement)
                ),
                None,
            )
            if boundary is None:
                return None
            statements = tree.body[:boundary]
        environment: dict[str, preflight._DynamicImportBinding] = {}
        saw_star_import = False
        global_rebindings: set[str] = set()
        for statement in statements:
            if isinstance(statement, ast.Import):
                for alias in statement.names:
                    bound_name = alias.asname or alias.name.split(".", 1)[0]
                    imported_module = alias.name if alias.asname else alias.name.split(".", 1)[0]
                    value = self.import_binding(
                        imported_module,
                        None,
                        current_module=module,
                        is_package=path.name == "__init__.py",
                        stack=stack,
                    )
                    environment[bound_name] = value
            elif isinstance(statement, ast.ImportFrom):
                imported_module = ("." * statement.level) + (statement.module or "")
                if any(alias.name == "*" for alias in statement.names):
                    saw_star_import = True
                    continue
                for alias in statement.names:
                    bound_name = alias.asname or alias.name
                    environment[bound_name] = self.import_binding(
                        imported_module,
                        alias.name,
                        current_module=module,
                        is_package=path.name == "__init__.py",
                        stack=stack,
                    )
            elif isinstance(statement, ast.Assign):
                value = self._expression_binding(statement.value, environment, module, stack)
                for target in statement.targets:
                    for bound_name in self._simple_target_names(target):
                        if (
                            module in self._selected_source_module_names()
                            and preflight._dynamic_is_source_lazy_export_map(
                                module,
                                bound_name,
                                statement.value,
                                value,
                                grouped_declaration=bound_name in groups,
                            )
                        ):
                            value = replace(
                                value,
                                origin_name=f"{module}.{bound_name}",
                                mapping_allocation=preflight._dynamic_source_node_identity(
                                    statement.value, path, self.source_context
                                ),
                            )
                        environment[bound_name] = value
            elif isinstance(statement, ast.AnnAssign):
                if statement.value is not None:
                    value = self._expression_binding(statement.value, environment, module, stack)
                    for bound_name in self._simple_target_names(statement.target):
                        if (
                            module in self._selected_source_module_names()
                            and preflight._dynamic_is_source_lazy_export_map(
                                module,
                                bound_name,
                                statement.value,
                                value,
                                grouped_declaration=bound_name in groups,
                            )
                        ):
                            value = replace(
                                value,
                                origin_name=f"{module}.{bound_name}",
                                mapping_allocation=preflight._dynamic_source_node_identity(
                                    statement.value, path, self.source_context
                                ),
                            )
                        environment[bound_name] = value
            elif isinstance(statement, ast.TypeAlias):
                # PEP 695 binds the alias object. Its value is evaluated lazily.
                environment[statement.name.id] = replace(
                    preflight._DYNAMIC_OTHER,
                    origin_name=f"{module}.{statement.name.id}",
                )
            elif isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                if module == "polisyos.ir.api" and statement.name == "resolve_lazy_export":
                    environment[statement.name] = (
                        preflight._DynamicImportBinding(
                            "callable", preflight._DYNAMIC_LAZY_EXPORT_RESOLVER_FQN
                        )
                        if preflight._dynamic_lazy_export_resolver_contract_matches(statement)
                        else preflight._DYNAMIC_AMBIGUOUS
                    )
                elif isinstance(statement, ast.ClassDef):
                    environment[statement.name] = replace(
                        preflight._DYNAMIC_OTHER,
                        origin_name=f"{module}.{statement.name}",
                    )
                else:
                    environment[statement.name] = replace(
                        preflight._DYNAMIC_OTHER,
                        origin_name=f"{module}.{statement.name}",
                    )
            elif isinstance(
                statement,
                (
                    ast.If,
                    ast.For,
                    ast.AsyncFor,
                    ast.While,
                    ast.Try,
                    ast.With,
                    ast.AsyncWith,
                    ast.Match,
                ),
            ):
                for bound_name in self._nested_module_names(statement):
                    environment[bound_name] = preflight._DYNAMIC_AMBIGUOUS
            elif isinstance(statement, ast.Delete):
                for target in statement.targets:
                    for bound_name in self._simple_target_names(target):
                        environment[bound_name] = preflight._DYNAMIC_AMBIGUOUS
            elif isinstance(statement, ast.AugAssign):
                for bound_name in self._simple_target_names(statement.target):
                    environment[bound_name] = preflight._DYNAMIC_AMBIGUOUS

        for statement in statements:
            for node in ast.walk(statement):
                if isinstance(node, ast.Global):
                    global_rebindings.update(node.names)
        for name in global_rebindings:
            if name in environment:
                environment[name] = preflight._DYNAMIC_AMBIGUOUS
        if saw_star_import:
            return None
        if before_statement is None:
            self.environments[module] = environment
        return environment

    @staticmethod
    def _simple_target_names(target: ast.AST) -> set[str]:
        from tools.quality.validation import decomposition_preflight as preflight

        if isinstance(target, ast.Name):
            return {target.id}
        if isinstance(target, (ast.Tuple, ast.List)):
            return set().union(
                *(
                    preflight._DynamicImportSourceBindings._simple_target_names(item)
                    for item in target.elts
                )
            )
        return set()

    @staticmethod
    def _nested_module_names(statement: ast.AST) -> set[str]:
        names: set[str] = set()
        stack = [statement]
        while stack:
            node = stack.pop()
            if node is not statement and isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
            ):
                names.add(node.name) if hasattr(node, "name") else None
                continue
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                names.add(node.id)
            elif isinstance(node, ast.Import):
                names.update(alias.asname or alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.update(
                    alias.asname or alias.name for alias in node.names if alias.name != "*"
                )
            stack.extend(ast.iter_child_nodes(node))
        return names

    def _expression_binding(
        self,
        node: ast.AST,
        environment: Mapping[str, preflight._DynamicImportBinding],
        module: str,
        stack: tuple[tuple[str, str], ...],
    ) -> preflight._DynamicImportBinding:
        from tools.quality.validation import decomposition_preflight as preflight

        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                return preflight._dynamic_string_binding(node.value)
            return preflight._DYNAMIC_NONE if node.value is None else preflight._DYNAMIC_OTHER
        if isinstance(node, ast.Name):
            if node.id in environment:
                return environment[node.id]
            if node.id in {
                "__import__",
                "eval",
                "exec",
                "getattr",
                "globals",
                "locals",
                "setattr",
                "delattr",
                "type",
                "vars",
                *preflight._DYNAMIC_ITERABLE_CONSTRUCTORS,
                *preflight._DYNAMIC_CAPABILITY_PREDICATES,
            }:
                return preflight._dynamic_builtin_binding(node.id)
            return preflight._DYNAMIC_AMBIGUOUS
        if isinstance(node, ast.Attribute):
            base = self._expression_binding(node.value, environment, module, stack)
            if (
                node.attr == "TYPE_CHECKING"
                and preflight._dynamic_type_checking_kind(base) == "typing_module"
            ):
                return preflight._dynamic_type_checking_value_binding(str(base.name))
            value = preflight._dynamic_attribute_binding(base, node.attr)
            for module_name in {
                binding.name
                for binding in preflight._dynamic_binding_nodes(base)
                if binding.kind == "module" and binding.name is not None
            }:
                value = self._module_namespace_effect_binding(
                    module_name,
                    node.attr,
                    value,
                )
            return value
        if isinstance(node, ast.Tuple | ast.List | ast.Set):
            items = tuple(
                self._expression_binding(
                    item.value if isinstance(item, ast.Starred) else item,
                    environment,
                    module,
                    stack,
                )
                for item in node.elts
            )
            if any(isinstance(item, ast.Starred) for item in node.elts) or any(
                item.kind in {"unknown", "ambiguous"} for item in items
            ):
                carriers = tuple(
                    member
                    for syntax, value in zip(node.elts, items, strict=True)
                    for member in (
                        value.items
                        if isinstance(syntax, ast.Starred)
                        and value.kind in {"mapping", "namespace"}
                        and value.items is not None
                        else (value,)
                    )
                )
                return preflight._dynamic_join_with_guarded_origin(
                    carriers, preflight._DYNAMIC_AMBIGUOUS
                )
            return preflight._dynamic_sequence_binding(
                items,
                kind="iterable" if isinstance(node, ast.Set) else "sequence",
                component_names=(
                    tuple(item.id if isinstance(item, ast.Name) else None for item in node.elts)
                    if isinstance(node, ast.Tuple)
                    else None
                ),
                sequence_type="tuple"
                if isinstance(node, ast.Tuple)
                else "list"
                if isinstance(node, ast.List)
                else None,
            )
        if isinstance(node, ast.Dict):
            keys: list[preflight._DynamicImportBinding] = []
            values: list[preflight._DynamicImportBinding] = []
            carriers: list[preflight._DynamicImportBinding] = []
            shape_known = True
            for key_node, value_node in zip(node.keys, node.values, strict=True):
                value = self._expression_binding(value_node, environment, module, stack)
                carriers.append(value)
                if key_node is None:
                    if (
                        value.kind == "mapping"
                        and value.items is not None
                        and value.values is not None
                    ):
                        keys.extend(value.items)
                        values.extend(value.values)
                    else:
                        shape_known = False
                    continue
                key = self._expression_binding(key_node, environment, module, stack)
                carriers.append(key)
                shape_known = (
                    shape_known
                    and key.kind not in {"unknown", "ambiguous"}
                    and value.kind not in {"unknown", "ambiguous"}
                )
                keys.append(key)
                values.append(value)
            if not shape_known or len(keys) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT:
                return preflight._dynamic_join_with_guarded_origin(
                    carriers, preflight._DYNAMIC_AMBIGUOUS
                )
            return preflight._dynamic_mapping_binding(keys, values)
        if isinstance(node, ast.Call):
            callee = self._expression_binding(node.func, environment, module, stack)
            if preflight._is_unresolved_importer_binding(callee):
                origins = (
                    set(preflight._dynamic_importer_origins(callee))
                    | set(preflight._dynamic_unresolved_importer_origins(callee))
                    | set(preflight._dynamic_import_namespace_origins(callee))
                )
                return preflight._dynamic_unresolved_importer_binding(
                    sorted(origins),
                    name=callee.name,
                )
            if callee.kind == "other" and callee.origin_name is not None:
                return self._source_class_instance_binding(
                    node,
                    callee.origin_name,
                    environment,
                    module,
                    stack,
                )
            if (
                callee.kind == "callable"
                and callee.name == preflight._DYNAMIC_LAZY_EXPORT_RESOLVER_FQN
            ):
                return self._resolve_lazy_export_call(node, environment, module, stack)
            if callee.kind == "callable" and callee.name == "mapping.get":
                mapping = callee.receiver
                source_owned_map = (
                    mapping is not None
                    and mapping.kind == "mapping"
                    and mapping.grouped_string_map is not None
                    and self._source_literal_mapping_is_current(mapping)
                )
                if (
                    mapping is None
                    or mapping.kind != "mapping"
                    or (not mapping.immutable and not source_owned_map)
                    or len(node.args) not in {1, 2}
                    or node.keywords
                ):
                    return preflight._DYNAMIC_AMBIGUOUS
                key = self._expression_binding(node.args[0], environment, module, stack)
                default = (
                    self._expression_binding(node.args[1], environment, module, stack)
                    if len(node.args) == 2
                    else preflight._DYNAMIC_NONE
                )
                result = preflight._dynamic_mapping_lookup(mapping, key, default=default)
                return (
                    preflight._DYNAMIC_AMBIGUOUS
                    if result.kind in {"unknown", "ambiguous"}
                    else result
                )
            if callee.kind == "callable" and callee.name == "importlib.import_module":
                if len(node.args) != 1 or node.keywords:
                    return preflight._DYNAMIC_AMBIGUOUS
                module_name = self._expression_binding(node.args[0], environment, module, stack)
                if module_name.kind != "string" or module_name.name is None:
                    return preflight._DYNAMIC_AMBIGUOUS
                return self.import_binding(module_name.name, None, stack=stack)
            if callee.kind == "callable" and callee.name == "builtins.getattr":
                if len(node.args) < 2:
                    return preflight._DYNAMIC_AMBIGUOUS
                base = self._expression_binding(node.args[0], environment, module, stack)
                name = self._expression_binding(node.args[1], environment, module, stack)
                if (
                    base.kind == "module"
                    and base.name is not None
                    and name.kind == "string"
                    and name.name is not None
                ):
                    return self.import_binding(base.name, name.name, stack=stack)
                if base.kind in {"unknown", "ambiguous"}:
                    if preflight._is_guarded_importer_binding(base):
                        origins = (
                            set(preflight._dynamic_importer_origins(base))
                            | set(preflight._dynamic_unresolved_importer_origins(base))
                            | set(preflight._dynamic_import_namespace_origins(base))
                        )
                        return preflight._dynamic_unresolved_importer_binding(
                            sorted(origins),
                            name=base.name,
                        )
                    return preflight._DYNAMIC_AMBIGUOUS
                return preflight._DYNAMIC_OTHER
            if (
                callee.kind == "callable"
                and callee.name == "types.MappingProxyType"
                and len(node.args) == 1
                and not node.keywords
            ):
                mapping = self._expression_binding(node.args[0], environment, module, stack)
                if mapping.kind in {"unknown", "ambiguous"}:
                    # Preserve an already uncertain binding and its known provenance.
                    # A fresh comprehension may be intentionally opaque data; it is
                    # not proof of a mutable mapping that carries an importer.
                    return mapping
                if (
                    not isinstance(node.args[0], ast.Dict)
                    and not mapping.immutable
                    and mapping.kind == "mapping"
                ):
                    return preflight._dynamic_join_with_guarded_origin(
                        (mapping,),
                        preflight._dynamic_unresolved_importer_binding(
                            ("mutable-mapping-proxy-source",)
                        ),
                    )
                return preflight._dynamic_immutable_literal_mapping_binding(mapping)
            return preflight._DYNAMIC_AMBIGUOUS
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self._expression_binding(node.left, environment, module, stack)
            right = self._expression_binding(node.right, environment, module, stack)
            if (
                left.kind == right.kind == "string"
                and left.name is not None
                and right.name is not None
            ):
                combined = left.name + right.name
                if len(combined) <= 4096:
                    return preflight._dynamic_string_binding(combined)
            return preflight._DYNAMIC_AMBIGUOUS
        if isinstance(node, ast.Subscript):
            mapping = self._expression_binding(node.value, environment, module, stack)
            key = self._expression_binding(node.slice, environment, module, stack)
            if (
                mapping.grouped_string_map is not None
                and not self._source_literal_mapping_is_current(mapping)
            ):
                return preflight._DYNAMIC_AMBIGUOUS
            result = preflight._dynamic_mapping_lookup(mapping, key)
            return (
                preflight._DYNAMIC_AMBIGUOUS if result.kind in {"unknown", "ambiguous"} else result
            )
        return preflight._DYNAMIC_AMBIGUOUS
