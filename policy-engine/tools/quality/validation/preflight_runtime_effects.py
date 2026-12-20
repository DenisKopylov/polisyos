"""Track call effects and callback observations for runtime import analysis."""
# ruff: noqa: N802

from __future__ import annotations

import ast
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_runtime_collector import (
        _RuntimeImportCollector as _Collector,
    )


class _RuntimeCallEffectMixin:
    """Provide call effects and callback observation to the collector."""

    def _record_source_call_context(
        self: _Collector,
        node: ast.Call,
        *,
        frame: preflight._EvaluatedCallFrame,
    ) -> None:
        """Queue source callees with one frozen, ordered call frame."""
        targets = set(frame.callable_targets)
        evaluated_arguments = dict(frame.argument_knowledge)
        contextual_targets: set[tuple[str, str, int, int]] = set()
        local_contexts: list[preflight._SourceCallContext] = []
        for reference in sorted(targets):
            if reference[0] not in self.module_names:
                continue
            function = self.source_functions.get(reference)
            if function is None:
                continue
            receiver_knowledge, _receiver_parameter, descriptor_known = (
                self._method_receiver_binding(
                    node,
                    function,
                    reference,
                    receiver_knowledge=frame.receiver_knowledge,
                )
            )
            if "." in reference[1] and not descriptor_known:
                continue
            bindings, unbound = self._call_argument_bindings(
                node,
                function,
                reference,
                bound_receiver=receiver_knowledge,
                evaluated_argument_knowledge=evaluated_arguments,
            )
            if unbound:
                continue
            context = tuple(sorted(bindings.items()))
            if reference[0] == self.module:
                local_contexts.append((reference, context))
            else:
                self.called_with_bindings.add((reference, context))
            contextual_targets.add(reference)

        if local_contexts:
            self.pending_local_call_contexts.append(
                tuple(sorted(local_contexts, key=lambda item: item[0]))
            )

        # Keep existing conservative traversal for external functions, unsupported
        # descriptors, and calls whose source signature cannot be bound.
        self._record_targets(targets - contextual_targets)

    def _drain_local_call_contexts(self: _Collector) -> None:
        """Join possible callees from the same evaluated call, never last-wins."""
        while self.pending_local_call_contexts:
            contexts = self.pending_local_call_contexts.pop()
            base = self._snapshot_bindings()
            branch_states: list[tuple[Any, ...]] = []
            for reference, context in contexts:
                self._restore_bindings(base)
                self.visit_callable(reference, parameter_bindings=dict(context))
                branch_states.append(self._snapshot_bindings())
            if len(branch_states) == 1:
                self._restore_bindings(branch_states[0])
            elif branch_states:
                self._merge_binding_states(branch_states)

    def _apply_global_effect(
        self: _Collector, name: str, effect: preflight._GlobalEffect, *, shadowed_names: set[str]
    ) -> None:
        knowledge, type_kind = effect
        if name not in shadowed_names:
            self._clear_name_bindings({name})
            self._write_binding_knowledge(name, knowledge)
            if type_kind is None:
                self.type_checking_bindings.pop(name, None)
            else:
                self.type_checking_bindings[name] = type_kind
        if self.global_effect_frames:
            # Calls execute in source order; later definite writes replace earlier
            # effects. Conditional writes are joined by the branch merge.
            self.global_effect_frames[-1][name] = (knowledge, type_kind)

    def _record_source_callback_argument(
        self: _Collector,
        node: ast.Call,
        *,
        frame: preflight._EvaluatedCallFrame,
    ) -> None:
        """Transfer callbacks from their frozen left-to-right call values."""
        from tools.quality.validation import decomposition_preflight as preflight

        argument_knowledge = dict(frame.argument_knowledge)

        def captured(value: ast.AST) -> preflight._BindingKnowledge:
            knowledge = argument_knowledge.get(id(value))
            if knowledge is not None:
                return knowledge
            return self._knowledge_for_expression(value)

        references = {
            reference for reference in frame.callable_targets if reference[0] in self.module_names
        }
        if not references:
            return

        callback_values: list[preflight._BindingKnowledge] = []
        for reference in references:
            module, symbol, _line, _column = reference
            function = self.source_functions.get(reference)
            receiver_knowledge: preflight._BindingKnowledge | None = None
            receiver_parameter: str | None = None
            descriptor_known = False
            if function is not None:
                receiver_knowledge, receiver_parameter, descriptor_known = (
                    self._method_receiver_binding(
                        node,
                        function,
                        reference,
                        receiver_knowledge=frame.receiver_knowledge,
                    )
                )
            if function is None or ("." in symbol and not descriptor_known):
                callback_values.extend(
                    captured(argument.value if isinstance(argument, ast.Starred) else argument)
                    for argument in node.args
                )
                callback_values.extend(captured(keyword.value) for keyword in node.keywords)
                if function is not None:
                    defaults = (
                        self.function_default_bindings.get(reference, {})
                        if module == self.module
                        else self.external_function_default_bindings.get(reference, {})
                    )
                    callback_values.extend(
                        knowledge
                        for parameter, knowledge in defaults.items()
                        if self._parameter_call_usage(function, parameter) is not None
                    )
                continue

            bindings, unbound = self._call_argument_bindings(
                node,
                function,
                reference,
                bound_receiver=receiver_knowledge,
                evaluated_argument_knowledge=argument_knowledge,
            )
            callback_values.extend(unbound)
            for parameter, knowledge in bindings.items():
                if parameter == receiver_parameter:
                    continue
                usage = self._parameter_call_usage(function, parameter)
                if usage is None:
                    continue
                invocation = self._callable_targets_for_knowledge(knowledge)
                source_callbacks = {
                    target
                    for target in invocation.known_possible_targets
                    if target.kind == "callable" and target.module in self.module_names
                }
                if not source_callbacks and not knowledge.source_value_origins:
                    continue
                if (
                    usage == "direct"
                    and source_callbacks
                    and not knowledge.possible_unknown
                    and invocation.definitely_resolved
                ):
                    # The enclosing call context already carries these exact
                    # bindings into this source function. Its Call.func is then
                    # traversed as an ordinary source call with its own context.
                    continue
                # Possible targets and unmodeled subscript/member callback forms
                # remain explicit notest observations, even when known targets exist.
                callback_values.append(knowledge)

        callback_knowledge = preflight._BindingKnowledge()
        callback_classes: set[tuple[str, str]] = set()
        callback_targets: set[tuple[str, str, int, int]] = set()
        found_callback_argument = False
        for value_knowledge in callback_values:
            invocation = self._callable_targets_for_knowledge(value_knowledge)
            source_callbacks = {
                target
                for target in invocation.known_possible_targets
                if target.kind == "callable" and target.module in self.module_names
            }
            if not source_callbacks and not value_knowledge.source_value_origins:
                continue
            found_callback_argument = True
            callback_knowledge = callback_knowledge.join(value_knowledge).join(invocation)
            callback_targets.update(
                (target.module, target.symbol or "", target.line, target.column)
                for target in source_callbacks
            )
            callback_targets.update(
                (target.module, target.symbol or "", target.line, target.column)
                for target in value_knowledge.source_value_origins
                if target.kind == "callable" and target.module in self.module_names
            )
            callback_classes.update(
                (target.module, target.symbol or "")
                for target in value_knowledge.known_possible_targets
                if target.kind == "class" and target.symbol is not None
            )
            callback_classes.update(
                instance_class
                for target in value_knowledge.known_possible_targets
                if (instance_class := preflight._instance_class_for_target(target)) is not None
            )
        if not found_callback_argument:
            return
        reasons = {"source_callback_argument_not_summarized"}
        self._record_dispatch_observation(
            node,
            receiver_form="CallbackArgument",
            class_targets=callback_classes,
            callable_targets=callback_targets,
            reasons=reasons,
            binding_knowledge=self._observation_knowledge(
                callback_knowledge,
                callback_classes,
                callback_targets,
                reasons,
            ),
            record_unresolved_value=True,
        )

    def visit_Call(self: _Collector, node: ast.Call) -> None:
        # Python evaluates the callable expression first. Visiting it also applies
        # any nested source-call effects before the outer target is captured.
        from tools.quality.validation import decomposition_preflight as preflight

        self.visit(node.func)
        callable_targets = frozenset(self._callable_target(node.func))
        class_targets = frozenset(self._class_targets(node.func))
        callable_knowledge = self._knowledge_for_expression(node.func)
        receiver_knowledge = (
            self._knowledge_for_expression(node.func.value)
            if isinstance(node.func, ast.Attribute)
            else None
        )
        builtin_symbol = self._known_builtin_symbol(node.func)
        self._record_dispatch_resolution(node.func, call=node)

        captured_arguments: dict[int, preflight._BindingKnowledge] = {}
        actuals: list[tuple[int, int, ast.AST, str]] = []
        actuals.extend(
            (argument.lineno, argument.col_offset, argument, "positional") for argument in node.args
        )
        actuals.extend(
            (keyword.lineno, keyword.col_offset, keyword.value, "keyword")
            for keyword in node.keywords
        )
        for _line, _column, expression, kind in sorted(
            actuals, key=lambda item: (item[0], item[1])
        ):
            if kind == "positional" and isinstance(expression, ast.Starred):
                value_knowledge = self._visit_call_argument_expression(
                    expression.value,
                    captured_arguments,
                    expand_literal=True,
                )
                exact_literal = isinstance(expression.value, (ast.Tuple, ast.List)) and all(
                    not isinstance(item, ast.Starred) for item in expression.value.elts
                )
                captured_arguments[id(expression)] = (
                    value_knowledge
                    if exact_literal
                    else value_knowledge.join(preflight._BindingKnowledge(possible_unknown=True))
                )
            elif kind == "keyword" and isinstance(expression, ast.Dict):
                self._visit_call_argument_expression(
                    expression, captured_arguments, expand_literal=True
                )
            else:
                value_knowledge = self._visit_call_argument_expression(
                    expression, captured_arguments
                )
                if kind == "keyword":
                    keyword = next(item for item in node.keywords if item.value is expression)
                    if keyword.arg is None:
                        captured_arguments[id(expression)] = value_knowledge.join(
                            preflight._BindingKnowledge(possible_unknown=True)
                        )

        frame = preflight._EvaluatedCallFrame(
            callable_targets=callable_targets,
            class_targets=class_targets,
            callable_knowledge=callable_knowledge,
            receiver_knowledge=receiver_knowledge,
            argument_knowledge=tuple(sorted(captured_arguments.items())),
            builtin_symbol=builtin_symbol,
        )
        site_key = (node.lineno, node.col_offset)
        if site_key in self.source_value_observation_sites:
            observed_slots: dict[str, preflight._DynamicImportBinding] = {}
            for index, argument in enumerate(node.args):
                knowledge = captured_arguments.get(id(argument))
                observed_slots[f"positional:{index}"] = (
                    knowledge.source_value
                    if knowledge and knowledge.source_value is not None
                    else preflight._DYNAMIC_UNKNOWN
                )
            for keyword in node.keywords:
                knowledge = captured_arguments.get(id(keyword.value))
                slot = f"keyword:{keyword.arg}" if keyword.arg is not None else "keyword:**"
                observed_slots[slot] = (
                    knowledge.source_value
                    if knowledge and knowledge.source_value is not None
                    else preflight._DYNAMIC_UNKNOWN
                )

            targets = set(callable_knowledge.known_possible_targets)
            targets.update(
                preflight._BindingTarget("callable", *reference) for reference in callable_targets
            )
            targets.update(
                preflight._BindingTarget("class", module, symbol)
                for module, symbol in class_targets
            )
            if builtin_symbol is not None:
                targets.add(preflight._BindingTarget("builtin", "builtins", builtin_symbol))
            target_rows = [
                {
                    "kind": target.kind,
                    "module": target.module,
                    "symbol": target.symbol,
                    "line": target.line,
                    "column": target.column,
                }
                for target in sorted(targets, key=lambda item: item.sort_key())
            ]
            if self.source_value_target_names is not None:
                value_target_names = {
                    f"{target['module']}.{target['symbol']}"
                    for target in target_rows
                    if target["kind"] in {"import", "builtin"}
                    and isinstance(target["module"], str)
                    and isinstance(target["symbol"], str)
                }
                if not (value_target_names & self.source_value_target_names):
                    observed_slots.clear()
            target_unknown = callable_knowledge.possible_unknown or not target_rows
            previous = self.source_value_call_observations.get(
                site_key, {"slots": {}, "call_targets": [], "call_target_unknown": False}
            )
            joined_slots = dict(previous.get("slots", {}))
            for slot, value in observed_slots.items():
                prior_value = joined_slots.get(slot)
                joined_slots[slot] = (
                    preflight._join_dynamic_bindings((prior_value, value)) if prior_value else value
                )
            joined_targets = {
                (
                    str(target["kind"]),
                    str(target["module"]),
                    target.get("symbol") is None,
                    str(target.get("symbol") or ""),
                    int(target["line"]),
                    int(target["column"]),
                ): target
                for target in previous.get("call_targets", [])
            }
            for target in target_rows:
                key = (
                    str(target["kind"]),
                    str(target["module"]),
                    target.get("symbol") is None,
                    str(target.get("symbol") or ""),
                    int(target["line"]),
                    int(target["column"]),
                )
                joined_targets[key] = target
            self.source_value_call_observations[site_key] = {
                "slots": joined_slots,
                "call_targets": [joined_targets[key] for key in sorted(joined_targets)],
                "call_target_unknown": bool(
                    previous.get("call_target_unknown", False) or target_unknown
                ),
            }
        first_argument_knowledge = captured_arguments.get(id(node.args[0])) if node.args else None
        self._record_builtin_call_overrides(
            node,
            builtin_symbol=frame.builtin_symbol,
            first_argument_knowledge=first_argument_knowledge,
        )
        self._record_source_call_context(node, frame=frame)
        self._record_source_callback_argument(node, frame=frame)
        self._record_class_constructors(
            node.func,
            node,
            class_targets=set(frame.class_targets),
            knowledge=frame.callable_knowledge,
        )
        self._record_builtin_owner_mutation(node, frame=frame)
        self._drain_local_call_contexts()

    def visit_callable(
        self: _Collector,
        reference: tuple[str, str, int, int],
        *,
        parameter_bindings: Mapping[str, preflight._BindingKnowledge] | None = None,
    ) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        context_key = tuple(
            (name, knowledge) for name, knowledge in sorted((parameter_bindings or {}).items())
        )
        visit_key = (reference, (self._binding_state_key(), context_key))
        if visit_key in self.visited_functions:
            return
        function = self.functions.get(reference)
        if function is None:
            return
        name = reference[1]
        self.visited_functions.add(visit_key)
        saved_bindings = self._snapshot_bindings()
        saved_scope_kind = self.scope_kind
        saved_scope_prefix = self.scope_prefix
        saved_class_context = self.class_context
        local_names, global_writes, nonlocal_writes = preflight._function_scope_bindings(function)
        self.function_local_names_stack.append(local_names)
        self.global_effect_frames.append({})
        self._bind_unknown(local_names)
        self.scope_kind = "function"
        # Nested functions are indexed under their complete lexical parent. Keep
        # that parent while visiting the body so direct local calls resolve.
        self.scope_prefix = name
        enclosing_class = self._enclosing_class(name)
        self.class_context = enclosing_class
        positional = [*function.args.posonlyargs, *function.args.args]
        is_direct_class_method = bool(
            enclosing_class and name.rpartition(".")[0] == enclosing_class
        )
        if is_direct_class_method and positional:
            decorator_names, unknown_descriptor = self._method_descriptor_symbols(function)
            receiver = positional[0].arg
            self._clear_name_bindings({receiver})
            if unknown_descriptor or (
                "staticmethod" in decorator_names and "classmethod" in decorator_names
            ):
                self._write_binding_knowledge(
                    receiver,
                    preflight._BindingKnowledge(
                        possible_unknown=True,
                        source_value_origins=frozenset(
                            {
                                preflight._BindingTarget(
                                    "instance",
                                    self.module,
                                    f"{self.module}::{enclosing_class}",
                                    function.lineno,
                                    function.col_offset,
                                )
                            }
                        ),
                    ),
                )
            elif "staticmethod" not in decorator_names:
                if "classmethod" in decorator_names:
                    self.class_aliases[receiver] = {(self.module, enclosing_class)}
                else:
                    self.instance_aliases[receiver] = {(self.module, enclosing_class, -1, -1)}
        for parameter, knowledge in (parameter_bindings or {}).items():
            self._write_binding_knowledge(parameter, knowledge)
        for statement in function.body:
            self.visit(statement)
        function_bindings = self._snapshot_bindings()
        function_global_effects = dict(function_bindings[5][-1])
        self._restore_bindings(saved_bindings)
        self.function_local_names_stack.pop()
        self.owner_member_bindings = {
            owner: members.copy() for owner, members in function_bindings[3].items()
        }
        self.owner_member_wildcard_overrides = {
            owner: members.copy() for owner, members in function_bindings[4].items()
        }
        self.scope_kind = saved_scope_kind
        self.scope_prefix = saved_scope_prefix
        self.class_context = saved_class_context
        (
            function_knowledge,
            function_type_checking,
            _function_class_exports,
            _function_owner_members,
            _function_wildcard_overrides,
            _function_global_effect_frames,
        ) = function_bindings
        for global_name in global_writes:
            # An empty binding lattice is an ordinary non-source value. Flow
            # uncertainty is represented by possible_unknown in that lattice.
            function_global_effects[global_name] = (
                function_knowledge.get(global_name, preflight._BindingKnowledge()),
                function_type_checking.get(global_name),
            )
        for nonlocal_name in nonlocal_writes:
            knowledge = function_knowledge.get(
                nonlocal_name, preflight._BindingKnowledge(possible_unknown=True)
            )
            self._clear_name_bindings({nonlocal_name})
            self._write_binding_knowledge(nonlocal_name, knowledge)
            type_kind = function_type_checking.get(nonlocal_name)
            if type_kind is None:
                self.type_checking_bindings.pop(nonlocal_name, None)
            else:
                self.type_checking_bindings[nonlocal_name] = type_kind
        caller_locals = (
            self.function_local_names_stack[-1] if self.function_local_names_stack else set()
        )
        for global_name, effect in function_global_effects.items():
            self._apply_global_effect(global_name, effect, shadowed_names=caller_locals)
