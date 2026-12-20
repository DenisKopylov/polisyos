"""Track name bindings, assignments, and guarded provenance in the import scanner."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_scan_source import _DynamicImportSourceScanner


def _invalidate_type_checking_modules(
    self: _DynamicImportSourceScanner,
    modules: set[str],
    environment: dict[str, preflight._DynamicImportBinding],
) -> None:
    from tools.quality.validation import decomposition_preflight as preflight

    if not modules:
        return
    self._type_checking_invalidated_modules.update(modules)
    for target_environment in (environment, self._module_environment):
        for name, binding in tuple(target_environment.items()):
            if preflight._dynamic_type_checking_module_owner(binding) in modules:
                target_environment[name] = self._unknown_binding(name)


def _invalidate_type_checking_namespace_bindings(
    self: _DynamicImportSourceScanner,
    environment: dict[str, preflight._DynamicImportBinding],
) -> None:
    from tools.quality.validation import decomposition_preflight as preflight

    self._type_checking_namespace_unknown = True
    self._type_checking_invalidated_modules.update(preflight._DYNAMIC_TYPE_CHECKING_MODULES)
    for target_environment in (environment, self._module_environment):
        for name, binding in tuple(target_environment.items()):
            if preflight._dynamic_type_checking_kind(binding) is not None:
                target_environment[name] = self._unknown_binding(name)


def _type_checking_bindings(
    self: _DynamicImportSourceScanner, environment: Mapping[str, preflight._DynamicImportBinding]
) -> dict[str, str]:
    from tools.quality.validation import decomposition_preflight as preflight

    return {
        name: kind
        for name, binding in environment.items()
        if (kind := preflight._dynamic_type_checking_kind(binding)) is not None
    }


def _bind_name(
    self: _DynamicImportSourceScanner,
    name: str,
    value: preflight._DynamicImportBinding,
    environment: dict[str, preflight._DynamicImportBinding],
    scope_info: Mapping[str, set[str]],
) -> None:
    from tools.quality.validation import decomposition_preflight as preflight

    module_target = scope_info is self._module_scope_info or name in scope_info.get(
        "globals", set()
    )
    if preflight._dynamic_type_checking_kind(value) is not None:
        effectful = scope_info.get("_effectful", set())
        if name in effectful or (module_target and name in self._module_possible_rebindings):
            value = self._unknown_binding(name)
    if module_target:
        self._note_importer_binding_write(
            name,
            environment.get(name, self._unknown_binding(name)),
            value,
        )
    environment[name] = value


def _note_importer_binding_write(
    self: _DynamicImportSourceScanner,
    name: str,
    prior: preflight._DynamicImportBinding,
    value: preflight._DynamicImportBinding,
) -> None:
    """Track module/global stores that can change guarded importer resolution."""
    from tools.quality.validation import decomposition_preflight as preflight

    prior_has_importer_identity = preflight._is_guarded_importer_binding(prior) or bool(
        preflight._dynamic_import_namespace_origins(prior)
    )
    value_has_importer_identity = preflight._is_guarded_importer_binding(value) or bool(
        preflight._dynamic_import_namespace_origins(value)
    )
    if (
        name not in preflight._DYNAMIC_IMPORT_GUARDED_ROOTS
        and name not in self._observed_importer_binding_names
        and not prior_has_importer_identity
        and not value_has_importer_identity
    ):
        return
    if prior != value and prior_has_importer_identity:
        self._importer_binding_mutations[name] = self._importer_binding_mutations.get(name, 0) + 1
    self._observed_importer_binding_names.add(name)
    self._importer_binding_revisions[name] = self._importer_binding_revisions.get(name, 0) + 1


def _register_deferred_scope_effects(
    self: _DynamicImportSourceScanner,
    global_writes: set[str],
    nonlocal_writes: set[str],
    environment: dict[str, preflight._DynamicImportBinding],
    scope_info: Mapping[str, set[str]],
    closure_env: Mapping[str, preflight._DynamicImportBinding],
) -> None:
    """Make any cross-scope rebinding of a proven TYPE_CHECKING value unknown."""
    from tools.quality.validation import decomposition_preflight as preflight

    self._module_possible_rebindings.update(global_writes)
    for name in global_writes:
        module_value = self._module_environment.get(name, self._unknown_binding(name))
        if preflight._dynamic_type_checking_kind(module_value) is not None:
            unknown = self._unknown_binding(name)
            self._note_importer_binding_write(name, module_value, unknown)
            self._module_environment[name] = unknown
            if scope_info is self._module_scope_info or name in scope_info.get("globals", set()):
                environment[name] = self._unknown_binding(name)

    effectful = scope_info.get("_effectful")
    if isinstance(effectful, set):
        effectful.update(nonlocal_writes)
    nonlocal_environment = closure_env if "_class" in scope_info else environment
    for name in nonlocal_writes:
        value = nonlocal_environment.get(name, self._unknown_binding(name))
        if preflight._dynamic_type_checking_kind(value) is not None:
            if isinstance(nonlocal_environment, dict):
                nonlocal_environment[name] = self._unknown_binding(name)
            if "_class" not in scope_info and name in environment:
                environment[name] = self._unknown_binding(name)


def _unknown_binding(_name: str) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    return preflight._DYNAMIC_UNKNOWN


def _unmodeled_operator_result(
    self: _DynamicImportSourceScanner,
    node: ast.AST,
    operands: Sequence[preflight._DynamicImportBinding],
) -> preflight._DynamicImportBinding:
    """Refuse implicit opaque dispatch during protected body transfer."""
    from tools.quality.validation import decomposition_preflight as preflight

    if self._source_code_depth:
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: reconstructed source invocation "
            "reaches opaque operator dispatch"
        )
    return preflight._dynamic_join_with_guarded_origin(
        operands, replace(preflight._DYNAMIC_AMBIGUOUS, callable_result_unresolved=True)
    )


def _reject_guarded_escape(
    self: _DynamicImportSourceScanner,
    binding: preflight._DynamicImportBinding,
    node: ast.AST,
    boundary: str,
) -> None:
    from tools.quality.validation import decomposition_preflight as preflight

    self._invalidate_source_function_code((binding,))
    if preflight._is_guarded_importer_binding(binding) or preflight._dynamic_has_guarded_payload(
        binding
    ):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{getattr(node, 'lineno', 1)}: guarded importer value "
            f"escapes through {boundary}; value flow at this boundary is unsupported"
        )


def _lookup(
    self: _DynamicImportSourceScanner,
    name: str,
    environment: Mapping[str, preflight._DynamicImportBinding],
) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    if name in environment:
        return environment[name]
    if name == "__name__" and self.module_name is not None:
        return preflight._dynamic_string_binding(self.module_name)
    if name == "__builtins__" and self._active_code_builtins is not None:
        return preflight._dynamic_builtin_dual_namespace_binding()
    if self._active_code_builtins is not None:
        return preflight._dynamic_mapping_lookup(
            self._active_code_builtins,
            preflight._dynamic_string_binding(name),
            default=preflight._DYNAMIC_OTHER,
        )
    if name == "__import__":
        return preflight._DynamicImportBinding("callable", "__import__", guarded=True)
    if name == "__builtins__":
        return preflight._dynamic_builtin_dual_namespace_binding()
    if name in {
        "eval",
        "exec",
        "getattr",
        "globals",
        "locals",
        "setattr",
        "delattr",
        *preflight._DYNAMIC_ITERABLE_CONSTRUCTORS,
        *preflight._DYNAMIC_CAPABILITY_PREDICATES,
        "type",
        "vars",
        "int",
        "float",
        "str",
        "bytes",
        "bool",
        "dict",
        "object",
    }:
        return preflight._dynamic_builtin_binding(name)
    return preflight._DYNAMIC_OTHER


def _invalidate_source_function_code(
    self: _DynamicImportSourceScanner,
    bindings: Iterable[preflight._DynamicImportBinding],
) -> None:
    """Invalidate mutable function identities at any unsupported exposure or mutation."""
    from tools.quality.validation import decomposition_preflight as preflight

    self._invalidated_function_code.update(
        item.origin_name
        for binding in bindings
        for item in preflight._dynamic_binding_nodes(binding)
        if item.kind in {"source_function", "source_method"} and item.origin_name is not None
    )


def _has_current_stdlib_cache_wrapper(
    self: _DynamicImportSourceScanner, binding: preflight._DynamicImportBinding
) -> bool:
    """Check a witnessed module-local wrapper before observing its native methods."""
    from tools.quality.validation import decomposition_preflight as preflight

    origin = binding.origin_name
    if (
        binding.kind != "source_function"
        or origin is None
        or origin in self._invalidated_function_code
        or preflight._is_guarded_importer_binding(binding)
        or preflight._dynamic_has_guarded_payload(binding)
    ):
        return False
    summary = self._module_function_summaries.get(origin)
    return summary is not None and summary.stdlib_lru_cache_wrapper


def _invalidate_source_class_effects(
    self: _DynamicImportSourceScanner,
    bindings: Iterable[preflight._DynamicImportBinding],
) -> None:
    """Invalidate summaries whenever source class identities cross a call or store."""
    from tools.quality.validation import decomposition_preflight as preflight

    if self.source_bindings is None:
        return
    origins = frozenset(
        origin
        for binding in bindings
        for origin in preflight._dynamic_source_class_origins(binding)
    )
    if origins:
        self.source_bindings.invalidate_source_classes(origins)


def _native_utf8_builtin_is_unchanged(self: _DynamicImportSourceScanner, name: str) -> bool:
    """Reopen the builtin and its lexical owner's reached namespace effects."""
    bindings = self.source_bindings
    name_reads = (name, "__builtins__")
    if (
        bindings is None
        or bindings.source_context is None
        or self.module_name is None
        or not self._module_namespace_complete
        or any(bound_name in self._module_environment for bound_name in name_reads)
        or not self._module_possible_rebindings.isdisjoint(name_reads)
        or not self._module_namespace_written_names.isdisjoint(name_reads)
        or self._active_code_builtins is not None
    ):
        return False
    for owner, changed in (
        *(bindings.source_context.module_namespace_effects or ()),
        *bindings.module_namespace_effects(),
    ):
        if owner == "builtins" and (changed is None or name in changed):
            return False
        if owner == self.module_name and (
            changed is None or any(bound_name in changed for bound_name in name_reads)
        ):
            return False
    if not self._source_instance_summary:
        return True

    # Method summaries start with static declarations. Reopen the exact
    # module-time namespace to catch globals introduced by reached calls.
    snapshot = bindings._module_execution_snapshot(self.module_name)
    return (
        snapshot is not None
        and snapshot.namespace_complete
        and snapshot.written_names.isdisjoint(name_reads)
        and all(bound_name not in name_reads for bound_name, _ in snapshot.namespace)
    )


