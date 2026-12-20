"""Track call argument and receiver bindings for runtime import analysis."""

from __future__ import annotations

import ast
import inspect
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_runtime_collector import (
        _RuntimeImportCollector as _Collector,
    )


class _RuntimeCallBindingMixin:
    """Provide call argument and receiver binding to the collector."""

    def _parameter_is_referenced(
        self: _Collector, function: ast.FunctionDef | ast.AsyncFunctionDef, parameter: str
    ) -> bool:
        """Find formal uses in the body, including aliases and closures."""
        return any(
            isinstance(child, ast.Name) and child.id == parameter
            for statement in function.body
            for child in ast.walk(statement)
        )

    def _parameter_call_usage(
        self: _Collector, function: ast.FunctionDef | ast.AsyncFunctionDef, parameter: str
    ) -> str | None:
        """Classify a formal's use as a direct or unsupported call target.

        A binding is a callback only when it is actually used as a call target.
        Mere reads (for example, ``selected = inherited``) do not make the
        imported value a callback. Calls through subscripts or attributes remain
        explicit not-established observations rather than being guessed.
        """
        direct = False
        indirect = False

        class _CallTargetUsage(ast.NodeVisitor):
            def __init__(self) -> None:
                self.nested_scope = 0

            def visit_Call(self, node: ast.Call) -> None:
                nonlocal direct, indirect
                formal_names = {
                    child.id
                    for child in ast.walk(node.func)
                    if isinstance(child, ast.Name) and child.id == parameter
                }
                if formal_names:
                    if (
                        self.nested_scope == 0
                        and isinstance(node.func, ast.Name)
                        and node.func.id == parameter
                    ):
                        direct = True
                    else:
                        indirect = True
                self.generic_visit(node)

            def _visit_nested_scope(self, node: ast.AST) -> None:
                self.nested_scope += 1
                self.generic_visit(node)
                self.nested_scope -= 1

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self._visit_nested_scope(node)

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self._visit_nested_scope(node)

            def visit_Lambda(self, node: ast.Lambda) -> None:
                self._visit_nested_scope(node)

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                self._visit_nested_scope(node)

        visitor = _CallTargetUsage()
        for statement in function.body:
            visitor.visit(statement)
        if indirect:
            return "indirect"
        if direct:
            return "direct"
        return None

    def _source_class_is_subclass(
        self: _Collector,
        candidate: tuple[str, str],
        base: tuple[str, str],
        seen: frozenset[tuple[str, str]] = frozenset(),
    ) -> bool:
        if candidate == base:
            return True
        if candidate in seen:
            return False
        return any(
            self._source_class_is_subclass(parent, base, seen | {candidate})
            for parent in self.source_class_bases.get(candidate, set())
        )

    def _method_descriptor_symbols(
        self: _Collector, function: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> tuple[set[str], bool]:
        """Resolve descriptor decorators by binding identity, not final spelling."""
        symbols: set[str] = set()
        unknown = False
        for decorator in function.decorator_list:
            resolved = self._known_builtin_symbol(decorator)
            if resolved in {"staticmethod", "classmethod"}:
                symbols.add(resolved)
            else:
                unknown = True
        return symbols, unknown

    def _method_receiver_binding(
        self: _Collector,
        node: ast.Call,
        function: ast.FunctionDef | ast.AsyncFunctionDef,
        reference: tuple[str, str, int, int],
        *,
        receiver_knowledge: preflight._BindingKnowledge | None = None,
    ) -> tuple[preflight._BindingKnowledge | None, str | None, bool]:
        """Bind self/cls using the receiver captured before argument evaluation."""
        from tools.quality.validation import decomposition_preflight as preflight

        class_name, separator, method_name = reference[1].rpartition(".")
        if not separator or (reference[0], class_name) not in self.class_index:
            return None, None, False
        positional = [*function.args.posonlyargs, *function.args.args]
        if not positional:
            return None, None, False
        decorator_names, unknown_descriptor = self._method_descriptor_symbols(function)
        if unknown_descriptor:
            return None, None, False
        if "staticmethod" in decorator_names and "classmethod" in decorator_names:
            return None, None, False
        receiver_parameter = positional[0].arg
        if "staticmethod" in decorator_names:
            return None, receiver_parameter, True
        if not isinstance(node.func, ast.Attribute) or node.func.attr != method_name:
            return None, None, False
        receiver = (
            receiver_knowledge
            if receiver_knowledge is not None
            else self._knowledge_for_expression(node.func.value)
        )
        receiver_classes = self._class_targets_from_knowledge(receiver)
        receiver_classes.update(
            class_target
            for target in receiver.targets_for("instance")
            if (class_target := preflight._instance_class_for_target(target)) is not None
        )
        owner_class = (reference[0], class_name)
        if "classmethod" in decorator_names:
            matching = {
                candidate
                for candidate in receiver_classes
                if self._source_class_is_subclass(candidate, owner_class)
            }
            if matching:
                bound = preflight._BindingKnowledge(
                    frozenset(
                        preflight._BindingTarget("class", module, symbol)
                        for module, symbol in matching
                    ),
                    receiver.possible_unknown,
                    receiver.source_value_origins,
                )
            else:
                bound = preflight._BindingKnowledge(
                    possible_unknown=True,
                    source_value_origins=receiver.source_value_origins,
                )
            return bound, receiver_parameter, True
        matching_instances = {
            target
            for target in receiver.targets_for("instance")
            if (class_target := preflight._instance_class_for_target(target)) is not None
            and self._source_class_is_subclass(class_target, owner_class)
        }
        if matching_instances:
            return (
                preflight._BindingKnowledge(
                    frozenset(matching_instances),
                    receiver.possible_unknown,
                    receiver.source_value_origins,
                ),
                receiver_parameter,
                True,
            )
        if receiver_classes:
            # Entry through Class.method is unbound: receiver is explicit, but is
            # still not a callback formal.
            return None, receiver_parameter, True
        return (
            preflight._BindingKnowledge(
                possible_unknown=True,
                source_value_origins=receiver.source_value_origins,
            ),
            receiver_parameter,
            True,
        )

    def _visit_call_argument_expression(
        self: _Collector,
        expression: ast.AST,
        captured: dict[int, preflight._BindingKnowledge],
        *,
        expand_literal: bool = False,
    ) -> preflight._BindingKnowledge:
        """Visit one argument and freeze any statically expanded values."""
        if expand_literal and isinstance(expression, (ast.Tuple, ast.List)):
            for item in expression.elts:
                self.visit(item)
                captured[id(item)] = self._knowledge_for_expression(item)
            knowledge = self._knowledge_for_expression(expression)
        elif expand_literal and isinstance(expression, ast.Dict):
            for key, value in zip(expression.keys, expression.values, strict=True):
                if key is not None:
                    self.visit(key)
                    captured[id(key)] = self._knowledge_for_expression(key)
                self.visit(value)
                captured[id(value)] = self._knowledge_for_expression(value)
            knowledge = self._knowledge_for_expression(expression)
        else:
            self.visit(expression)
            knowledge = self._knowledge_for_expression(expression)
        captured[id(expression)] = knowledge
        return knowledge

    def _call_argument_bindings(
        self: _Collector,
        node: ast.Call,
        function: ast.FunctionDef | ast.AsyncFunctionDef,
        reference: tuple[str, str, int, int],
        *,
        bound_receiver: preflight._BindingKnowledge | None = None,
        evaluated_argument_knowledge: Mapping[int, preflight._BindingKnowledge] | None = None,
    ) -> tuple[dict[str, preflight._BindingKnowledge], list[preflight._BindingKnowledge]]:
        """Bind call inputs from their evaluated values and captured defaults."""
        from tools.quality.validation import decomposition_preflight as preflight

        captured_values = evaluated_argument_knowledge or {}

        def argument_knowledge(value: ast.AST) -> preflight._BindingKnowledge:
            captured = captured_values.get(id(value))
            return captured if captured is not None else self._knowledge_for_expression(value)

        default_bindings = (
            self.function_default_bindings.get(reference, {})
            if reference[0] == self.module
            else self.external_function_default_bindings.get(reference, {})
        )
        parameters: list[inspect.Parameter] = []
        positional = [*function.args.posonlyargs, *function.args.args]
        positional_default_names = {
            parameter.arg
            for parameter in positional[len(positional) - len(function.args.defaults) :]
        }
        keyword_default_names = {
            parameter.arg
            for parameter, default in zip(
                function.args.kwonlyargs, function.args.kw_defaults, strict=True
            )
            if default is not None
        }

        def parameter_default(name: str, has_default: bool) -> Any:
            if not has_default:
                return inspect.Parameter.empty
            return preflight._CapturedDefault(
                default_bindings.get(name, preflight._BindingKnowledge(possible_unknown=True))
            )

        for argument in function.args.posonlyargs:
            parameters.append(
                inspect.Parameter(
                    argument.arg,
                    inspect.Parameter.POSITIONAL_ONLY,
                    default=parameter_default(
                        argument.arg, argument.arg in positional_default_names
                    ),
                )
            )
        for argument in function.args.args:
            parameters.append(
                inspect.Parameter(
                    argument.arg,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    default=parameter_default(
                        argument.arg, argument.arg in positional_default_names
                    ),
                )
            )
        if function.args.vararg is not None:
            parameters.append(
                inspect.Parameter(function.args.vararg.arg, inspect.Parameter.VAR_POSITIONAL)
            )
        for argument, default in zip(
            function.args.kwonlyargs, function.args.kw_defaults, strict=True
        ):
            parameters.append(
                inspect.Parameter(
                    argument.arg,
                    inspect.Parameter.KEYWORD_ONLY,
                    default=parameter_default(argument.arg, argument.arg in keyword_default_names),
                )
            )
        if function.args.kwarg is not None:
            parameters.append(
                inspect.Parameter(function.args.kwarg.arg, inspect.Parameter.VAR_KEYWORD)
            )

        try:
            signature = inspect.Signature(parameters)
        except ValueError:
            # A malformed or otherwise unsupported signature cannot justify a
            # complete callback binding claim.
            all_values = [*node.args, *(keyword.value for keyword in node.keywords)]
            unbound = [argument_knowledge(value) for value in all_values]
            unbound.extend(
                default_bindings[name]
                for name in default_bindings
                if self._parameter_is_referenced(function, name)
            )
            return {}, unbound

        positional_values: list[Any] = (
            [preflight._CapturedDefault(bound_receiver)] if bound_receiver is not None else []
        )
        keyword_values: dict[str, ast.AST] = {}
        unknown_expansion = False
        for actual in node.args:
            if not isinstance(actual, ast.Starred):
                positional_values.append(actual)
                continue
            value = actual.value
            if isinstance(value, (ast.Tuple, ast.List)) and all(
                not isinstance(item, ast.Starred) for item in value.elts
            ):
                positional_values.extend(value.elts)
            else:
                unknown_expansion = True
        for keyword in node.keywords:
            if keyword.arg is not None:
                if keyword.arg in keyword_values:
                    unknown_expansion = True
                keyword_values[keyword.arg] = keyword.value
                continue
            value = keyword.value
            if isinstance(value, ast.Dict):
                for key, item in zip(value.keys, value.values, strict=True):
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        if key.value in keyword_values:
                            unknown_expansion = True
                        keyword_values[key.value] = item
                    else:
                        unknown_expansion = True
            else:
                unknown_expansion = True

        if unknown_expansion:
            all_values = [*node.args, *(keyword.value for keyword in node.keywords)]
            unbound = [argument_knowledge(value) for value in all_values]
            unbound.extend(
                default_bindings[name]
                for name in default_bindings
                if self._parameter_is_referenced(function, name)
            )
            return {}, unbound

        try:
            bound = signature.bind(*positional_values, **keyword_values)
        except TypeError:
            # Calls which fail Python's own arity/duplicate rules never enter
            # the source callee, so their arguments do not transfer callbacks.
            return {}, []
        bound.apply_defaults()

        def value_knowledge(value: Any) -> preflight._BindingKnowledge:
            if isinstance(value, preflight._CapturedDefault):
                return value.knowledge
            if isinstance(value, ast.AST):
                return argument_knowledge(value)
            if isinstance(value, (tuple, list)):
                child_knowledge = tuple(value_knowledge(item) for item in value)
                knowledge = preflight._BindingKnowledge()
                for child in child_knowledge:
                    knowledge = knowledge.join(child)
                source_items = tuple(
                    child.source_value or preflight._DYNAMIC_UNKNOWN for child in child_knowledge
                )
                return replace(
                    knowledge, source_value=preflight._dynamic_sequence_binding(source_items)
                )
            if isinstance(value, dict):
                names = tuple(value)
                child_knowledge = tuple(value_knowledge(value[name]) for name in names)
                knowledge = preflight._BindingKnowledge()
                for child in child_knowledge:
                    knowledge = knowledge.join(child)
                source_keys = tuple(preflight._dynamic_string_binding(str(name)) for name in names)
                source_values = tuple(
                    child.source_value or preflight._DYNAMIC_UNKNOWN for child in child_knowledge
                )
                return replace(
                    knowledge,
                    source_value=preflight._dynamic_mapping_binding(source_keys, source_values),
                )
            return preflight._BindingKnowledge(possible_unknown=True)

        return (
            {name: value_knowledge(value) for name, value in bound.arguments.items()},
            [],
        )
