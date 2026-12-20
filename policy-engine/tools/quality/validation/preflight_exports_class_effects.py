"""Selected-source helpers for the decomposition preflight: resolve source class effects and field summaries."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight


class _DynamicImportClassEffects:
    """Resolve source class effects and field summaries."""

    def _source_class_has_effect(
        self,
        source_name: str,
        *,
        current_module: str,
        current_environment: Mapping[str, preflight._DynamicImportBinding],
        stack: tuple[tuple[str, str], ...],
        seen: frozenset[str] = frozenset(),
        unknown_is_effect: bool = False,
    ) -> bool:
        """Check a finite source-base closure, conservatively bounding unknown effects."""
        from tools.quality.validation import decomposition_preflight as preflight

        if source_name in self.invalidated_source_classes:
            return True
        if source_name in seen or len(seen) >= 24:
            return True
        definition = self._source_class_definition(
            source_name,
            current_module=current_module,
            current_environment=current_environment,
            stack=stack,
        )
        if definition is None:
            return unknown_is_effect
        module, class_node, environment = definition
        if unknown_is_effect and (class_node.decorator_list or class_node.keywords):
            return True
        next_seen = seen | {source_name}
        for base in class_node.bases:
            base_expression = base.value if isinstance(base, ast.Subscript) else base
            binding = self._expression_binding(base_expression, environment, module, stack)
            alternatives = preflight._dynamic_binding_nodes(binding)
            if unknown_is_effect and (
                len(alternatives) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT
                or any(
                    item.kind not in {"other", "union"}
                    or (item.kind == "union" and not item.items)
                    or (
                        item.kind == "other"
                        and (
                            item.origin_name is None or not item.origin_name.startswith("polisyos.")
                        )
                    )
                    for item in alternatives
                )
            ):
                return True
            for alternative in alternatives:
                origin = alternative.origin_name
                if (
                    alternative.kind == "other"
                    and origin is not None
                    and origin.startswith("polisyos.")
                    and self._source_class_has_effect(
                        origin,
                        current_module=module,
                        current_environment=environment,
                        stack=stack,
                        seen=next_seen,
                        unknown_is_effect=unknown_is_effect,
                    )
                ):
                    return True
        return False

    @staticmethod
    def _plain_dict_value_name(annotation: ast.AST | None) -> str | None:
        """Return a plain ``dict`` value name without evaluating annotations."""
        if (
            not isinstance(annotation, ast.Subscript)
            or not isinstance(annotation.value, ast.Name)
            or annotation.value.id != "dict"
            or not isinstance(annotation.slice, ast.Tuple)
            or len(annotation.slice.elts) != 2
            or not isinstance(annotation.slice.elts[1], ast.Name)
        ):
            return None
        return annotation.slice.elts[1].id

    def _source_class_dict_field(
        self,
        source_name: str,
        field_name: str,
        *,
        current_module: str,
        current_environment: Mapping[str, preflight._DynamicImportBinding],
        stack: tuple[tuple[str, str], ...],
    ) -> tuple[ast.AST, str, Mapping[str, preflight._DynamicImportBinding]] | None:
        """Resolve a declared plain-dict field on a source-owned class."""
        definition = self._source_class_definition(
            source_name,
            current_module=current_module,
            current_environment=current_environment,
            stack=stack,
        )
        if definition is None:
            return None
        module, class_node, environment = definition
        if "dict" in environment:
            return None
        annotation = next(
            (
                statement.annotation
                for statement in class_node.body
                if isinstance(statement, ast.AnnAssign)
                and isinstance(statement.target, ast.Name)
                and statement.target.id == field_name
            ),
            None,
        )
        if self._plain_dict_value_name(annotation) is None:
            return None
        return annotation, module, environment

    def _source_validator_loop_value_classes(
        self,
        module: str,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        class_node: ast.ClassDef,
        environment: Mapping[str, preflight._DynamicImportBinding],
    ) -> dict[str, str]:
        """Track loop values yielded by fields typed as source-owned dictionaries."""
        class_name = f"{module}.{class_node.name}"
        local_classes: dict[str, str] = {}
        loops = sorted(
            (
                child
                for statement in node.body
                for child in ast.walk(statement)
                if isinstance(child, ast.For)
            ),
            key=lambda child: (child.lineno, child.col_offset),
        )
        for _ in range(min(len(loops), 24)):
            changed = False
            for loop in loops:
                if (
                    not isinstance(loop.target, ast.Tuple | ast.List)
                    or len(loop.target.elts) != 2
                    or not all(isinstance(item, ast.Name) for item in loop.target.elts)
                    or not isinstance(loop.iter, ast.Call)
                    or not isinstance(loop.iter.func, ast.Attribute)
                    or loop.iter.func.attr != "items"
                    or loop.iter.args
                    or loop.iter.keywords
                    or not isinstance(loop.iter.func.value, ast.Attribute)
                    or not isinstance(loop.iter.func.value.value, ast.Name)
                ):
                    continue
                receiver = loop.iter.func.value
                owner = receiver.value.id
                if owner == node.args.args[0].arg:
                    owner_class = class_name
                else:
                    owner_class = local_classes.get(owner)
                if owner_class is None:
                    continue
                field = self._source_class_dict_field(
                    owner_class,
                    receiver.attr,
                    current_module=module,
                    current_environment=environment,
                    stack=(),
                )
                if field is None:
                    continue
                annotation, _, owner_environment = field
                value_name = self._plain_dict_value_name(annotation)
                if value_name is None:
                    continue
                value_binding = owner_environment.get(value_name)
                if (
                    value_binding is None
                    or value_binding.origin_name is None
                    or not value_binding.origin_name.startswith("polisyos.")
                ):
                    continue
                value_variable = loop.target.elts[1]
                if local_classes.get(value_variable.id) != value_binding.origin_name:
                    local_classes[value_variable.id] = value_binding.origin_name
                    changed = True
            if not changed:
                break

        stores: dict[str, int] = {}
        for child in ast.walk(ast.Module(body=node.body, type_ignores=[])):
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                stores[child.id] = stores.get(child.id, 0) + 1
        return {
            name: source_name
            for name, source_name in local_classes.items()
            if stores.get(name) == 1
        }

    def _source_boolean_helper_is_safe(
        self,
        module: str,
        name: str,
        environment: Mapping[str, preflight._DynamicImportBinding],
    ) -> bool:
        """Admit only a pure, source-local boolean regex check used by a validator."""
        tree = self._module_tree(module)
        if tree is None:
            return False
        definitions = [
            statement
            for statement in tree.body
            if isinstance(statement, ast.FunctionDef) and statement.name == name
        ]
        if len(definitions) != 1:
            return False
        helper = definitions[0]
        if (
            helper.decorator_list
            or getattr(helper, "type_params", ())
            or helper.args.posonlyargs
            or len(helper.args.args) != 1
            or helper.args.kwonlyargs
            or helper.args.vararg is not None
            or helper.args.kwarg is not None
            or helper.args.defaults
            or helper.args.kw_defaults
            or not isinstance(helper.returns, ast.Name)
            or helper.returns.id != "bool"
            or len(helper.body) != 2
            or not isinstance(helper.body[0], ast.Import)
            or len(helper.body[0].names) != 1
            or helper.body[0].names[0].name != "re"
            or helper.body[0].names[0].asname is not None
            or not isinstance(helper.body[1], ast.Return)
            or not isinstance(helper.body[1].value, ast.Call)
        ):
            return False
        returned = helper.body[1].value
        if (
            not isinstance(returned.func, ast.Name)
            or returned.func.id != "bool"
            or "bool" in environment
            or len(returned.args) != 1
            or returned.keywords
        ):
            return False
        match_call = returned.args[0]
        if (
            not isinstance(match_call, ast.Call)
            or not isinstance(match_call.func, ast.Attribute)
            or not isinstance(match_call.func.value, ast.Name)
            or match_call.func.value.id != "re"
            or match_call.func.attr not in {"match", "fullmatch", "search"}
            or len(match_call.args) not in {2, 3}
            or match_call.keywords
            or not isinstance(match_call.args[-1], ast.Name)
            or match_call.args[-1].id != helper.args.args[0].arg
        ):
            return False
        pattern = self._expression_binding(match_call.args[0], environment, module, ())
        if pattern.kind != "string" or pattern.name is None:
            return False
        return len(match_call.args) == 2 or (
            isinstance(match_call.args[2], ast.Constant) and type(match_call.args[2].value) is int
        )

    def _source_validator_is_value_preserving(
        self,
        module: str,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        class_node: ast.ClassDef,
        environment: Mapping[str, preflight._DynamicImportBinding],
    ) -> bool:
        """Accept a narrow after-validator that returns its input without mutation."""
        if (
            isinstance(node, ast.AsyncFunctionDef)
            or len(node.decorator_list) != 1
            or not isinstance(node.decorator_list[0], ast.Call)
            or not isinstance(node.decorator_list[0].func, ast.Name)
            or self._source_import_identity(module, node.decorator_list[0].func.id)
            != "pydantic.model_validator"
            or len(node.args.posonlyargs) + len(node.args.args) != 1
            or node.args.kwonlyargs
            or node.args.vararg is not None
            or node.args.kwarg is not None
            or node.args.defaults
            or node.args.kw_defaults
        ):
            return False
        decorator = node.decorator_list[0]
        if (
            len(decorator.args) != 0
            or len(decorator.keywords) != 1
            or decorator.keywords[0].arg != "mode"
            or not isinstance(decorator.keywords[0].value, ast.Constant)
            or decorator.keywords[0].value.value != "after"
        ):
            return False
        parameter = (*node.args.posonlyargs, *node.args.args)[0].arg
        body = ast.Module(body=node.body, type_ignores=[])
        if any(
            isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda))
            for statement in node.body
            for child in ast.walk(statement)
            if child is not statement
        ):
            return False
        returns = [child for child in ast.walk(body) if isinstance(child, ast.Return)]
        if not returns or any(
            not isinstance(statement.value, ast.Name) or statement.value.id != parameter
            for statement in returns
        ):
            return False
        field_annotations = {
            statement.target.id: statement.annotation
            for statement in class_node.body
            if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name)
        }
        loop_value_classes = self._source_validator_loop_value_classes(
            module,
            node,
            class_node,
            environment,
        )
        for child in ast.walk(body):
            if isinstance(
                child, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.Delete)
            ):
                return False
            if isinstance(child, ast.Assign) and any(
                not isinstance(target, ast.Name) for target in child.targets
            ):
                return False
            if isinstance(child, ast.AnnAssign) and not isinstance(child.target, ast.Name):
                return False
            if isinstance(child, ast.AugAssign) and not isinstance(child.target, ast.Name):
                return False
            if isinstance(child, ast.NamedExpr) and not isinstance(child.target, ast.Name):
                return False
            if not isinstance(child, ast.Call):
                continue
            function = child.func
            if isinstance(function, ast.Name):
                if function.id == "ValueError" and function.id not in environment:
                    continue
                if function.id in {"isinstance", "set", "sorted", "len", "bool"}:
                    if function.id in environment:
                        return False
                    continue
                helper = next(
                    (
                        statement
                        for statement in self._module_tree(module).body
                        if isinstance(statement, ast.FunctionDef) and statement.name == function.id
                    ),
                    None,
                )
                if helper is not None and self._source_boolean_helper_is_safe(
                    module,
                    function.id,
                    environment,
                ):
                    continue
                return False
            if isinstance(function, ast.Attribute) and function.attr == "items":
                receiver = function.value
                if isinstance(receiver, ast.Attribute) and isinstance(receiver.value, ast.Name):
                    if receiver.value.id == parameter:
                        annotation = field_annotations.get(receiver.attr)
                        if (
                            "dict" not in environment
                            and self._plain_dict_value_name(annotation) is not None
                            and not child.args
                            and not child.keywords
                        ):
                            continue
                    elif receiver.value.id in loop_value_classes:
                        if (
                            self._source_class_dict_field(
                                loop_value_classes[receiver.value.id],
                                receiver.attr,
                                current_module=module,
                                current_environment=environment,
                                stack=(),
                            )
                            is not None
                            and not child.args
                            and not child.keywords
                        ):
                            continue
            return False
        return True

    def _source_class_is_summarizable(
        self,
        source_name: str,
        *,
        current_module: str,
        current_environment: Mapping[str, preflight._DynamicImportBinding],
        stack: tuple[tuple[str, str], ...],
        seen: frozenset[str] = frozenset(),
    ) -> bool:
        """Verify a source class hierarchy has no opaque construction/access hooks."""
        from tools.quality.validation import decomposition_preflight as preflight

        if source_name in seen or len(seen) >= 24:
            return False
        definition = self._source_class_definition(
            source_name,
            current_module=current_module,
            current_environment=current_environment,
            stack=stack,
        )
        if definition is None:
            return False
        module, class_node, environment = definition
        if class_node.decorator_list or class_node.keywords:
            return False
        for statement in class_node.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if statement.name in preflight._DYNAMIC_SOURCE_CLASS_HOOKS:
                    return False
                if statement.decorator_list and not self._source_validator_is_value_preserving(
                    module,
                    statement,
                    class_node,
                    environment,
                ):
                    return False
            if isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
                targets = (
                    statement.targets
                    if isinstance(statement, ast.Assign | ast.Delete)
                    else (statement.target,)
                )
                if any(
                    name in preflight._DYNAMIC_SOURCE_CLASS_HOOKS
                    for target in targets
                    for name in self._simple_target_names(target)
                ):
                    return False

        next_seen = seen | {source_name}
        for base in class_node.bases:
            base_expression = base.value if isinstance(base, ast.Subscript) else base
            if isinstance(base, ast.Subscript) and any(
                isinstance(node, (ast.Call, ast.Lambda, ast.NamedExpr, ast.Await, ast.Yield))
                for node in ast.walk(base.slice)
            ):
                return False
            binding = self._expression_binding(
                base_expression,
                environment,
                module,
                stack,
            )
            if binding.origin_name is not None and binding.origin_name.startswith("polisyos."):
                if not self._source_class_is_summarizable(
                    binding.origin_name,
                    current_module=module,
                    current_environment=environment,
                    stack=stack,
                    seen=next_seen,
                ):
                    return False
                continue
            if isinstance(base_expression, ast.Name) and base_expression.id == "object":
                if base_expression.id not in environment:
                    continue
            imported_base = (
                self._source_import_identity(module, base_expression.id)
                if isinstance(base_expression, ast.Name)
                else None
            )
            if imported_base not in preflight._DYNAMIC_SOURCE_CLASS_SAFE_EXTERNAL_BASES:
                return False
        return True

    def _source_class_field_defaults(
        self,
        source_name: str,
        *,
        current_module: str,
        current_environment: Mapping[str, preflight._DynamicImportBinding],
        stack: tuple[tuple[str, str], ...],
        seen: frozenset[str] = frozenset(),
    ) -> dict[str, preflight._DynamicImportBinding] | None:
        """Collect source-declared instance fields and defaults through safe bases."""
        if source_name in seen or len(seen) >= 24:
            return None
        definition = self._source_class_definition(
            source_name,
            current_module=current_module,
            current_environment=current_environment,
            stack=stack,
        )
        if definition is None:
            return None
        module, class_node, environment = definition
        result: dict[str, preflight._DynamicImportBinding] = {}
        next_seen = seen | {source_name}
        for base in class_node.bases:
            base_expression = base.value if isinstance(base, ast.Subscript) else base
            binding = self._expression_binding(base_expression, environment, module, stack)
            if binding.origin_name is not None and binding.origin_name.startswith("polisyos."):
                inherited = self._source_class_field_defaults(
                    binding.origin_name,
                    current_module=module,
                    current_environment=environment,
                    stack=stack,
                    seen=next_seen,
                )
                if inherited is None:
                    return None
                result.update(inherited)
        for statement in class_node.body:
            if not isinstance(statement, ast.AnnAssign) or not isinstance(
                statement.target, ast.Name
            ):
                continue
            result[statement.target.id] = self._source_model_field_default(
                statement.value,
                environment=environment,
                module=module,
                stack=stack,
            )
        return result

    def _source_model_field_default(
        self,
        expression: ast.AST | None,
        *,
        environment: Mapping[str, preflight._DynamicImportBinding],
        module: str,
        stack: tuple[tuple[str, str], ...],
    ) -> preflight._DynamicImportBinding:
        """Summarize literal Pydantic field defaults without evaluating factories."""
        from tools.quality.validation import decomposition_preflight as preflight

        if expression is None:
            return preflight._DYNAMIC_AMBIGUOUS
        if not isinstance(expression, ast.Call) or not isinstance(expression.func, ast.Name):
            return self._expression_binding(expression, environment, module, stack)
        if (
            self._source_import_identity(module, expression.func.id) != "pydantic.Field"
            or expression.func.id not in environment
            or (expression.args and expression.keywords)
        ):
            return preflight._DYNAMIC_AMBIGUOUS
        if expression.args:
            default = expression.args[0]
            if isinstance(default, ast.Constant) and default.value is Ellipsis:
                return preflight._DYNAMIC_AMBIGUOUS
            return self._expression_binding(default, environment, module, stack)
        keyword_defaults = [keyword for keyword in expression.keywords if keyword.arg == "default"]
        if len(keyword_defaults) == 1:
            return self._expression_binding(
                keyword_defaults[0].value,
                environment,
                module,
                stack,
            )
        factories = [keyword for keyword in expression.keywords if keyword.arg == "default_factory"]
        if len(factories) != 1 or not isinstance(factories[0].value, ast.Name):
            return preflight._DYNAMIC_AMBIGUOUS
        factory = factories[0].value.id
        if factory == "dict" and factory not in environment:
            return preflight._dynamic_mapping_binding((), ())
        if factory in {"list", "tuple", "set", "frozenset"} and factory not in environment:
            return preflight._dynamic_sequence_binding(
                (),
                kind="iterable" if factory in {"set", "frozenset"} else "sequence",
            )
        return preflight._DYNAMIC_AMBIGUOUS

    def _deferred_source_class_instance_binding(
        self,
        node: ast.Call,
        source_name: str,
        environment: Mapping[str, preflight._DynamicImportBinding],
        module: str,
        stack: tuple[tuple[str, str], ...],
        *,
        argument_values: Mapping[str, preflight._DynamicImportBinding] | None = None,
        argument_bindings: Sequence[preflight._DynamicImportBinding] | None = None,
    ) -> preflight._DynamicImportBinding:
        """Keep unknown source-class fields unresolved until a consumer selects one."""
        from tools.quality.validation import decomposition_preflight as preflight

        if argument_bindings is None:
            values = [
                self._expression_binding(argument, environment, module, stack)
                for argument in node.args
            ]
            values.extend(
                self._expression_binding(keyword.value, environment, module, stack)
                for keyword in node.keywords
            )
        else:
            values = list(argument_bindings)

        fields: dict[str, preflight._DynamicImportBinding] = {}
        positional_count = len(node.args)
        for index, keyword in enumerate(node.keywords):
            if keyword.arg is None:
                continue
            value = (
                argument_values[keyword.arg]
                if argument_values is not None and keyword.arg in argument_values
                else values[positional_count + index]
            )
            fields[keyword.arg] = preflight._dynamic_join_with_guarded_origin(
                (value,),
                replace(
                    preflight._DYNAMIC_DEFERRED, name=value.name, origin_name=value.origin_name
                ),
            )

        keys = tuple(preflight._dynamic_string_binding(name) for name in fields)
        return preflight._DynamicImportBinding(
            "object",
            source_name,
            guarded=any(value.guarded for value in values),
            items=keys,
            values=tuple(fields.values()),
            opaque_payload_origins=(source_name,)
            if self._source_class_definition(
                source_name, current_module=module, current_environment=environment, stack=stack
            )
            is not None
            and any(
                preflight._is_guarded_importer_binding(value)
                or preflight._dynamic_import_namespace_origins(value)
                or preflight._dynamic_has_guarded_payload(value)
                or value.opaque_payload_origins
                for value in values
            )
            else (),
        )

    def _source_class_instance_binding(
        self,
        node: ast.Call,
        source_name: str,
        environment: Mapping[str, preflight._DynamicImportBinding],
        module: str,
        stack: tuple[tuple[str, str], ...],
        *,
        argument_values: Mapping[str, preflight._DynamicImportBinding] | None = None,
        argument_bindings: Sequence[preflight._DynamicImportBinding] | None = None,
    ) -> preflight._DynamicImportBinding:
        """Summarize named fields, deferring opaque source-class fields to use sites."""
        from tools.quality.validation import decomposition_preflight as preflight

        if not source_name.startswith("polisyos."):
            return preflight._DYNAMIC_AMBIGUOUS
        if (
            node.args
            or any(keyword.arg is None for keyword in node.keywords)
            or self._expression_binding(node.func, environment, module, stack).guarded
            or not self._source_class_is_summarizable(
                source_name,
                current_module=module,
                current_environment=environment,
                stack=stack,
            )
        ):
            return self._deferred_source_class_instance_binding(
                node,
                source_name,
                environment,
                module,
                stack,
                argument_values=argument_values,
                argument_bindings=argument_bindings,
            )
        fields = self._source_class_field_defaults(
            source_name,
            current_module=module,
            current_environment=environment,
            stack=stack,
        )
        if fields is None:
            return self._deferred_source_class_instance_binding(
                node,
                source_name,
                environment,
                module,
                stack,
                argument_values=argument_values,
                argument_bindings=argument_bindings,
            )
        explicit: dict[str, preflight._DynamicImportBinding] = {}
        for keyword in node.keywords:
            if keyword.arg is None or keyword.arg not in fields or keyword.arg in explicit:
                return self._deferred_source_class_instance_binding(
                    node,
                    source_name,
                    environment,
                    module,
                    stack,
                    argument_values=argument_values,
                    argument_bindings=argument_bindings,
                )
            explicit[keyword.arg] = (
                argument_values[keyword.arg]
                if argument_values is not None and keyword.arg in argument_values
                else self._expression_binding(keyword.value, environment, module, stack)
            )
            if argument_values is not None and keyword.arg not in argument_values:
                return preflight._DYNAMIC_AMBIGUOUS
        fields.update(explicit)
        names = tuple(fields)
        values = tuple(fields[name] for name in names)
        return preflight._DynamicImportBinding(
            "object",
            source_name,
            guarded=any(value.guarded for value in values),
            items=tuple(preflight._dynamic_string_binding(name) for name in names),
            values=values,
            origin_name=source_name,
        )