def _native_subclasscheck_call(
    self: _DynamicImportSourceScanner,
    node: ast.Call,
    arguments: Sequence[preflight._DynamicImportBinding],
    environment: Mapping[str, preflight._DynamicImportBinding],
) -> bool:
    """Prove the native check receives the actual type of a value."""
    from tools.quality.validation import decomposition_preflight as preflight

    if (
        len(node.args) != 2
        or node.keywords
        or not isinstance(node.args[0], ast.Name)
        or not isinstance(actual_type := node.args[1], ast.Call)
        or not isinstance(actual_type.func, ast.Name)
        or len(actual_type.args) != 1
        or actual_type.keywords
        or not isinstance(actual_type.args[0], ast.Name)
        or self._lookup(actual_type.func.id, environment)
        != preflight._dynamic_builtin_binding("type")
    ):
        return False
    classinfo = arguments[0]
    if classinfo.guarded:
        return False
    if classinfo.kind == "type" and classinfo.name is not None:
        return classinfo.name.startswith("builtins.")
    if (
        classinfo.kind != "other"
        or classinfo.origin_name is None
        or self.source_bindings is None
        or self.module_name is None
    ):
        return False
    definition = self.source_bindings._source_class_identity_definition(
        classinfo.origin_name,
        current_module=self.module_name,
        current_environment=environment,
        stack=(),
    )
    return definition is not None and not definition[1].decorator_list


