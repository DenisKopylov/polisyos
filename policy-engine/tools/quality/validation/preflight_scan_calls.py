"""Resolve call arguments, source functions, and partially modeled effects."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from tools.quality.validation.preflight_scan_native_calls import _native_call_binding

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_scan_source import _DynamicImportSourceScanner


def _expression_call_binding(
    self: _DynamicImportSourceScanner,
    node: ast.Call,
    environment: dict[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
    *,
    comprehension_outer: dict[str, preflight._DynamicImportBinding] | None,
    awaited: bool,
    copied_module_values: bool,
) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    callee = self._expression_binding(
        node.func,
        environment,
        pending,
        scope_info,
        comprehension_outer=comprehension_outer,
    )
    if callee.kind == "unbound":
        # NameError occurs while resolving the callee, before arguments run.
        return preflight._DYNAMIC_UNBOUND
    if preflight._is_unresolved_importer_binding(callee):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: dynamic importer binding is "
            "ambiguous or unresolved through a call target"
        )
    if (
        len(node.args) == 2
        and not node.keywords
        and isinstance(node.func, ast.Name)
        and self._is_passive_function_code(node.args[1], environment, scope_info)
        and self._compares_compiled_code_tree(node.args[0], callee, environment, scope_info)
    ):
        # The original function body is never invoked or retained by the predicate.
        self._source_code_opaque_effect = True
        return preflight._DynamicImportBinding("boolean")
    native_snapshot_operand = self._native_module_values_snapshot_operand(
        node, callee, environment, scope_info
    )
    argument_bindings = [
        self._expression_binding(
            argument,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
            copied_module_values=argument is native_snapshot_operand,
        )
        for argument in node.args
    ]
    argument_bindings.extend(
        self._expression_binding(
            keyword.value,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
        )
        for keyword in node.keywords
    )
    callback = self._root_model_schema_callbacks.get(node)
    if (
        callback is not None
        and callee.origin_name == "pydantic.ConfigDict"
        and len(argument_bindings) == 1
        and argument_bindings[0].kind == "source_function"
        and argument_bindings[0].origin_name
        == f"{self.relative_path}:{callback.lineno}:{callback.col_offset}"
    ):
        return preflight._DYNAMIC_OTHER
    if (
        callee.kind == "callable"
        and callee.name == "builtins.type.__subclasscheck__"
        and self._native_subclasscheck_call(node, argument_bindings, environment)
    ):
        # Both operands are actual types. The native descriptor does
        # not dispatch through a candidate or target metaclass override.
        return preflight._DynamicImportBinding("boolean")
    if (
        id(node) in self._module_literal_export_list_extensions
        and self.source_bindings is not None
        and scope_info is self._module_scope_info
        and self._module_execution_active
        and self._module_namespace_complete
        and (export_list := self._lookup("__all__", environment)).kind == "sequence"
        and export_list.sequence_type == "list"
        and not export_list.guarded
        and export_list.origin_name == f"{self.module_name}.__all__"
        and self.source_bindings._source_mapping_origin_is_unchanged(export_list.origin_name)
    ):
        # A built-in list extending from a literal string sequence has
        # no importer effects. Do not infer its externally visible contents.
        self._bind_name(
            "__all__",
            replace(export_list, items=None, element=None),
            environment,
            scope_info,
        )
        return preflight._DYNAMIC_NONE
    builtin_protocol_call = (
        callee.name is not None
        and callee.name.startswith("builtins.")
        and callee.name not in preflight.DYNAMIC_CALL_NAMES
    ) or (
        callee.kind == "other"
        and isinstance(node.func, ast.Name)
        and node.func.id == "len"
        and "len" not in environment
    )
    if (
        self._source_code_depth
        and builtin_protocol_call
        and (
            any(not preflight._dynamic_immutable_literal(argument) for argument in node.args)
            or any(
                not preflight._dynamic_immutable_literal(keyword.value) for keyword in node.keywords
            )
        )
    ):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: reconstructed source body "
            "has opaque implicit dispatch"
        )
    call_values = list(argument_bindings)
    if isinstance(node.func, ast.Attribute) and callee.receiver is not None:
        call_values.append(callee.receiver)
    if (
        callee.kind == "other"
        and isinstance(node.func, ast.Name)
        and node.func.id == "len"
        and "len" not in environment
        and len(node.args) == 1
        and not node.keywords
        and not isinstance(node.args[0], ast.Starred)
        and argument_bindings[0].kind in {"mapping", "sequence"}
    ):
        return preflight._DYNAMIC_BUILTIN_INT
    if (
        callee.kind == "callable"
        and callee.name == "builtins.str.encode"
        and callee.receiver == preflight._dynamic_builtin_binding("str")
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "str"
        and "str" not in environment
        and len(node.args) == 2
        and not node.keywords
        and not isinstance(node.args[0], ast.Starred)
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "utf-8"
        and (
            argument_bindings[0] == preflight._dynamic_unproven_text_method_result()
            or (
                argument_bindings[0].kind in {"string", "builtin_str"}
                and preflight._dynamic_binding_is_proven_nonimporter(argument_bindings[0])
            )
        )
        and self._native_utf8_builtin_is_unchanged("str")
    ):
        # The native descriptor reads Unicode storage or raises before
        # the input can dispatch its own method or be used as a callable.
        return preflight._DYNAMIC_NATIVE_UTF8
    if (
        callee.kind == "other"
        and isinstance(node.func, ast.Name)
        and node.func.id == "len"
        and "len" not in environment
        and len(node.args) == 1
        and not node.keywords
        and not isinstance(node.args[0], ast.Starred)
        and argument_bindings[0] == preflight._DYNAMIC_NATIVE_UTF8
        and self._native_utf8_builtin_is_unchanged("len")
    ):
        return preflight._DYNAMIC_NATIVE_UTF8_LENGTH
    source_method_call = (
        callee.kind == "callable"
        and callee.name is not None
        and callee.name.startswith("source-method:")
    )
    # The native dictionary view and its immediate list copy transport
    # member identities without invoking an operation on a member.
    receiver = callee.receiver
    native_module_view = (
        copied_module_values
        and callee.kind == "callable"
        and callee.name == "mapping.values"
        and receiver is not None
        and receiver.kind == "mapping"
        and receiver.origin_name == "scope:globals"
        and receiver.globals_owner == self.module_name
    )
    native_module_copy = (
        native_snapshot_operand is not None and argument_bindings[0].kind == "iterable"
    )
    if not (
        source_method_call
        or (callee.kind == "callable" and callee.name == "types.FunctionType")
        or native_module_view
        or native_module_copy
    ):
        self._invalidate_source_class_effects(call_values)
    self._record_call(node, callee, argument_bindings)
    if callee.kind == "callable" and callee.name == "types.FunctionType":
        return self._construct_source_function(node, argument_bindings)
    source_function_result = self._source_function_call(
        node,
        callee,
        argument_bindings,
        environment,
        scope_info,
        awaited=awaited,
    )
    if source_function_result is not None:
        return source_function_result
    if (
        callee.kind == "callable"
        and callee.name == "mapping.update"
        and self._apply_source_lazy_export_map_update(
            node,
            callee,
            argument_bindings,
            environment,
            scope_info,
        )
    ):
        return preflight._DYNAMIC_NONE
    if callee.kind == "callable" and callee.name in {
        "mapping.clear",
        "mapping.pop",
        "mapping.popitem",
        "mapping.setdefault",
        "mapping.update",
    }:
        receiver = callee.receiver
        if receiver is not None and receiver.origin_name == "sys.modules":
            self._record_module_registry_mutator(callee.name, node, argument_bindings)
        receiver_state_is_modeled = receiver is not None and (
            receiver.origin_name in {"scope:globals", "scope:locals"}
            or self._module_namespace_owner(receiver, scope_info) is not None
        )
        if not receiver_state_is_modeled:
            self._invalidate_unmodeled_source_mapping_inputs(call_values, environment)
    if callee.kind in {"ambiguous", "other", "unknown"}:
        read_only_map_call = (
            self.source_bindings is not None
            and self.module_name is not None
            and self.source_bindings._lazy_dir_call_contract(
                node,
                environment,
                self.module_name,
                (),
                callee=callee,
            )
            is not None
        )
        opaque_values = list(argument_bindings)
        if isinstance(node.func, ast.Attribute):
            receiver = callee.receiver
            if receiver is None:
                receiver = self._expression_binding(
                    node.func.value,
                    environment,
                    pending,
                    scope_info,
                    comprehension_outer=comprehension_outer,
                )
            opaque_values.append(receiver)
        if not read_only_map_call:
            self._invalidate_unmodeled_source_mapping_inputs(opaque_values, environment)
    if callee.kind == "callable" and callee.name == preflight._DYNAMIC_LAZY_EXPORT_RESOLVER_FQN:
        if self.source_bindings is None or self.module_name is None:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: lazy export resolver has no "
                "selected source owner"
            )
        contract = self.source_bindings._lazy_export_call_contract(
            node,
            environment,
            self.module_name,
            (),
            callee=callee,
        )
        if contract is None:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: lazy export resolver call is not "
                "bound to its source-owned export map"
            )
        name_binding, _ = contract
        result = (
            self.source_bindings._resolve_lazy_export_call(
                node,
                environment,
                self.module_name,
                (),
                callee=callee,
            )
            if name_binding.kind == "string"
            else preflight._DYNAMIC_AMBIGUOUS
        )
        if self._module_execution_active or self._active_module_function_stack:
            self._module_namespace_write(
                self.module_name,
                name_binding.name if name_binding.kind == "string" else None,
                result if name_binding.kind == "string" else None,
            )
        return result
    if callee.kind == "callable" and callee.name in {
        "builtins.setattr",
        "builtins.delattr",
    }:
        if argument_bindings:
            function_targets = tuple(
                item
                for item in preflight._dynamic_binding_nodes(argument_bindings[0])
                if item.kind
                in {
                    "source_function",
                    "source_method",
                    "reconstructed_function",
                    "source_closure",
                }
            )
            if function_targets:
                if preflight._dynamic_has_guarded_payload(argument_bindings[0]):
                    raise preflight.DynamicImportCollectionError(
                        f"{self.relative_path}:{node.lineno}: reconstructed callable mutation is unsupported"
                    )
                self._invalidate_source_function_code(function_targets)
                return preflight._DYNAMIC_NONE
            owner = self._module_namespace_owner(argument_bindings[0], scope_info)
            if owner is None:
                self._source_code_opaque_effect = True
            if owner is not None:
                key = (
                    argument_bindings[1]
                    if len(argument_bindings) > 1
                    else preflight._DYNAMIC_UNKNOWN
                )
                key_known, key_value = preflight._dynamic_binding_literal_key_value(key)
                value = (
                    argument_bindings[2]
                    if callee.name == "builtins.setattr" and len(argument_bindings) > 2
                    else None
                )
                self._module_namespace_write(
                    owner,
                    key_value if key_known and isinstance(key_value, str) else None,
                    value,
                )
                return preflight._DYNAMIC_NONE
    if callee.kind == "callable" and callee.name in {
        "mapping.clear",
        "mapping.popitem",
        "mapping.update",
    }:
        receiver = callee.receiver
        owner = self._module_namespace_owner(receiver, scope_info) if receiver is not None else None
        if owner is not None:
            if callee.name != "mapping.update":
                self._module_namespace_write(owner, None, None)
                return preflight._DYNAMIC_NONE
            updates: list[tuple[str, preflight._DynamicImportBinding]] = []
            valid = len(node.args) <= 1
            if node.args:
                mapping = argument_bindings[0]
                if (
                    mapping.kind == "mapping"
                    and mapping.items is not None
                    and mapping.values is not None
                    and len(mapping.items) == len(mapping.values)
                ):
                    for key_binding, item_binding in zip(
                        mapping.items, mapping.values, strict=True
                    ):
                        key_known, key_value = preflight._dynamic_binding_literal_key_value(
                            key_binding
                        )
                        if not key_known or not isinstance(key_value, str):
                            valid = False
                            break
                        updates.append((key_value, item_binding))
                else:
                    valid = False
            for index, keyword in enumerate(node.keywords):
                keyword_binding = argument_bindings[len(node.args) + index]
                if keyword.arg is None:
                    mapping = keyword_binding
                    if (
                        mapping.kind != "mapping"
                        or mapping.items is None
                        or mapping.values is None
                        or len(mapping.items) != len(mapping.values)
                    ):
                        valid = False
                        break
                    for key_binding, item_binding in zip(
                        mapping.items, mapping.values, strict=True
                    ):
                        key_known, key_value = preflight._dynamic_binding_literal_key_value(
                            key_binding
                        )
                        if not key_known or not isinstance(key_value, str):
                            valid = False
                            break
                        updates.append((key_value, item_binding))
                else:
                    updates.append((keyword.arg, keyword_binding))
            if valid:
                for key, item_binding in updates:
                    self._module_namespace_write(owner, key, item_binding)
            else:
                self._module_namespace_write(owner, None, None)
            return preflight._DYNAMIC_NONE
    if (
        (self._module_execution_active or self._active_module_function_stack)
        and callee.kind in {"ambiguous", "other", "union", "unknown"}
        and any(
            "sys.modules" in item.module_registry_origins
            and (
                not item.module_registry_names
                or not preflight._DYNAMIC_LRU_CACHE_MODULES.isdisjoint(item.module_registry_names)
            )
            for binding in (callee, *argument_bindings)
            for item in preflight._dynamic_binding_nodes(binding)
        )
    ):
        # Opaque calls can use a carried registry receiver after aliasing
        # or a join has erased the original attribute access.
        self._module_namespace_write("sys.modules", None, None)
    if callee.kind in {"other", "unknown"}:
        call_environment = (
            comprehension_outer
            if comprehension_outer is not None and scope_info is self._module_scope_info
            else environment
        )
        self._remember_unmodeled_temporal_invocation(
            node,
            call_environment,
            scope_info,
            "unmodeled call",
        )
        for argument_binding in argument_bindings:
            owner = self._module_namespace_owner(argument_binding, scope_info)
            if owner is not None:
                self._module_namespace_write(owner, None, None)
    elif callee.kind == "callable" and callee.name == "builtins.vars":
        for argument_binding in argument_bindings:
            if argument_binding.module_registry_origins:
                self._module_namespace_owner(argument_binding, scope_info)
    if (
        callee.kind == "other"
        and callee.origin_name is not None
        and callee.origin_name.startswith("polisyos.")
        and self.source_bindings is not None
    ):
        source_module = callee.origin_name.rpartition(".")[0]
        source_environment = self.source_bindings._module_environment(
            source_module,
            (),
        )
        if source_environment is not None:
            if self.source_bindings._source_class_has_effect(
                callee.origin_name,
                current_module=source_module,
                current_environment=source_environment,
                stack=(),
            ):
                return self.source_bindings._deferred_source_class_instance_binding(
                    node,
                    callee.origin_name,
                    source_environment,
                    source_module,
                    (),
                    argument_bindings=argument_bindings,
                )
            guarded_input = any(
                binding.guarded or binding.kind == "ambiguous" for binding in argument_bindings
            )
            guarded_default = False
            if not guarded_input:
                defaults = self.source_bindings._source_class_field_defaults(
                    callee.origin_name,
                    current_module=source_module,
                    current_environment=source_environment,
                    stack=(),
                )
                guarded_default = defaults is not None and any(
                    binding.guarded for binding in defaults.values()
                )
            if guarded_input or guarded_default:
                keyword_values = {
                    keyword.arg: argument_bindings[len(node.args) + index]
                    for index, keyword in enumerate(node.keywords)
                    if keyword.arg is not None
                }
                constructed = self.source_bindings._source_class_instance_binding(
                    node,
                    callee.origin_name,
                    source_environment,
                    source_module,
                    (),
                    argument_values=keyword_values,
                    argument_bindings=argument_bindings,
                )
                if constructed.kind == "object":
                    return constructed
                self._reject_guarded_escape(
                    preflight._DYNAMIC_AMBIGUOUS,
                    node,
                    "a call argument",
                )
            if (
                self.source_bindings._source_class_definition(
                    callee.origin_name,
                    current_module=source_module,
                    current_environment=source_environment,
                    stack=(),
                )
                is not None
            ):
                guarded_constructor_input = any(
                    binding.guarded or binding.kind == "ambiguous" for binding in argument_bindings
                )
                source_class_symbol = callee.origin_name.rpartition(".")[2]
                is_source_constructor = isinstance(node.func, ast.Name) or (
                    isinstance(node.func, ast.Attribute) and node.func.attr == source_class_symbol
                )
                if (
                    is_source_constructor
                    and not guarded_constructor_input
                    and all(keyword.arg is not None for keyword in node.keywords)
                    and len(argument_bindings) == len(node.args) + len(node.keywords)
                ):
                    return preflight._DynamicImportBinding(
                        "object",
                        callee.origin_name,
                        origin_name=callee.origin_name,
                        source_arguments=tuple(argument_bindings),
                        source_keyword_names=(
                            *((None,) * len(node.args)),
                            *(keyword.arg for keyword in node.keywords),
                        ),
                    )
                return preflight._DynamicImportBinding(
                    "object",
                    callee.origin_name,
                    guarded=guarded_constructor_input,
                    origin_name=callee.origin_name,
                )
    if source_method_call and callee.name is not None:
        receiver = callee.receiver
        method_ref = callee.name.removeprefix("source-method:")
        source_name, separator, method_name = method_ref.rpartition("::")
        if receiver is None or not separator or self.source_bindings is None:
            return preflight._DYNAMIC_AMBIGUOUS
        if any(binding.kind in {"unknown", "ambiguous"} for binding in argument_bindings):
            return preflight._DYNAMIC_AMBIGUOUS
        for binding in argument_bindings:
            self._reject_guarded_escape(binding, node, "a source method argument")
        transfer = self.source_bindings.source_method_return_binding(
            source_name,
            method_name,
            receiver=receiver,
            call_node=node,
            argument_bindings=argument_bindings,
            required_fields=(
                self._source_summary_fields
                if (
                    self._source_instance_summary
                    and self._source_summary_fields is not None
                    and self._source_summary_stack
                    and receiver.origin_name == self._source_summary_stack[-1][0]
                )
                else None
            ),
            summary_stack=self._source_summary_stack,
        )
        if transfer is None:
            return preflight._DYNAMIC_AMBIGUOUS
        if isinstance(transfer, tuple):
            result, updated_receiver = transfer
        else:
            result, updated_receiver = transfer, receiver
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            environment[node.func.value.id] = updated_receiver
        inputs = (receiver, *argument_bindings)
        resolved = preflight._dynamic_join_with_guarded_origin(
            inputs,
            result,
            trusted_result=(
                result == preflight._DYNAMIC_NATIVE_UTF8_LENGTH
                and preflight._dynamic_has_no_import_or_execution_provenance(inputs)
            ),
        )
        if not self._source_instance_summary:
            self._invalidate_source_class_effects((*argument_bindings, receiver))
        return resolved
    if (
        callee.kind == "callable"
        and callee.name is not None
        and callee.name.startswith("unproven-source-model-validate:")
    ):
        source_name = callee.name.removeprefix("unproven-source-model-validate:")
        return preflight._dynamic_unresolved_importer_binding(
            (f"unproven-root-value:{source_name}",),
            name=source_name,
        )
    if (
        callee.kind == "callable"
        and callee.name is not None
        and callee.name.startswith("source-model-validate:")
        and self.source_bindings is not None
    ):
        source_name = callee.name.removeprefix("source-model-validate:")
        if (
            len(node.args) != 1
            or node.keywords
            or isinstance(node.args[0], ast.Starred)
            or len(argument_bindings) != 1
        ):
            return preflight._DYNAMIC_AMBIGUOUS
        instance = self.source_bindings._source_pydantic_root_model_instance(source_name)
        return instance if instance is not None else preflight._DYNAMIC_AMBIGUOUS

    native_result = _native_call_binding(
        self, node, callee, argument_bindings, environment, scope_info
    )
    if native_result is not NotImplemented:
        return native_result

    if callee.kind == "callable" and callee.name in preflight.DYNAMIC_CALL_NAMES:
        for binding in argument_bindings:
            self._reject_guarded_escape(binding, node, "a dynamic importer argument")
        return preflight._DYNAMIC_OTHER
    if self._source_code_depth:
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: reconstructed source invocation "
            "reaches opaque callable dispatch"
        )
    for binding in call_values:
        for item in preflight._dynamic_binding_nodes(binding):
            if item.kind == "source_function" and item.origin_name is not None:
                self._invalidated_function_code.add(item.origin_name)
        self._reject_guarded_escape(binding, node, "a call argument")
    return preflight._DYNAMIC_OTHER
