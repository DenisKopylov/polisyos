"""Resolve expression bindings and dispatch call handling."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from tools.quality.validation.preflight_scan_calls import _expression_call_binding

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_scan_source import _DynamicImportSourceScanner


def _expression_binding(
    self: _DynamicImportSourceScanner,
    node: ast.AST,
    environment: dict[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
    *,
    comprehension_outer: dict[str, preflight._DynamicImportBinding] | None = None,
    awaited: bool = False,
    copied_module_values: bool = False,
) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    if isinstance(node, ast.Starred):
        return self._expression_binding(
            node.value,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
        )
    if isinstance(node, ast.Await):
        return self._expression_binding(
            node.value,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
            awaited=isinstance(node.value, ast.Call),
        )
    if isinstance(node, ast.Constant):
        literal_key_known, literal_key = preflight._dynamic_ast_literal_key_value(node)
        if isinstance(node.value, str):
            return preflight._dynamic_string_binding(node.value)
        if node.value is None:
            return replace(
                preflight._DYNAMIC_NONE,
                literal_key=literal_key,
                literal_key_known=literal_key_known,
            )
        if type(node.value) is int:
            return replace(
                preflight._DYNAMIC_BUILTIN_INT,
                literal_key=literal_key,
                literal_key_known=literal_key_known,
            )
        if type(node.value) is float:
            return replace(
                preflight._DYNAMIC_BUILTIN_FLOAT,
                literal_key=literal_key,
                literal_key_known=literal_key_known,
            )
        if type(node.value) is bytes:
            return replace(
                preflight._DYNAMIC_BUILTIN_BYTES,
                literal_key=literal_key,
                literal_key_known=literal_key_known,
            )
        if type(node.value) is bool:
            return preflight._DynamicImportBinding(
                "boolean",
                boolean=node.value,
                literal_key=literal_key,
                literal_key_known=literal_key_known,
            )
        if literal_key_known:
            return replace(
                preflight._DYNAMIC_OTHER,
                literal_key=literal_key,
                literal_key_known=True,
            )
        return preflight._DYNAMIC_OTHER
    if isinstance(node, (ast.UnaryOp, ast.BinOp)):
        literal_key_known, literal_key = preflight._dynamic_ast_literal_key_value(node)
        if literal_key_known:
            return replace(
                preflight._DYNAMIC_OTHER,
                literal_key=literal_key,
                literal_key_known=True,
            )
    if isinstance(node, ast.UnaryOp):
        operand = self._expression_binding(
            node.operand,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
        )
        if isinstance(node.op, ast.Not):
            return preflight._dynamic_join_with_guarded_origin(
                (operand,),
                preflight._DynamicImportBinding("boolean"),
                trusted_result=True,
            )
        return self._unmodeled_operator_result(node, (operand,))
    if isinstance(node, ast.BinOp):
        return _expression_binary_binding(
            self,
            node,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
        )
    if isinstance(node, ast.Name):
        value = self._lookup(node.id, environment)
        if preflight._DYNAMIC_PASSIVE_COMPILER_ORIGIN in value.source_execution_origins:
            self._reject_guarded_escape(value, node, "a compiler result outside its comparison")
        return value
    if isinstance(node, ast.Attribute):
        return _expression_attribute_binding(
            self,
            node,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
        )
    if isinstance(node, ast.JoinedStr):
        components = tuple(
            self._expression_binding(
                value,
                environment,
                pending,
                scope_info,
                comprehension_outer=comprehension_outer,
            )
            for value in node.values
        )
        return preflight._dynamic_join_with_guarded_origin(
            components,
            preflight._DYNAMIC_BUILTIN_STR,
            trusted_result=True,
        )
    if isinstance(node, ast.FormattedValue):
        components = [
            self._expression_binding(
                node.value,
                environment,
                pending,
                scope_info,
                comprehension_outer=comprehension_outer,
            )
        ]
        if node.format_spec is not None:
            components.append(
                self._expression_binding(
                    node.format_spec,
                    environment,
                    pending,
                    scope_info,
                    comprehension_outer=comprehension_outer,
                )
            )
        return preflight._dynamic_join_with_guarded_origin(
            components,
            preflight._DYNAMIC_BUILTIN_STR,
            trusted_result=True,
        )
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        items: list[preflight._DynamicImportBinding] = []
        shape_known = True
        guarded = False
        payloads: list[preflight._DynamicImportBinding] = []
        for element in node.elts:
            if isinstance(element, ast.Starred):
                spread = self._expression_binding(
                    element.value,
                    environment,
                    pending,
                    scope_info,
                    comprehension_outer=comprehension_outer,
                )
                # A mapping spread produces keys, not its values. Retain the
                # actual key carrier when its shape is known, not the mapping's
                # unrelated value provenance.
                if spread.kind in {"mapping", "namespace"} and spread.items is not None:
                    payloads.extend(spread.items)
                else:
                    payloads.append(spread)
                if spread.kind in {"mapping", "namespace"}:
                    guarded = (
                        guarded
                        or (spread.items is None and spread.guarded)
                        or any(
                            item.guarded or item.kind == "ambiguous" for item in spread.items or ()
                        )
                    )
                    if spread.items is not None:
                        items.extend(spread.items)
                    else:
                        shape_known = False
                elif spread.kind in {"sequence", "iterable"}:
                    guarded = guarded or spread.guarded or spread.kind == "ambiguous"
                    if spread.items is not None:
                        items.extend(spread.items)
                    else:
                        shape_known = False
                elif spread.kind == "string" and spread.name is not None:
                    items.extend(
                        preflight._dynamic_string_binding(character) for character in spread.name
                    )
                else:
                    guarded = guarded or spread.guarded or spread.kind == "ambiguous"
                    shape_known = False
                continue
            item = self._expression_binding(
                element,
                environment,
                pending,
                scope_info,
                comprehension_outer=comprehension_outer,
            )
            items.append(item)
            payloads.append(item)
            guarded = guarded or item.guarded or item.kind == "ambiguous"
        kind: Literal["sequence", "iterable"] = (
            "iterable" if isinstance(node, ast.Set) else "sequence"
        )
        component_names = (
            tuple(element.id if isinstance(element, ast.Name) else None for element in node.elts)
            if isinstance(node, ast.Tuple)
            else None
        )
        sequence = preflight._dynamic_sequence_binding(
            items if shape_known else None,
            kind=kind,
            guarded=guarded,
            component_names=component_names,
            erased_members=payloads if not shape_known else (),
            sequence_type=(
                "tuple"
                if isinstance(node, ast.Tuple)
                else "list"
                if isinstance(node, ast.List)
                else None
            ),
        )
        if isinstance(node, ast.Tuple) and shape_known:
            literal_items: list[object] = []
            for item in items:
                literal_known, literal_value = preflight._dynamic_binding_literal_key_value(item)
                if not literal_known:
                    break
                literal_items.append(literal_value)
            else:
                literal_key = tuple(literal_items)
                if preflight._dynamic_value_is_safe_hashable_literal(literal_key):
                    sequence = replace(
                        sequence,
                        literal_key=literal_key,
                        literal_key_known=True,
                    )
        return sequence
    if isinstance(node, ast.Dict):
        keys: list[preflight._DynamicImportBinding] = []
        values: list[preflight._DynamicImportBinding] = []
        shape_known = True
        guarded = False
        payloads: list[preflight._DynamicImportBinding] = []
        for key_node, value_node in zip(node.keys, node.values, strict=True):
            value = self._expression_binding(
                value_node,
                environment,
                pending,
                scope_info,
                comprehension_outer=comprehension_outer,
            )
            payloads.append(value)
            if key_node is None:
                guarded = guarded or value.guarded or value.kind == "ambiguous"
                if value.kind == "mapping" and value.items is not None and value.values is not None:
                    keys.extend(value.items)
                    values.extend(value.values)
                else:
                    shape_known = False
                continue
            key = self._expression_binding(
                key_node,
                environment,
                pending,
                scope_info,
                comprehension_outer=comprehension_outer,
            )
            literal_key_known, literal_key = preflight._dynamic_ast_literal_key_value(key_node)
            if literal_key_known:
                key = replace(
                    key,
                    literal_key=literal_key,
                    literal_key_known=True,
                )
            keys.append(key)
            values.append(value)
            payloads.append(key)
            guarded = guarded or key.guarded or key.kind == "ambiguous"
            guarded = guarded or value.guarded or value.kind == "ambiguous"
        mapping = preflight._dynamic_mapping_binding(
            keys if shape_known else None,
            values if shape_known else None,
            guarded=guarded,
            erased_members=payloads if not shape_known else (),
        )
        if (
            mapping.items is not None
            and mapping.values is not None
            and all(preflight._dynamic_binding_literal_key_value(key)[0] for key in mapping.items)
        ):
            return preflight._dynamic_normalize_literal_mapping_binding(mapping)
        return mapping
    if isinstance(node, ast.Call):
        return _expression_call_binding(
            self,
            node,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
            awaited=awaited,
            copied_module_values=copied_module_values,
        )
    if isinstance(node, ast.Subscript):
        return _expression_subscript_binding(
            self,
            node,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
        )
    if isinstance(node, ast.NamedExpr):
        value = self._expression_binding(
            node.value,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
        )
        if not isinstance(node.target, ast.Name):
            if preflight._is_guarded_importer_binding(value):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: guarded importer has an unsupported assignment target"
                )
            return preflight._DYNAMIC_OTHER
        target_name = node.target.id
        self._check_cross_scope_write(node.target, value, environment, scope_info, node.lineno)
        if comprehension_outer is not None:
            old = comprehension_outer.get(target_name, self._unknown_binding(target_name))
            if preflight._is_guarded_importer_binding(
                old
            ) or preflight._is_guarded_importer_binding(value):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: comprehension walrus mutates a guarded importer alias"
                )
            comprehension_outer[target_name] = value
        environment[target_name] = value
        return value
    if isinstance(node, ast.Lambda):
        if self._definition_effects_only and self._module_execution_active:
            reads, _, _ = preflight._dynamic_scope_read_dependencies(node)
            if reads:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: lambda definition effects are unresolved"
                )
        for expression in (*node.args.defaults, *node.args.kw_defaults):
            if expression is not None:
                binding = self._expression_binding(expression, environment, pending, scope_info)
                self._reject_guarded_escape(binding, expression, "a lambda default")
        pending.append(
            preflight._PendingDynamicImportScope(
                node,
                environment.copy(),
                dict(self._importer_binding_mutations),
            )
        )
        return preflight._DYNAMIC_OTHER
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        return self._scan_comprehension(node, environment, pending, scope_info)
    if isinstance(node, ast.IfExp):
        test_value = self._expression_binding(
            node.test,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
        )
        body_env = environment.copy()
        else_env = environment.copy()
        body_outer = comprehension_outer.copy() if comprehension_outer is not None else None
        else_outer = comprehension_outer.copy() if comprehension_outer is not None else None
        body_value = self._expression_binding(
            node.body,
            body_env,
            pending,
            scope_info,
            comprehension_outer=body_outer,
        )
        else_value = self._expression_binding(
            node.orelse,
            else_env,
            pending,
            scope_info,
            comprehension_outer=else_outer,
        )
        self._join_expression_paths(environment, (body_env, else_env))
        if comprehension_outer is not None and body_outer is not None and else_outer is not None:
            self._join_expression_paths(comprehension_outer, (body_outer, else_outer))
        result = preflight._join_dynamic_bindings((body_value, else_value))
        return preflight._dynamic_join_with_guarded_origin(
            (test_value, body_value, else_value),
            result,
            trusted_result=(
                preflight._dynamic_binding_is_proven_nonimporter(body_value)
                and preflight._dynamic_binding_is_proven_nonimporter(else_value)
            ),
        )
    if isinstance(node, ast.BoolOp):
        paths: list[Mapping[str, preflight._DynamicImportBinding]] = []
        outer_paths: list[Mapping[str, preflight._DynamicImportBinding]] = []
        values: list[preflight._DynamicImportBinding] = []
        for value_node in node.values:
            values.append(
                self._expression_binding(
                    value_node,
                    environment,
                    pending,
                    scope_info,
                    comprehension_outer=comprehension_outer,
                )
            )
            paths.append(environment.copy())
            if comprehension_outer is not None:
                outer_paths.append(comprehension_outer.copy())
        self._join_expression_paths(environment, paths)
        if comprehension_outer is not None and outer_paths:
            self._join_expression_paths(comprehension_outer, outer_paths)
        result = preflight._join_dynamic_bindings(values)
        return preflight._dynamic_join_with_guarded_origin(
            values,
            result,
            trusted_result=all(
                preflight._dynamic_binding_is_proven_nonimporter(value) for value in values
            ),
        )
    if isinstance(node, ast.Compare):
        operands = [
            self._expression_binding(
                node.left,
                environment,
                pending,
                scope_info,
                comprehension_outer=comprehension_outer,
            )
        ]
        paths: list[Mapping[str, preflight._DynamicImportBinding]] = []
        outer_paths: list[Mapping[str, preflight._DynamicImportBinding]] = []
        for comparator in node.comparators:
            operands.append(
                self._expression_binding(
                    comparator,
                    environment,
                    pending,
                    scope_info,
                    comprehension_outer=comprehension_outer,
                )
            )
            paths.append(environment.copy())
            if comprehension_outer is not None:
                outer_paths.append(comprehension_outer.copy())
        if paths:
            self._join_expression_paths(environment, paths)
        if comprehension_outer is not None and outer_paths:
            self._join_expression_paths(comprehension_outer, outer_paths)
        boolean_comparisons = (ast.Is, ast.IsNot, ast.In, ast.NotIn)
        result_is_boolean = bool(node.ops) and isinstance(node.ops[-1], boolean_comparisons)
        literal_operands = all(
            preflight._dynamic_binding_literal_key_value(operand)[0] for operand in operands
        )
        if result_is_boolean or literal_operands:
            return preflight._dynamic_join_with_guarded_origin(
                operands,
                preflight._DynamicImportBinding("boolean"),
                trusted_result=True,
            )
        return self._unmodeled_operator_result(node, operands)
    if isinstance(node, (ast.Yield, ast.YieldFrom)):
        value_node = getattr(node, "value", None)
        value = (
            self._expression_binding(
                value_node,
                environment,
                pending,
                scope_info,
                comprehension_outer=comprehension_outer,
            )
            if value_node is not None
            else preflight._DYNAMIC_OTHER
        )
        self._reject_guarded_escape(value, node, "yield")
        return preflight._DYNAMIC_OTHER

    child_values = [
        self._expression_binding(
            child,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
        )
        for child in ast.iter_child_nodes(node)
        if isinstance(child, ast.expr)
    ]
    if any(binding.guarded or binding.kind == "ambiguous" for binding in child_values):
        return preflight._dynamic_join_with_guarded_origin(
            child_values, preflight._DYNAMIC_AMBIGUOUS
        )
    return preflight._DYNAMIC_OTHER


def _expression_binary_binding(
    self: _DynamicImportSourceScanner,
    node: ast.BinOp,
    environment: dict[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
    *,
    comprehension_outer: dict[str, preflight._DynamicImportBinding] | None,
) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    operands = (
        self._expression_binding(
            node.left,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
        ),
        self._expression_binding(
            node.right,
            environment,
            pending,
            scope_info,
            comprehension_outer=comprehension_outer,
        ),
    )
    left, right = operands
    if (
        isinstance(node.op, ast.BitOr)
        and left.kind in {"type", "none"}
        and right.kind
        in {
            "type",
            "none",
        }
    ):
        return preflight._dynamic_join_with_guarded_origin(
            operands,
            preflight._DynamicImportBinding("type", "typing.union"),
        )
    if isinstance(node.op, ast.Div) and left.kind == "pathlib_path":
        if right.kind in {"string", "builtin_str", "pathlib_path"}:
            return preflight._dynamic_join_with_guarded_origin(operands, preflight._DYNAMIC_PATH)
    if (
        isinstance(node.op, ast.Add)
        and left.kind == right.kind == "sequence"
        and left.sequence_type is not None
        and left.sequence_type == right.sequence_type
    ):
        if left.items is None or right.items is None:
            return preflight._dynamic_join_with_guarded_origin(operands, preflight._DYNAMIC_UNKNOWN)
        if len(left.items) + len(right.items) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT:
            return preflight._dynamic_join_with_guarded_origin(operands, preflight._DYNAMIC_UNKNOWN)
        combined = preflight._dynamic_sequence_binding(
            (*left.items, *right.items),
            sequence_type=left.sequence_type,
        )
        return preflight._dynamic_join_with_guarded_origin(operands, combined)
    if isinstance(node.op, ast.Add) and left.kind == right.kind == "string":
        if left.name is not None and right.name is not None:
            combined = left.name + right.name
            if len(combined) <= 4096:
                return preflight._dynamic_string_binding(combined)
        return preflight._dynamic_join_with_guarded_origin(operands, preflight._DYNAMIC_BUILTIN_STR)
    if isinstance(node.op, ast.Add) and left.kind == right.kind == "builtin_str":
        return preflight._dynamic_join_with_guarded_origin(operands, preflight._DYNAMIC_BUILTIN_STR)
    if isinstance(node.op, ast.Mult) and {
        left.kind,
        right.kind,
    } == {"string", "builtin_int"}:
        text_binding = left if left.kind == "string" else right
        integer_binding = right if left.kind == "string" else left
        if text_binding.name is not None:
            integer_known, count = preflight._dynamic_binding_literal_key_value(integer_binding)
            if integer_known and type(count) is int and 0 <= count <= 4096:
                repeated = text_binding.name * count
                if len(repeated) <= 4096:
                    return preflight._dynamic_string_binding(repeated)
        return preflight._dynamic_join_with_guarded_origin(operands, preflight._DYNAMIC_BUILTIN_STR)
    if left.kind == right.kind == "builtin_int" and isinstance(
        node.op,
        (
            ast.Add,
            ast.Sub,
            ast.Mult,
            ast.FloorDiv,
            ast.Mod,
            ast.Pow,
            ast.LShift,
            ast.RShift,
            ast.BitOr,
            ast.BitXor,
            ast.BitAnd,
        ),
    ):
        return preflight._dynamic_join_with_guarded_origin(operands, preflight._DYNAMIC_BUILTIN_INT)
    if left.kind == right.kind == "builtin_float" and isinstance(
        node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)
    ):
        return preflight._dynamic_join_with_guarded_origin(
            operands, preflight._DYNAMIC_BUILTIN_FLOAT
        )
    if (
        isinstance(node.op, ast.Mult)
        and left.kind in {"string", "builtin_str", "builtin_bytes"}
        and right.kind == "builtin_int"
    ) or (
        isinstance(node.op, ast.Mult)
        and right.kind in {"string", "builtin_str", "builtin_bytes"}
        and left.kind == "builtin_int"
    ):
        result = (
            preflight._DYNAMIC_BUILTIN_BYTES
            if "builtin_bytes" in {left.kind, right.kind}
            else preflight._DYNAMIC_BUILTIN_STR
        )
        return preflight._dynamic_join_with_guarded_origin(operands, result)
    if (
        any(binding.kind == "unknown" for binding in operands)
        and not any(binding.guarded or binding.kind == "ambiguous" for binding in operands)
        and all(
            binding.kind
            in {
                "unknown",
                "string",
                "boolean",
                "none",
                "builtin_int",
                "builtin_float",
                "builtin_bytes",
                "builtin_str",
                "type",
            }
            for binding in operands
        )
    ):
        # A declaration-only scan has no call-site value for an ordinary
        # parameter. Preserve that absence as unknown; source-method
        # summaries re-evaluate the operator with the actual receiver and
        # arguments. Known importer provenance and custom object operands
        # remain ambiguous above.
        return preflight._DYNAMIC_UNKNOWN
    return self._unmodeled_operator_result(node, operands)


def _expression_attribute_binding(
    self: _DynamicImportSourceScanner,
    node: ast.Attribute,
    environment: dict[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
    *,
    comprehension_outer: dict[str, preflight._DynamicImportBinding] | None,
) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    if node.attr == "co_filename" and self._is_passive_function_code(
        node.value, environment, scope_info
    ):
        # The filename is descriptive input, with no selected source identity.
        self._source_code_opaque_effect = True
        return preflight._DYNAMIC_OTHER
    lookups = (
        self._ordinary_importer_member_lookups.get(id(scope_info))
        if node.attr == "import_module"
        and isinstance(node.value, ast.Name)
        and isinstance(node.ctx, ast.Load)
        else None
    )
    previously_resolved = lookups is not None and lookups.get(node, True)
    if lookups is not None:
        # Any unproved visit, including an early descriptor return, vetoes this site.
        lookups[node] = False
    base = self._expression_binding(
        node.value,
        environment,
        pending,
        scope_info,
        comprehension_outer=comprehension_outer,
    )
    if (
        node.attr in preflight._DYNAMIC_LRU_CACHE_METHODS
        and not self._source_code_depth
        and self._has_current_stdlib_cache_wrapper(base)
    ):
        # Only classify the bound administration method. Calling the
        # method remains opaque, including finalizers released by clearing.
        return preflight._DYNAMIC_OTHER
    if node.attr == "__code__":
        return self._capture_source_code(base, node)
    if (
        self.source_bindings is not None
        and base.kind == "other"
        and base.origin_name is not None
        and base.origin_name.startswith("polisyos.")
    ):
        method = self.source_bindings.source_method_definition(base.origin_name, node.attr)
        if method is not None and method[0] == self.module_name:
            origin = self._selected_code_origin(method[2], node)
            return preflight._DynamicImportBinding(
                "source_method", origin_name=origin.identity, code_origin=origin
            )
    if (
        self.source_bindings is not None
        and base.kind in {"object", "other"}
        and base.origin_name in self._source_root_model_string_classes
        and node.attr == "root"
        and base.origin_name not in self.source_bindings.invalidated_source_classes
    ):
        return preflight._DYNAMIC_BUILTIN_STR
    if (
        self.source_bindings is not None
        and base.kind in {"object", "other"}
        and base.origin_name is not None
        and base.origin_name.startswith("polisyos.")
    ):
        source_class_string = self.source_bindings._source_class_constant_string_attribute(
            base.origin_name,
            node.attr,
        )
        if source_class_string is not None:
            return source_class_string
    if (
        self.source_bindings is not None
        and base.kind == "module"
        and base.name is not None
        and base.name.startswith("polisyos.")
    ):
        source_export = self.source_bindings.import_binding(
            base.name,
            node.attr,
            current_module=self.module_name,
            is_package=self.source_path.name == "__init__.py",
        )
        if source_export.kind != "ambiguous":
            return preflight._dynamic_join_with_guarded_origin((base,), source_export)
    if (
        self.source_bindings is not None
        and base.kind == "object"
        and base.origin_name is not None
        and base.origin_name.startswith("polisyos.")
    ):
        source_property_result = self.source_bindings.source_property_return_binding(
            base.origin_name,
            node.attr,
            base,
        )
        if source_property_result is not None:
            return preflight._dynamic_join_with_guarded_origin((base,), source_property_result)
        if self.source_bindings.source_method_definition(base.origin_name, node.attr):
            return preflight._DynamicImportBinding(
                "callable",
                f"source-method:{base.origin_name}::{node.attr}",
                guarded=base.guarded,
                receiver=base,
            )
    if (
        self.source_bindings is not None
        and base.kind == "other"
        and base.origin_name is not None
        and base.origin_name.startswith("polisyos.")
        and node.attr == "model_validate"
    ):
        if self.source_bindings._source_pydantic_root_model_string(base.origin_name):
            return preflight._DynamicImportBinding(
                "callable",
                f"source-model-validate:{base.origin_name}",
            )
        if self.source_bindings._source_pydantic_root_model_candidate(base.origin_name):
            return preflight._DynamicImportBinding(
                "callable",
                f"unproven-source-model-validate:{base.origin_name}",
            )
        return preflight._DYNAMIC_AMBIGUOUS
    if (
        self.source_bindings is not None
        and self.module_name is not None
        and any(
            self.source_bindings._source_class_has_effect(
                origin,
                current_module=self.module_name,
                current_environment=environment,
                stack=(),
            )
            for origin in preflight._dynamic_source_object_origins(base)
        )
    ):
        return preflight._DYNAMIC_AMBIGUOUS
    if (
        node.attr == "TYPE_CHECKING"
        and preflight._dynamic_type_checking_kind(base) == "typing_module"
    ):
        owner = preflight._dynamic_type_checking_module_owner(base)
        if (
            self._type_checking_namespace_unknown
            or owner in self._type_checking_invalidated_modules
        ):
            return self._unknown_binding(node.attr)
        return preflight._dynamic_type_checking_value_binding(str(owner))
    if base.kind in {"unknown", "ambiguous", "object", "other"}:
        self._source_code_opaque_effect = True
    value = preflight._dynamic_attribute_binding(base, node.attr)
    if self.source_bindings is not None:
        for module_name in {
            binding.name
            for binding in preflight._dynamic_binding_nodes(base)
            if binding.kind == "module" and binding.name is not None
        }:
            value = self.source_bindings._module_namespace_effect_binding(
                module_name,
                node.attr,
                value,
            )
    if lookups is not None and previously_resolved:
        member_absent = (
            base.kind == "none"
            and not preflight._is_guarded_importer_binding(base)
            and not preflight._dynamic_has_guarded_payload(base)
        )
        member_resolved = (
            base.kind == "module"
            and base.name == "importlib"
            and value.kind == "callable"
            and value.name == "importlib.import_module"
        )
        lookups[node] = member_absent or member_resolved
    return replace(value, receiver=base)


def _expression_subscript_binding(
    self: _DynamicImportSourceScanner,
    node: ast.Subscript,
    environment: dict[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
    *,
    comprehension_outer: dict[str, preflight._DynamicImportBinding] | None,
) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    mapping = self._expression_binding(
        node.value,
        environment,
        pending,
        scope_info,
        comprehension_outer=comprehension_outer,
    )
    key = self._expression_binding(
        node.slice,
        environment,
        pending,
        scope_info,
        comprehension_outer=comprehension_outer,
    )
    if mapping.kind in {"string", "builtin_str"}:
        if isinstance(node.slice, ast.Slice):
            index_bindings = tuple(
                self._expression_binding(
                    index,
                    environment,
                    pending,
                    scope_info,
                    comprehension_outer=comprehension_outer,
                )
                for index in (node.slice.lower, node.slice.upper, node.slice.step)
                if index is not None
            )
            if any(binding.kind != "builtin_int" for binding in index_bindings):
                return preflight._DYNAMIC_AMBIGUOUS
            return preflight._dynamic_join_with_guarded_origin(
                (mapping, *index_bindings),
                preflight._DYNAMIC_BUILTIN_STR,
            )
        elif key.kind != "builtin_int":
            return preflight._DYNAMIC_AMBIGUOUS
        return preflight._dynamic_join_with_guarded_origin(
            (mapping, key), preflight._DYNAMIC_BUILTIN_STR
        )
    if mapping.kind in {"sequence", "iterable"}:
        if key.kind != "builtin_int":
            return preflight._dynamic_join_with_guarded_origin(
                (mapping, key), preflight._DYNAMIC_AMBIGUOUS
            )
        key_known, index = preflight._dynamic_binding_literal_key_value(key)
        if mapping.items is not None and key_known and type(index) is int:
            try:
                selected = mapping.items[index]
            except IndexError:
                return preflight._DYNAMIC_OTHER
            return preflight._dynamic_join_with_guarded_origin((mapping, key), selected)
        if mapping.element is not None:
            return preflight._dynamic_join_with_guarded_origin((mapping, key), mapping.element)
        if mapping.items is not None and not mapping.items:
            return preflight._DYNAMIC_OTHER
        return preflight._dynamic_join_with_guarded_origin(
            (mapping, key), preflight._DYNAMIC_UNKNOWN
        )
    if mapping.kind == "type" or (
        mapping.kind == "callable"
        and mapping.name in {"builtins.list", "builtins.set", "builtins.tuple"}
    ):
        if not preflight._dynamic_binding_is_proven_nonimporter(key):
            return preflight._DYNAMIC_AMBIGUOUS
        return preflight._dynamic_join_with_guarded_origin(
            (mapping, key),
            preflight._DynamicImportBinding("type", "builtins.generic_alias"),
        )
    reflected = preflight._dynamic_mapping_lookup(mapping, key)
    reflected = self._module_registry_lookup_result(mapping, key, reflected)
    if preflight._is_unresolved_importer_binding(reflected):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: dynamic importer binding is "
            "ambiguous or unresolved through reflective subscript access"
        )
    return reflected