def _assign_target(
    self: _DynamicImportSourceScanner,
    target: ast.AST,
    value: preflight._DynamicImportBinding,
    environment: dict[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
    *,
    delete: bool = False,
    comprehension_target: bool = False,
) -> None:
    from tools.quality.validation import decomposition_preflight as preflight

    if isinstance(target, ast.Name):
        assigned = (
            self._unknown_binding(target.id)
            if value.kind == "unknown" and not value.guarded
            else value
        )
        if comprehension_target:
            # An iteration name is local even when its comprehension is at module scope.
            environment[target.id] = assigned
            return
        self._bind_name(target.id, assigned, environment, scope_info)
        if (
            self._active_module_function_stack
            and self._active_module_environment is not None
            and target.id in scope_info.get("globals", set())
            and self.module_name is not None
        ):
            if not self._module_namespace_write(
                self.module_name,
                target.id,
                environment[target.id],
            ):
                self._active_module_environment[target.id] = environment[target.id]
        return
    if isinstance(target, (ast.Tuple, ast.List)):
        items = value.items if value.kind in {"sequence", "mapping"} else None
        if (
            items is None
            and value.kind == "sequence"
            and value.element is not None
            and not any(isinstance(element, ast.Starred) for element in target.elts)
        ):
            items = (value.element,) * len(target.elts)
        if value.kind == "union" and value.items is not None:
            alternatives = value.items
            if all(item.kind == "sequence" and item.items is not None for item in alternatives):
                sequences = [item.items for item in alternatives if item.items is not None]
                if sequences and len({len(items) for items in sequences}) == 1:
                    items = tuple(
                        preflight._dynamic_union_binding(
                            tuple(sequence[index] for sequence in sequences)
                        )
                        for index in range(len(sequences[0]))
                    )
        star_positions = [
            index for index, element in enumerate(target.elts) if isinstance(element, ast.Starred)
        ]
        if items is not None and not star_positions and len(items) == len(target.elts):
            children = tuple(zip(target.elts, items, strict=True))
        elif items is not None and len(star_positions) == 1:
            star_index = star_positions[0]
            trailing_count = len(target.elts) - star_index - 1
            if len(items) >= star_index + trailing_count:
                children_list: list[tuple[ast.AST, preflight._DynamicImportBinding]] = []
                children_list.extend(zip(target.elts[:star_index], items[:star_index], strict=True))
                middle_stop = len(items) - trailing_count if trailing_count else len(items)
                star_items = preflight._dynamic_sequence_binding(items[star_index:middle_stop])
                children_list.append(
                    (
                        target.elts[star_index],
                        preflight._dynamic_join_with_guarded_origin((value,), star_items),
                    )
                )
                if trailing_count:
                    children_list.extend(
                        zip(
                            target.elts[star_index + 1 :],
                            items[middle_stop:],
                            strict=True,
                        )
                    )
                children = tuple(children_list)
            else:
                children = ()
        else:
            children = ()
        if children:
            for element, child_value in children:
                self._assign_target(
                    element,
                    preflight._dynamic_join_with_guarded_origin(
                        (value,),
                        child_value,
                        trusted_result=preflight._dynamic_binding_is_proven_nonimporter(
                            child_value
                        ),
                    ),
                    environment,
                    pending,
                    scope_info,
                    delete=delete,
                    comprehension_target=comprehension_target,
                )
            return
        child_value = preflight._dynamic_unknown_projection(value)
        for element in target.elts:
            self._assign_target(
                element.value if isinstance(element, ast.Starred) else element,
                child_value,
                environment,
                pending,
                scope_info,
                delete=delete,
                comprehension_target=comprehension_target,
            )
        return
    if isinstance(target, ast.Starred):
        self._assign_target(
            target.value,
            value,
            environment,
            pending,
            scope_info,
            delete=delete,
            comprehension_target=comprehension_target,
        )
        return
    if isinstance(target, ast.Attribute):
        receiver = self._expression_binding(target.value, environment, pending, scope_info)
        if receiver.kind in {"reconstructed_function", "source_closure", "source_code"}:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{target.lineno}: reconstructed callable mutation is unsupported"
            )
        if receiver.kind in {"source_function", "source_method"}:
            if receiver.origin_name is not None:
                self._invalidated_function_code.add(receiver.origin_name)
            if target.attr == "__code__":
                # Mutating a function cannot rewrite an already captured code object.
                return
        self._reject_guarded_escape(value, target, "attribute storage")
        owner = self._module_namespace_owner(receiver, scope_info)
        if owner is not None and self._module_namespace_write(owner, target.attr, value):
            return
        if (
            self._source_instance_summary
            and isinstance(target.value, ast.Name)
            and (target.value.id == "self")
        ):
            current = environment.get("self")
            if (
                current is not None
                and current.kind == "object"
                and current.origin_name is not None
                and current.origin_name.startswith("polisyos.")
            ):
                if (
                    self._source_summary_fields is not None
                    and target.attr not in self._source_summary_fields
                ):
                    return
                updated = preflight._dynamic_source_object_field(current, target.attr, value)
                if updated.kind == "object":
                    environment["self"] = updated
                    return
        self._source_code_opaque_effect = True
        self._invalidate_unmodeled_source_mapping_inputs((receiver, value), environment)
        self._invalidate_source_class_effects((receiver, value))
        return
    if isinstance(target, ast.Subscript):
        base = self._expression_binding(target.value, environment, pending, scope_info)
        key = self._expression_binding(target.slice, environment, pending, scope_info)
        self._invalidate_source_class_effects((base, value))
        if base.kind in {"mapping", "namespace"}:
            is_scope_mapping = base.origin_name is not None and base.origin_name.startswith(
                "scope:"
            )
            if base.immutable:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{target.lineno}: mapping mutation leaves "
                    "dynamic importer provenance unresolved"
                )
            owner_resolution = self._module_namespace_owner_resolution(base, scope_info)
            owner = self._module_namespace_owner(base, scope_info)
            external_module_namespace = (
                base.kind in {"mapping", "namespace"}
                and base.origin_name is not None
                and base.origin_name.startswith("module_namespace:")
                and owner_resolution.kind == "nonselected"
                and owner is not None
            )
            if (
                preflight._is_guarded_importer_binding(base)
                and not is_scope_mapping
                and base.origin_name != "sys.modules"
                and not external_module_namespace
            ):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{target.lineno}: mapping mutation leaves "
                    "dynamic importer provenance unresolved"
                )
            key_known, key_value = preflight._dynamic_binding_literal_key_value(key)
            local_live_write = (
                is_scope_mapping
                and base.globals_owner == self.module_name
                and owner == self.module_name
                and key_known
                and isinstance(key_value, str)
                and (self._module_execution_active or self._active_module_function_stack)
            )
            if not local_live_write:
                self._reject_guarded_escape(value, target, "container storage")
            if key.guarded or key.kind == "ambiguous":
                self._reject_guarded_escape(key, target, "container key")
            if base.origin_name == "sys.modules" and (
                self._module_execution_active or self._active_module_function_stack
            ):
                key_known, key_value = preflight._dynamic_binding_literal_key_value(key)
                if key_known and isinstance(key_value, str):
                    self._module_namespace_write("sys.modules", key_value, value)
                    if (
                        self.source_bindings is not None
                        and key_value in self.source_bindings.module_paths
                    ):
                        self._module_namespace_write(key_value, None, None)
                elif not key_known:
                    raise preflight.DynamicImportCollectionError(
                        f"{self.relative_path}:{target.lineno}: selected module registry "
                        "write has an unresolved key"
                    )
            if owner is not None and (
                self._module_execution_active or self._active_module_function_stack
            ):
                key_known, key_value = preflight._dynamic_binding_literal_key_value(key)
                self._module_namespace_write(
                    owner,
                    key_value if key_known and isinstance(key_value, str) else None,
                    value,
                )
            if not is_scope_mapping and base.origin_name != "sys.modules":
                if not self._update_local_mapping_slot(
                    target,
                    base,
                    key,
                    value,
                    environment,
                    delete=delete,
                    source_group_write=(
                        id(target) in self._module_group_slots
                        and scope_info is self._module_scope_info
                        and self._module_execution_active
                        and self.source_bindings is not None
                        and isinstance(target.value, ast.Name)
                        and base.origin_name == f"{self.module_name}.{target.value.id}"
                        and base.mapping_allocation is not None
                        and self.source_bindings._source_mapping_origin_is_unchanged(
                            base.origin_name
                        )
                        and preflight._dynamic_group_names(value) is not None
                        and isinstance(key_value, str)
                        and preflight._dynamic_relative_group(key_value)
                    ),
                ):
                    self._invalidate_unmodeled_source_mapping_inputs(
                        (base, key, value),
                        environment,
                        include_namespace=True,
                    )
            return
        self._source_code_opaque_effect = True
        self._reject_guarded_escape(base, target, "container mutation")
        self._reject_guarded_escape(value, target, "container storage")
        self._invalidate_unmodeled_source_mapping_inputs((base, key, value), environment)


