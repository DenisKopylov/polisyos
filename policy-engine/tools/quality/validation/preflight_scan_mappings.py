"""Track mapping updates and module namespaces in the import scanner."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_scan_source import _DynamicImportSourceScanner


def _module_registry_lookup_result(
    self: _DynamicImportSourceScanner,
    mapping: preflight._DynamicImportBinding,
    key: preflight._DynamicImportBinding,
    result: preflight._DynamicImportBinding,
) -> preflight._DynamicImportBinding:
    """Retain exact or unresolved sys.modules selection through lookup."""
    from tools.quality.validation import decomposition_preflight as preflight

    origins = set(mapping.module_registry_origins)
    if mapping.origin_name == "sys.modules":
        origins.add("sys.modules")
    if not origins:
        return result

    candidates = preflight._dynamic_binding_alternatives(key)
    names: tuple[str, ...] | None
    if candidates is None:
        names = None
    else:
        selected_names: set[str] = set()
        for candidate in candidates:
            key_known, key_value = preflight._dynamic_binding_literal_key_value(candidate)
            if not key_known or not isinstance(key_value, str):
                names = None
                break
            selected_names.add(key_value)
        else:
            names = tuple(sorted(selected_names))

    if (
        names is not None
        and len(names) == 1
        and self.source_bindings is not None
        and names[0] in self.source_bindings.module_paths
    ):
        result = preflight._DynamicImportBinding("module", names[0])
    return replace(
        result,
        module_registry_origins=tuple(sorted(origins)),
        module_registry_names=names,
        module_registry_complete=mapping.module_registry_complete,
    )


def _invalidate_mutable_mapping_aliases(
    self: _DynamicImportSourceScanner,
    mapping: preflight._DynamicImportBinding,
    environment: Mapping[str, preflight._DynamicImportBinding],
    *,
    include_namespace: bool = False,
) -> None:
    if (
        mapping.kind != "mapping" and not (include_namespace and mapping.kind == "namespace")
    ) or mapping.immutable:
        return
    if mapping.kind == "mapping" and self.source_bindings is not None:
        self.source_bindings.record_source_mapping_effect(mapping)
    target_environments = [environment, self._module_environment]
    if self._active_module_environment is not None:
        target_environments.append(self._active_module_environment)
    seen: set[int] = set()
    for target in target_environments:
        if id(target) in seen or not isinstance(target, dict):
            continue
        seen.add(id(target))
        for name, existing in tuple(target.items()):
            if existing == mapping:
                target[name] = self._unknown_binding(name)


def _invalidate_unmodeled_source_mapping_inputs(
    self: _DynamicImportSourceScanner,
    bindings: Iterable[preflight._DynamicImportBinding],
    environment: Mapping[str, preflight._DynamicImportBinding],
    *,
    include_namespace: bool = False,
) -> None:
    """Record map effects before a lossy transfer drops nested input identity."""
    from tools.quality.validation import decomposition_preflight as preflight

    seen: set[int] = set()
    for binding in bindings:
        for nested in preflight._dynamic_binding_nodes(binding):
            identity = id(nested)
            if identity in seen:
                continue
            seen.add(identity)
            if nested.kind == "mapping" or (include_namespace and nested.kind == "namespace"):
                self._invalidate_mutable_mapping_aliases(
                    nested,
                    environment,
                    include_namespace=include_namespace,
                )


def _update_local_mapping_slot(
    self: _DynamicImportSourceScanner,
    target: ast.Subscript,
    mapping: preflight._DynamicImportBinding,
    key: preflight._DynamicImportBinding,
    value: preflight._DynamicImportBinding,
    environment: dict[str, preflight._DynamicImportBinding],
    *,
    delete: bool = False,
    source_group_write: bool = False,
) -> bool:
    """Model an exact slot update on a complete local mapping binding."""
    from tools.quality.validation import decomposition_preflight as preflight

    if (
        not isinstance(target.value, ast.Name)
        or mapping.kind != "mapping"
        or (mapping.origin_name is not None and not source_group_write)
        or mapping.immutable
        or mapping.items is None
        or mapping.values is None
        or environment.get(target.value.id) is not mapping
        or len(mapping.items) != len(mapping.values)
    ):
        return False
    key_known, _ = preflight._dynamic_binding_literal_key_value(key)
    if not key_known or any(
        not preflight._dynamic_binding_literal_key_value(registered_key)[0]
        for registered_key in mapping.items
    ):
        return False
    matches = [
        index
        for index, registered_key in enumerate(mapping.items)
        if preflight._dynamic_keys_equal_exact(key, registered_key)
    ]
    if len(matches) > 1:
        return False

    keys = list(mapping.items)
    values = list(mapping.values)
    if delete:
        if not matches:
            return False
        del keys[matches[0]]
        del values[matches[0]]
    elif matches:
        values[matches[0]] = value
    else:
        if len(keys) >= preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT:
            return False
        keys.append(key)
        values.append(value)

    updated = preflight._dynamic_mapping_binding(keys, values, guarded=mapping.guarded)
    if source_group_write:
        updated = replace(
            updated,
            origin_name=mapping.origin_name,
            mapping_allocation=mapping.mapping_allocation,
        )
    memo: dict[int, tuple[preflight._DynamicImportBinding, bool]] = {id(mapping): (updated, True)}

    def replace_container_reference(
        binding: preflight._DynamicImportBinding,
    ) -> tuple[preflight._DynamicImportBinding, bool]:
        cached = memo.get(id(binding))
        if cached is not None:
            return cached
        memo[id(binding)] = (binding, False)
        if binding.kind in {"mapping", "namespace", "object", "sequence", "iterable", "union"}:
            old_items = binding.items
            new_items = old_items
            changed = False
            if old_items is not None:
                replaced_items = tuple(replace_container_reference(item) for item in old_items)
                new_items = tuple(item for item, _ in replaced_items)
                changed = any(item_changed for _, item_changed in replaced_items)
            old_values = binding.values
            new_values = old_values
            if old_values is not None and binding.kind in {"mapping", "namespace", "object"}:
                replaced_values = tuple(replace_container_reference(item) for item in old_values)
                new_values = tuple(item for item, _ in replaced_values)
                changed = changed or any(item_changed for _, item_changed in replaced_values)
            old_element = binding.element
            new_element = old_element
            if old_element is not None and binding.kind in {"sequence", "iterable"}:
                new_element, element_changed = replace_container_reference(old_element)
                changed = changed or element_changed
            result = (
                replace(binding, items=new_items, values=new_values, element=new_element)
                if changed
                else binding
            )
            memo[id(binding)] = (result, changed)
            return result, changed
        return binding, False

    targets: list[dict[str, preflight._DynamicImportBinding]] = [
        environment,
        self._module_environment,
    ]
    if self._active_module_environment is not None:
        targets.append(self._active_module_environment)
    seen_targets: set[int] = set()
    for target_environment in targets:
        if id(target_environment) in seen_targets:
            continue
        seen_targets.add(id(target_environment))
        for name, existing in tuple(target_environment.items()):
            replacement, changed = replace_container_reference(existing)
            if changed:
                target_environment[name] = replacement
    return True


def _module_namespace_owner_resolution(
    self: _DynamicImportSourceScanner,
    binding: preflight._DynamicImportBinding,
    scope_info: Mapping[str, set[str]],
) -> preflight._DynamicNamespaceOwnerResolution:
    from tools.quality.validation import decomposition_preflight as preflight

    if binding.origin_name == "scope:globals":
        return preflight._DynamicNamespaceOwnerResolution(
            "selected", binding.globals_owner or self.module_name
        )
    if binding.origin_name == "scope:locals":
        if scope_info is self._module_scope_info:
            return preflight._DynamicNamespaceOwnerResolution("selected", self.module_name)
        return preflight._DynamicNamespaceOwnerResolution("not_namespace")
    if binding.origin_name is not None and binding.origin_name.startswith("module_namespace:"):
        module = binding.origin_name.removeprefix("module_namespace:")
        if self.source_bindings is not None and module in self.source_bindings.module_paths:
            return preflight._DynamicNamespaceOwnerResolution("selected", module)
        return preflight._DynamicNamespaceOwnerResolution("nonselected", module)
    if binding.kind == "module" and binding.name is not None:
        if self.source_bindings is not None and binding.name in self.source_bindings.module_paths:
            return preflight._DynamicNamespaceOwnerResolution("selected", binding.name)
        return preflight._DynamicNamespaceOwnerResolution("nonselected", binding.name)
    if binding.module_registry_origins:
        names = binding.module_registry_names
        if not binding.module_registry_complete or names is None:
            return preflight._DynamicNamespaceOwnerResolution("unresolved")
        if not names:
            return preflight._DynamicNamespaceOwnerResolution("not_namespace")
        selected_names = {
            name
            for name in names
            if self.source_bindings is not None and name in self.source_bindings.module_paths
        }
        if len(names) == 1 and selected_names:
            return preflight._DynamicNamespaceOwnerResolution(
                "selected",
                next(iter(selected_names)),
            )
        if len(names) == 1 and names[0] in preflight._DYNAMIC_LRU_CACHE_MODULES:
            return preflight._DynamicNamespaceOwnerResolution("nonselected", names[0])
        if selected_names or preflight._DYNAMIC_LRU_CACHE_MODULES.intersection(names):
            return preflight._DynamicNamespaceOwnerResolution("unresolved")
        return preflight._DynamicNamespaceOwnerResolution("nonselected")
    return preflight._DynamicNamespaceOwnerResolution("not_namespace")


def _module_namespace_owner(
    self: _DynamicImportSourceScanner,
    binding: preflight._DynamicImportBinding,
    scope_info: Mapping[str, set[str]],
) -> str | None:
    """Return a selected owner and refuse reached unresolved registry owners."""
    from tools.quality.validation import decomposition_preflight as preflight

    resolution = self._module_namespace_owner_resolution(binding, scope_info)
    if resolution.kind == "unresolved" and (
        self._module_execution_active or self._active_module_function_stack
    ):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}: reached module namespace write has an unresolved "
            "sys.modules owner"
        )
    if resolution.kind in {"selected", "nonselected"}:
        return resolution.module
    return None


def _module_namespace_write(
    self: _DynamicImportSourceScanner,
    module: str,
    name: str | None,
    value: preflight._DynamicImportBinding | None,
) -> bool:
    """Transfer one reached namespace write or retain a bounded cross-module effect."""
    from tools.quality.validation import decomposition_preflight as preflight

    if not (self._module_execution_active or self._active_module_function_stack):
        return False
    if self.source_bindings is None:
        return False
    if module == "sys.modules" or (module == "sys" and name in {None, "modules"}):
        for provider in preflight._DYNAMIC_LRU_CACHE_MODULES:
            if module == "sys" or name is None or name == provider:
                self.source_bindings.record_module_namespace_write(provider, None)
        if module == "sys.modules":
            return True
    if module not in self.source_bindings.module_paths:
        self.source_bindings.record_module_namespace_write(module, name)
        return True
    execution_root = (
        self._source_function_module_stack[0]
        if self._source_function_module_stack
        else self.module_name
    )
    if module != execution_root or module != self.module_name:
        self.source_bindings.record_module_namespace_write(module, name)
        return True
    if name is None:
        self._module_namespace_complete = False
        return True
    target_environment = self._active_module_environment or self._module_environment
    self._module_namespace_written_names.add(name)
    self._bind_name(
        name,
        value if value is not None else self._unknown_binding(name),
        target_environment,
        self._module_scope_info,
    )
    return True


def _record_module_namespace_mapping_update(
    self: _DynamicImportSourceScanner,
    module: str,
    update: preflight._DynamicImportBinding,
    expression: ast.expr,
) -> None:
    """Record exact namespace keys only from proof-preserving finite updates."""
    from tools.quality.validation import decomposition_preflight as preflight

    alternatives = update.items if update.kind == "union" else (update,)
    if alternatives is None:
        self._module_namespace_write(module, None, None)
        return

    direct_dict = isinstance(expression, ast.Dict) and all(
        key is not None for key in expression.keys
    )
    direct_set = isinstance(expression, ast.Set)
    entries: list[tuple[preflight._DynamicImportBinding, preflight._DynamicImportBinding]] = []
    for alternative in alternatives:
        if alternative.kind == "mapping":
            if (
                not direct_dict
                or alternative.items is None
                or alternative.values is None
                or len(alternative.items) != len(alternative.values)
            ):
                self._module_namespace_write(module, None, None)
                return
            entries.extend(zip(alternative.items, alternative.values, strict=True))
            continue
        if alternative.kind in {"sequence", "iterable"} and alternative.items is not None:
            immutable_tuple = (
                alternative.kind == "sequence"
                and alternative.sequence_type == "tuple"
                and alternative.immutable
            )
            fresh_set = direct_set and alternative.kind == "iterable"
            if not immutable_tuple and not fresh_set:
                self._module_namespace_write(module, None, None)
                return
            for pair in alternative.items:
                if (
                    pair.kind != "sequence"
                    or pair.sequence_type != "tuple"
                    or not pair.immutable
                    or pair.items is None
                    or len(pair.items) != 2
                ):
                    self._module_namespace_write(module, None, None)
                    return
                entries.append((pair.items[0], pair.items[1]))
            continue
        self._module_namespace_write(module, None, None)
        return

    for key, value in entries:
        key_known, key_value = preflight._dynamic_binding_literal_key_value(key)
        if not key_known:
            self._module_namespace_write(module, None, None)
            return
        if isinstance(key_value, str):
            self._module_namespace_write(module, key_value, value)


def _record_module_registry_mutator(
    self: _DynamicImportSourceScanner,
    method: str | None,
    node: ast.Call,
    arguments: Sequence[preflight._DynamicImportBinding],
) -> None:
    """Record which cache-provider entries a reached registry mutation can replace."""
    from tools.quality.validation import decomposition_preflight as preflight

    registry = "sys.modules"
    if method == "mapping.update" and len(node.args) <= 1:
        if node.args:
            self._record_module_namespace_mapping_update(registry, arguments[0], node.args[0])
        for keyword, value in zip(node.keywords, arguments[len(node.args) :], strict=True):
            if keyword.arg is None:
                self._record_module_namespace_mapping_update(registry, value, keyword.value)
            else:
                self._module_namespace_write(registry, keyword.arg, value)
        return
    key_name = None
    if method in {"mapping.pop", "mapping.setdefault"} and node.args:
        known, key = preflight._dynamic_binding_literal_key_value(arguments[0])
        if known and isinstance(key, str):
            key_name = key
    self._module_namespace_write(registry, key_name, None)


def _native_module_values_snapshot_operand(
    self: _DynamicImportSourceScanner,
    node: ast.Call,
    callee: preflight._DynamicImportBinding,
    environment: Mapping[str, preflight._DynamicImportBinding],
    scope_info: Mapping[str, set[str]],
) -> ast.Call | None:
    """Identify an immediate native list copy of the selected module dictionary values."""
    from tools.quality.validation import decomposition_preflight as preflight

    if callee.kind != "callable" or callee.name != "builtins.list":
        return None
    match node:
        case ast.Call(
            func=ast.Name(id="list"),
            args=[
                ast.Call(
                    func=ast.Attribute(
                        value=ast.Call(func=ast.Name(id="globals"), args=[], keywords=[]),
                        attr="values",
                    ),
                    args=[],
                    keywords=[],
                ) as operand
            ],
            keywords=[],
        ):
            if (
                self._active_tree_is_selected
                and self._module_execution_active
                and scope_info is self._module_scope_info
                and not self._source_code_depth
                and not self._active_module_function_stack
                and self.module_name is not None
                and self._lookup("globals", environment)
                == preflight._dynamic_builtin_binding("globals")
                and self._passive_native_names_unchanged(self.module_name, "globals", "list")
                and self._passive_native_names_unchanged("builtins", "globals", "list")
            ):
                return operand
    return None


def _replace_source_owned_mapping(
    self: _DynamicImportSourceScanner,
    previous: preflight._DynamicImportBinding,
    updated: preflight._DynamicImportBinding,
    environment: dict[str, preflight._DynamicImportBinding],
) -> None:
    """Project an in-place write to bindings holding this exact allocation."""
    environments = (environment, self._module_environment, self._active_module_environment)
    seen: set[int] = set()
    for target_environment in environments:
        if target_environment is None or id(target_environment) in seen:
            continue
        seen.add(id(target_environment))
        for name, existing in target_environment.items():
            if existing is previous or (
                previous.mapping_allocation is not None
                and existing.mapping_allocation == previous.mapping_allocation
                and existing == previous
            ):
                target_environment[name] = updated


def _apply_source_grouped_map_initializer(
    self: _DynamicImportSourceScanner,
    initializer: preflight._DynamicGroupedMapInitializer,
    environment: dict[str, preflight._DynamicImportBinding],
    scope_info: Mapping[str, set[str]],
) -> bool:
    """Retain the ordered source groups and resolve only a demanded export."""
    from tools.quality.validation import decomposition_preflight as preflight

    if (
        self.source_bindings is None
        or self.module_name is None
        or scope_info is not self._module_scope_info
        or not self._module_execution_active
        or not self._module_namespace_complete
        or self._active_module_function_stack
    ):
        return False
    groups = self._lookup(initializer.groups, environment)
    exports = self._lookup(initializer.exports, environment)
    groups_origin = f"{self.module_name}.{initializer.groups}"
    exports_origin = f"{self.module_name}.{initializer.exports}"
    if (
        groups.kind != "mapping"
        or groups.guarded
        or groups.origin_name != groups_origin
        or groups.mapping_allocation is None
        or groups.values is None
        or exports.kind != "mapping"
        or exports.guarded
        or exports.origin_name != exports_origin
        or exports.mapping_allocation is None
        or exports.items != ()
        or exports.values != ()
        or not self.source_bindings._source_mapping_origin_is_unchanged(groups_origin)
        or not self.source_bindings._source_mapping_origin_is_unchanged(exports_origin)
    ):
        return False
    suffixes = preflight._dynamic_string_items(groups.items)
    if suffixes is None or len(suffixes) != len(groups.values):
        return False
    grouped: dict[str, tuple[tuple[str, ...], preflight._DynamicImportBinding]] = {}
    for suffix, value in zip(suffixes, groups.values, strict=True):
        names = preflight._dynamic_group_names(value)
        if names is None or not preflight._dynamic_relative_group(suffix):
            return False
        grouped[suffix] = names, value
    route_groups = tuple(
        (self.module_name + suffix, names) for suffix, (names, _) in grouped.items()
    )
    self._replace_source_owned_mapping(
        exports,
        replace(
            exports,
            items=None,
            values=None,
            grouped_string_map=preflight._DynamicGroupedStringMap(groups_origin, route_groups),
        ),
        environment,
    )
    if grouped:
        last_suffix = next(reversed(grouped))
        self._bind_name(
            initializer.suffix,
            preflight._dynamic_string_binding(last_suffix),
            environment,
            scope_info,
        )
        self._bind_name(
            initializer.names,
            grouped[last_suffix][1],
            environment,
            scope_info,
        )
        self._bind_name(
            initializer.module_name,
            preflight._dynamic_string_binding(self.module_name + last_suffix),
            environment,
            scope_info,
        )
        last_symbol = next((names[-1] for _, names in reversed(route_groups) if names), None)
        if last_symbol is not None:
            self._bind_name(
                initializer.symbol,
                preflight._dynamic_string_binding(last_symbol),
                environment,
                scope_info,
            )
    return True


def _apply_source_grouped_map_update(
    self: _DynamicImportSourceScanner,
    node: ast.Call,
    receiver: preflight._DynamicImportBinding,
    update: preflight._DynamicImportBinding,
    environment: dict[str, preflight._DynamicImportBinding],
) -> bool:
    """Apply an exact literal string override to its live owner map."""
    from tools.quality.validation import decomposition_preflight as preflight

    grouped = receiver.grouped_string_map
    expression = node.args[0]
    if (
        grouped is None
        or self.source_bindings is None
        or self.module_name is None
        or not self._active_tree_is_selected
        or not isinstance(node.func, ast.Attribute)
        or not isinstance(node.func.value, ast.Name)
        or receiver.origin_name != f"{self.module_name}.{node.func.value.id}"
        or not isinstance(expression, ast.Dict)
        or any(
            not isinstance(item, ast.Constant) or not isinstance(item.value, str)
            for item in (*expression.keys, *expression.values)
        )
        or not self.source_bindings._source_mapping_origin_is_unchanged(grouped.group_origin)
    ):
        return False
    names = preflight._dynamic_string_items(update.items)
    modules = preflight._dynamic_string_items(update.values)
    if (
        names is None
        or modules is None
        or len(names) != len(modules)
        or any(
            not module.startswith(self.module_name + ".")
            or not preflight._dynamic_relative_group(module.removeprefix(self.module_name))
            for module in modules
        )
    ):
        return False
    overrides = dict(grouped.overrides)
    overrides.update(zip(names, modules, strict=True))
    self._replace_source_owned_mapping(
        receiver,
        replace(
            receiver,
            grouped_string_map=replace(grouped, overrides=tuple(overrides.items())),
        ),
        environment,
    )
    return True


def _source_lazy_export_comprehension_value(node: ast.AST) -> bool:
    """Return whether a comprehension value uses only finite literal bindings."""
    from tools.quality.validation import decomposition_preflight as preflight

    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.Name):
        return isinstance(node.ctx, ast.Load)
    if isinstance(node, ast.Tuple):
        return all(
            preflight._DynamicImportSourceScanner._source_lazy_export_comprehension_value(item)
            for item in node.elts
        )
    return False


def _source_lazy_export_update_entries(
    self: _DynamicImportSourceScanner,
    expression: ast.expr,
    expression_binding: preflight._DynamicImportBinding,
    environment: Mapping[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
) -> tuple[tuple[str, tuple[str, str]], ...] | None:
    """Resolve one finite mapping update used to build a source-owned lazy map."""
    from tools.quality.validation import decomposition_preflight as preflight

    if isinstance(expression, ast.Dict):
        return preflight._dynamic_source_lazy_export_map_entries(expression_binding)
    if not isinstance(expression, ast.DictComp):
        return None
    if (
        len(expression.generators) != 1
        or expression.generators[0].is_async
        or expression.generators[0].ifs
        or not self._source_lazy_export_comprehension_value(expression.key)
        or not self._source_lazy_export_comprehension_value(expression.value)
    ):
        return None
    generator = expression.generators[0]
    iterable = self._expression_binding(
        generator.iter,
        dict(environment),
        pending,
        scope_info,
    )
    if (
        iterable.kind not in {"sequence", "iterable"}
        or iterable.items is None
        or iterable.guarded
        or len(iterable.items) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT
    ):
        return None
    local_scope: dict[str, set[str]] = {
        "globals": set(),
        "nonlocals": set(),
        "_effectful": set(),
    }
    items: dict[str, tuple[str, str]] = {}
    for item in iterable.items:
        if item.kind in {"unknown", "ambiguous"} or item.guarded:
            return None
        local_environment = dict(environment)
        self._assign_target(
            generator.target,
            item,
            local_environment,
            pending,
            local_scope,
        )
        key_binding = self._expression_binding(
            expression.key,
            local_environment,
            pending,
            local_scope,
        )
        value_binding = self._expression_binding(
            expression.value,
            local_environment,
            pending,
            local_scope,
        )
        entry = preflight._dynamic_source_lazy_export_map_entries(
            preflight._dynamic_mapping_binding((key_binding,), (value_binding,))
        )
        if entry is None or len(entry) != 1:
            return None
        items[entry[0][0]] = entry[0][1]
        if len(items) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT:
            return None
    return tuple(items.items())


def _apply_source_lazy_export_map_update(
    self: _DynamicImportSourceScanner,
    node: ast.Call,
    callee: preflight._DynamicImportBinding,
    argument_bindings: Sequence[preflight._DynamicImportBinding],
    environment: dict[str, preflight._DynamicImportBinding],
    scope_info: Mapping[str, set[str]],
) -> bool:
    """Replay a finite statement-local update of a source-owned export map."""
    from tools.quality.validation import decomposition_preflight as preflight

    receiver = callee.receiver
    if (
        receiver is None
        or not preflight._dynamic_is_source_lazy_export_map_binding(
            receiver,
            self.source_bindings._selected_source_module_names()
            if self.source_bindings is not None
            else (),
        )
        or receiver.origin_name is None
        or receiver.mapping_allocation is None
        or receiver.origin_name.rpartition(".")[0] != self.module_name
        or self.source_bindings is None
        or self.module_name is None
        or scope_info is not self._module_scope_info
        or not self._module_execution_active
        or self._active_module_function_stack
        or id(node) not in self._module_initializer_call_ids
        or receiver.origin_name in self.source_bindings._source_mapping_effects
        or not isinstance(node.func, ast.Attribute)
        or node.func.attr != "update"
        or len(node.args) != 1
        or node.keywords
        or (argument_bindings and len(argument_bindings) != 1)
        or isinstance(node.args[0], ast.Starred)
    ):
        return False
    update_binding = argument_bindings[0] if argument_bindings else preflight._DYNAMIC_UNKNOWN
    if receiver.grouped_string_map is not None:
        return self._apply_source_grouped_map_update(node, receiver, update_binding, environment)
    if environment.get("__getattr__", self._unknown_binding("__getattr__")).kind == (
        "source_function"
    ):
        return False
    current_entries = preflight._dynamic_source_lazy_export_map_entries(receiver)
    if current_entries is None:
        return False
    update_entries = self._source_lazy_export_update_entries(
        node.args[0],
        update_binding,
        environment,
        [],
        scope_info,
    )
    if update_entries is None:
        return False
    merged = dict(current_entries)
    merged.update(update_entries)
    if len(merged) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT:
        return False
    updated = replace(
        preflight._dynamic_mapping_binding(
            tuple(preflight._dynamic_string_binding(key) for key in merged),
            tuple(
                preflight._dynamic_sequence_binding(
                    (
                        preflight._dynamic_string_binding(module_name),
                        preflight._dynamic_string_binding(symbol),
                    ),
                    sequence_type="tuple",
                )
                for module_name, symbol in merged.values()
            ),
        ),
        origin_name=receiver.origin_name,
        mapping_allocation=receiver.mapping_allocation,
    )
    self._replace_source_owned_mapping(receiver, updated, environment)
    return True