def _check_cross_scope_write(
    self: _DynamicImportSourceScanner,
    target: ast.AST,
    value: preflight._DynamicImportBinding,
    environment: Mapping[str, preflight._DynamicImportBinding],
    scope_info: Mapping[str, set[str]],
    line: int,
) -> None:
    from tools.quality.validation import decomposition_preflight as preflight

    names = {node.id for node in ast.walk(target) if isinstance(node, ast.Name)}
    cross_scope = scope_info.get("globals", set()) | scope_info.get("nonlocals", set())
    for name in names & cross_scope:
        prior = environment.get(name, self._unknown_binding(name))
        if (
            name in preflight._DYNAMIC_IMPORT_GUARDED_ROOTS
            or preflight._is_guarded_importer_binding(prior)
            or preflight._is_guarded_importer_binding(value)
        ):
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{line}: cross-scope write changes guarded importer binding {name!r}"
            )


def _import_binding(
    self: _DynamicImportSourceScanner, module: str, name: str | None, bound_name: str
) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    if self.source_bindings is not None and (
        module.startswith(".") or module == "polisyos" or module.startswith("polisyos.")
    ):
        value = self.source_bindings.import_binding(
            module,
            name,
            current_module=self.module_name,
            is_package=self.source_path.name == "__init__.py",
        )
        if (
            module.startswith(".")
            and value.kind == "other"
            and (
                bound_name in preflight._DYNAMIC_IMPORT_GUARDED_ROOTS
                or bound_name in preflight._DYNAMIC_IMPORT_CALLABLE_NAMES
            )
        ):
            return self._unknown_binding(bound_name)
        return value
    if module in preflight._DYNAMIC_TYPE_CHECKING_MODULES and (
        self._type_checking_namespace_unknown or module in self._type_checking_invalidated_modules
    ):
        return self._unknown_binding(bound_name)
    if module.startswith("."):
        if (
            bound_name in preflight._DYNAMIC_IMPORT_GUARDED_ROOTS
            or bound_name in preflight._DYNAMIC_IMPORT_CALLABLE_NAMES
        ):
            return self._unknown_binding(bound_name)
        return preflight._DYNAMIC_OTHER
    binding = preflight._dynamic_binding_for_import(module, name)
    if self._definition_effects_only and (module, name) == ("pydantic", "ConfigDict"):
        binding = replace(preflight._DYNAMIC_OTHER, origin_name="pydantic.ConfigDict")
    if self.source_bindings is not None:
        binding = self.source_bindings._module_namespace_effect_binding(
            module,
            name,
            binding,
        )
    if binding.kind == "other" and (
        bound_name in preflight._DYNAMIC_IMPORT_GUARDED_ROOTS
        or bound_name in preflight._DYNAMIC_IMPORT_CALLABLE_NAMES
    ):
        return self._unknown_binding(bound_name)
    return binding


def _is_stdlib_lru_cache_declaration(
    self: _DynamicImportSourceScanner,
    decorators: Sequence[ast.expr],
    environment: Mapping[str, preflight._DynamicImportBinding],
) -> bool:
    """Prove one lexical stdlib wrapper applied to the current definition."""
    from tools.quality.validation import decomposition_preflight as preflight

    if len(decorators) != 1 or not self._active_tree_is_selected:
        return False
    decorator = decorators[0]
    if isinstance(decorator, ast.Call):
        parameters = ("maxsize", "typed")
        if len(decorator.args) > len(parameters):
            return False
        settings = dict(zip(parameters[: len(decorator.args)], decorator.args, strict=True))
        for keyword in decorator.keywords:
            if keyword.arg is None or keyword.arg not in parameters or keyword.arg in settings:
                return False
            settings[keyword.arg] = keyword.value
        maxsize = settings.get("maxsize", ast.Constant(None))
        typed = settings.get("typed", ast.Constant(False))
        if (
            not isinstance(maxsize, ast.Constant)
            or (maxsize.value is not None and type(maxsize.value) is not int)
            or not isinstance(typed, ast.Constant)
            or type(typed.value) is not bool
        ):
            return False
        decorator = decorator.func
    if isinstance(decorator, ast.Name):
        factory = self._lookup(decorator.id, environment)
    elif (
        isinstance(decorator, ast.Attribute)
        and isinstance(decorator.value, ast.Name)
        and self._lookup(decorator.value.id, environment)
        == preflight._DynamicImportBinding("module", "functools")
    ):
        factory = preflight._dynamic_binding_for_import("functools", decorator.attr)
    else:
        return False
    return (
        factory == preflight._DynamicImportBinding("callable", preflight._DYNAMIC_LRU_CACHE_FACTORY)
        and self.source_bindings is not None
        and self.source_bindings.stdlib_lru_cache_provider_is_current()
    )
