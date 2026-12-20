"""Track built-in dispatch observations for runtime import analysis."""

from __future__ import annotations

import ast
import builtins
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_runtime_collector import (
        _RuntimeImportCollector as _Collector,
    )


class _RuntimeBuiltinObservationMixin:
    """Provide built-in dispatch and owner observations to the collector."""

    @staticmethod
    def _binding_knowledge_is_unbound(knowledge: preflight._BindingKnowledge) -> bool:
        """Prove a name has no binding in any channel of the joined state."""
        from tools.quality.validation import decomposition_preflight as preflight

        return knowledge == preflight._BindingKnowledge()

    @staticmethod
    def _binding_knowledge_is_exact_import(
        knowledge: preflight._BindingKnowledge,
        *,
        module: str,
        symbol: str | None,
    ) -> bool:
        """Prove every retained binding channel names exactly one import target."""
        from tools.quality.validation import decomposition_preflight as preflight

        target = preflight._BindingTarget("import", module, symbol)
        return knowledge == preflight._BindingKnowledge(known_possible_targets=frozenset({target}))

    def _known_builtin_symbol(self: _Collector, node: ast.AST) -> str | None:
        """Resolve only a wholly unbound builtin or an exact ``builtins`` import."""
        if isinstance(node, ast.Name):
            knowledge = self._binding_knowledge(node.id)
            imports = knowledge.targets_for("import")
            if imports:
                if len(imports) == 1:
                    imported = next(iter(imports))
                    if (
                        imported.module == "builtins"
                        and imported.symbol is not None
                        and self._binding_knowledge_is_exact_import(
                            knowledge,
                            module="builtins",
                            symbol=imported.symbol,
                        )
                    ):
                        return imported.symbol
                return None
            if self._binding_knowledge_is_unbound(knowledge) and hasattr(builtins, node.id):
                return node.id
            return None
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            knowledge = self._binding_knowledge(node.value.id)
            if self._binding_knowledge_is_exact_import(
                knowledge,
                module="builtins",
                symbol=None,
            ):
                return node.attr
        return None

    def _is_known_builtin_class_expression(self: _Collector, node: ast.AST) -> bool:
        """Return whether an expression resolves to a real builtin class object."""
        symbol = self._known_builtin_symbol(node)
        return symbol is not None and isinstance(getattr(builtins, symbol, None), type)

    def _effective_metaclass_knowledge(
        self: _Collector,
        class_target: tuple[str, str],
        seen: frozenset[tuple[str, str]] = frozenset(),
    ) -> preflight._BindingKnowledge:
        """Resolve a source class's inherited metaclass without using syntax presence."""
        from tools.quality.validation import decomposition_preflight as preflight

        if class_target in seen:
            return preflight._BindingKnowledge(possible_unknown=True)
        explicit = self.source_class_metaclasses.get(class_target)
        if explicit is not None:
            if class_target in self.source_class_base_unknown:
                return explicit.join(preflight._BindingKnowledge(possible_unknown=True))
            return explicit
        if class_target in self.source_class_base_unknown:
            inherited = preflight._BindingKnowledge()
            for base in sorted(self.source_class_bases.get(class_target, set())):
                inherited = inherited.join(
                    self._effective_metaclass_knowledge(base, seen | {class_target})
                )
            return inherited.join(preflight._BindingKnowledge(possible_unknown=True))
        bases = self.source_class_bases.get(class_target, set())
        if not bases:
            if class_target not in self.class_index:
                return preflight._BindingKnowledge(possible_unknown=True)
            return preflight._BindingKnowledge(builtin_value_kinds=frozenset({"type"}))

        inherited = preflight._BindingKnowledge()
        for base in sorted(bases):
            inherited = inherited.join(
                self._effective_metaclass_knowledge(base, seen | {class_target})
            )
        candidates = self._class_targets_from_knowledge(inherited)
        if not candidates:
            if (
                inherited.builtin_value_kinds == frozenset({"type"})
                and not inherited.possible_unknown
            ):
                return inherited
            return inherited.join(preflight._BindingKnowledge(possible_unknown=True))
        most_derived = {
            candidate
            for candidate in candidates
            if all(
                candidate == other or self._source_class_is_subclass(candidate, other)
                for other in candidates
            )
        }
        if len(most_derived) != 1:
            return inherited.join(preflight._BindingKnowledge(possible_unknown=True))
        selected = next(iter(most_derived))
        return preflight._BindingKnowledge(
            frozenset({preflight._BindingTarget("class", *selected)}),
            inherited.possible_unknown,
            inherited.source_value_origins,
        )

    def _indexed_source_method_targets(
        self: _Collector, class_target: tuple[str, str], member: str
    ) -> set[tuple[str, str, int, int]]:
        """Return all source definitions with this class-member identity."""
        module, class_name = class_target
        qualified_name = f"{class_name}.{member}"
        return {
            reference
            for reference in self.source_functions
            if reference[0] == module and reference[1] == qualified_name
        }

    def _source_method_targets_for_class(
        self: _Collector,
        class_target: tuple[str, str],
        member: str,
        seen: frozenset[tuple[str, str]] = frozenset(),
    ) -> tuple[set[tuple[str, str, int, int]], bool]:
        """Resolve a source method through its complete source-base lineage."""
        if class_target in seen:
            return set(), True
        module, class_name = class_target
        members = (
            self.class_member_bindings
            if module == self.module
            else self.external_class_exports.get(module, {})
        ).get(class_name, {})
        member_knowledge = members.get(member)
        if member_knowledge is not None:
            invocation = self._callable_targets_for_knowledge(member_knowledge)
            targets = {
                (target.module, target.symbol or "", target.line, target.column)
                for target in invocation.known_possible_targets
                if target.kind == "callable"
            }
            if not targets:
                targets.update(self._indexed_source_method_targets(class_target, member))
            return targets, invocation.possible_unknown or not bool(targets)

        indexed = self._indexed_source_method_targets(class_target, member)
        if indexed:
            return indexed, False
        direct = self._callable_in_module(module, f"{class_name}.{member}")
        if direct:
            return direct, False
        if class_target in self.source_class_base_unknown:
            return set(), True
        bases = self.source_class_bases.get(class_target, set())
        if not bases:
            return set(), class_target not in self.class_index

        targets: set[tuple[str, str, int, int]] = set()
        unresolved = False
        for base in sorted(bases):
            inherited, incomplete = self._source_method_targets_for_class(
                base, member, seen | {class_target}
            )
            targets.update(inherited)
            unresolved = unresolved or incomplete
        return targets, unresolved

    def _function_returns_exact_builtin_strings(
        self: _Collector, reference: tuple[str, str, int, int]
    ) -> bool:
        """Prove a hook returns only literal, exact builtin strings on all returns."""
        function = self.source_functions.get(reference)
        if function is None or function.decorator_list or not function.body:
            return False
        if not isinstance(function.body[-1], ast.Return):
            return False
        return_nodes: list[ast.Return] = []

        class _Returns(ast.NodeVisitor):
            def visit_Return(self, node: ast.Return) -> None:
                return_nodes.append(node)

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                if node is function:
                    for statement in node.body:
                        self.visit(statement)

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                if node is function:
                    for statement in node.body:
                        self.visit(statement)

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                return

        _Returns().visit(function)
        if not return_nodes:
            return False
        for return_node in return_nodes:
            value = return_node.value
            if not isinstance(value, (ast.List, ast.Tuple)):
                return False
            if any(
                not isinstance(element, ast.Constant) or type(element.value) is not str
                for element in value.elts
            ):
                return False
        return True

    def _builtin_dir_hook_summary(
        self: _Collector,
        node: ast.Call,
        *,
        receiver_knowledge: preflight._BindingKnowledge | None = None,
    ) -> tuple[
        set[tuple[str, str, int, int]],
        bool,
        set[preflight._BindingTarget],
        set[tuple[str, str]],
    ]:
        """Resolve source hooks and uncertainty behind the builtin ``dir`` call."""
        from tools.quality.validation import decomposition_preflight as preflight

        hooks: set[tuple[str, str, int, int]] = set()
        unresolved = False
        origins: set[preflight._BindingTarget] = set()
        class_targets: set[tuple[str, str]] = set()
        if not node.args:
            return hooks, unresolved, origins, class_targets

        receiver = node.args[0]
        knowledge = (
            receiver_knowledge
            if receiver_knowledge is not None
            else self._knowledge_for_expression(receiver)
        )
        origins.update(knowledge.source_value_origins)
        origins.update(self._source_origins_from_targets(knowledge.known_possible_targets))

        for target in knowledge.targets_for("import"):
            if target.symbol is not None:
                continue
            if target.module not in self.module_names:
                continue
            module_binding = (
                self._binding_knowledge("__dir__")
                if target.module == self.module
                else self.external_module_exports.get(target.module, {}).get(
                    "__dir__", preflight._BindingKnowledge()
                )
            )
            if not module_binding.known_possible_targets and not module_binding.possible_unknown:
                continue
            invocation = self._callable_targets_for_knowledge(module_binding)
            module_hooks = {
                (item.module, item.symbol or "", item.line, item.column)
                for item in invocation.known_possible_targets
                if item.kind == "callable"
            }
            hooks.update(module_hooks)
            unresolved = unresolved or invocation.possible_unknown or not bool(module_hooks)

        instance_classes = {
            class_target
            for target in knowledge.targets_for("instance")
            if (class_target := preflight._instance_class_for_target(target)) is not None
        }
        for instance_class in sorted(instance_classes):
            method_hooks, incomplete = self._source_method_targets_for_class(
                instance_class, "__dir__"
            )
            hooks.update(method_hooks)
            unresolved = unresolved or incomplete
            class_targets.add(instance_class)

        class_object_targets = self._class_targets_from_knowledge(knowledge)
        class_targets.update(class_object_targets)
        for class_target in sorted(class_object_targets):
            metaclass = self._effective_metaclass_knowledge(class_target)
            metaclass_classes = self._class_targets_from_knowledge(metaclass)
            if metaclass.possible_unknown:
                unresolved = True
            if not metaclass_classes:
                if "type" not in metaclass.builtin_value_kinds:
                    unresolved = True
                continue
            for metaclass_class in sorted(metaclass_classes):
                method_hooks, incomplete = self._source_method_targets_for_class(
                    metaclass_class, "__dir__"
                )
                hooks.update(method_hooks)
                unresolved = unresolved or incomplete

        if not class_targets and not any(
            target.kind == "import" and target.symbol is None and target.module in self.module_names
            for target in knowledge.known_possible_targets
        ):
            if knowledge.source_value_origins or self._source_origins_from_targets(
                knowledge.known_possible_targets
            ):
                unresolved = True
        origins.update(
            preflight._BindingTarget("source_call", module, symbol, line, column)
            for module, symbol, line, column in hooks
            if module in self.module_names
        )
        return hooks, unresolved, origins, class_targets

    def _builtin_dir_result_knowledge(
        self: _Collector, node: ast.Call
    ) -> preflight._BindingKnowledge | None:
        """Keep exact builtin-name results distinct from source-defined values."""
        from tools.quality.validation import decomposition_preflight as preflight

        if self._known_builtin_symbol(node.func) != "dir":
            return None
        if not node.args:
            return preflight._BindingKnowledge(builtin_value_kinds=frozenset({"sequence[str]"}))
        hooks, unresolved, origins, _class_targets = self._builtin_dir_hook_summary(node)
        if not hooks and not unresolved:
            return preflight._BindingKnowledge(builtin_value_kinds=frozenset({"sequence[str]"}))
        if (
            hooks
            and not unresolved
            and all(self._function_returns_exact_builtin_strings(reference) for reference in hooks)
        ):
            return preflight._BindingKnowledge(builtin_value_kinds=frozenset({"sequence[str]"}))
        return preflight._BindingKnowledge(
            possible_unknown=True,
            source_value_origins=frozenset(origins),
            builtin_value_kinds=frozenset({"sequence[unknown]"}),
        )

    def _builtin_call_result_kinds(self: _Collector, node: ast.Call) -> frozenset[str]:
        """Return only result kinds established by source and builtin identity."""
        result = self._builtin_dir_result_knowledge(node)
        return result.builtin_value_kinds if result is not None else frozenset()

    def _iterated_builtin_value_kinds(
        self: _Collector, knowledge: preflight._BindingKnowledge
    ) -> frozenset[str]:
        """Transfer known element kinds from builtin string sequences."""
        if (
            "sequence[str]" in knowledge.builtin_value_kinds
            or "str" in knowledge.builtin_value_kinds
        ):
            return frozenset({"str"})
        return frozenset()

    def _source_value_origins_for_expression(
        self: _Collector, node: ast.AST
    ) -> set[preflight._BindingTarget]:
        """Carry source-owned expression ancestry through every visited AST form."""
        from tools.quality.validation import decomposition_preflight as preflight

        if isinstance(node, ast.Call):
            builtin_result = self._builtin_dir_result_knowledge(node)
            if builtin_result is not None:
                return set(builtin_result.source_value_origins)
        if isinstance(node, ast.Name):
            knowledge = self._binding_knowledge(node.id)
            origins = set(knowledge.source_value_origins)
            origins.update(self._source_origins_from_targets(knowledge.known_possible_targets))
            return origins

        origins = set().union(
            *(
                self._source_value_origins_for_expression(child)
                for child in ast.iter_child_nodes(node)
            )
        )
        if isinstance(node, ast.Call):
            class_targets = self._class_targets(node.func)
            if class_targets:
                origins.update(
                    preflight._BindingTarget(
                        "instance",
                        self.module,
                        f"{module}::{class_name}",
                        node.lineno,
                        node.col_offset,
                    )
                    for module, class_name in class_targets
                )
            else:
                origins.update(
                    preflight._BindingTarget("source_call", module, symbol, line, column)
                    for module, symbol, line, column in self._callable_target(node.func)
                    if module in self.module_names
                )
        return origins

    def _source_value_for_expression(
        self: _Collector, node: ast.AST
    ) -> preflight._DynamicImportBinding:
        """Evaluate bounded string/container values; all unsupported forms refuse."""
        from tools.quality.validation import decomposition_preflight as preflight

        if isinstance(node, ast.Constant):
            return (
                preflight._dynamic_string_binding(node.value)
                if isinstance(node.value, str)
                else preflight._DYNAMIC_OTHER
            )
        if isinstance(node, ast.Name):
            knowledge = self._binding_knowledge(node.id)
            value = knowledge.source_value or preflight._DYNAMIC_UNKNOWN
            return (
                preflight._join_dynamic_bindings((value, preflight._DYNAMIC_UNKNOWN))
                if knowledge.possible_unknown
                else value
            )
        if isinstance(node, (ast.NamedExpr, ast.Starred)):
            return self._source_value_for_expression(node.value)
        if isinstance(node, ast.BinOp):
            left = self._source_value_for_expression(node.left)
            right = self._source_value_for_expression(node.right)
            return (
                preflight._source_value_add(left, right)
                if isinstance(node.op, ast.Add)
                else preflight._DYNAMIC_UNKNOWN
            )
        if isinstance(node, ast.IfExp):
            return preflight._dynamic_union_binding(
                (
                    self._source_value_for_expression(node.body),
                    self._source_value_for_expression(node.orelse),
                )
            )
        if isinstance(node, ast.BoolOp):
            return preflight._dynamic_union_binding(
                tuple(self._source_value_for_expression(value) for value in node.values)
            )
        if isinstance(node, (ast.Tuple, ast.List)):
            return preflight._dynamic_sequence_binding(
                tuple(self._source_value_for_expression(value) for value in node.elts)
            )
        if isinstance(node, ast.Set):
            return preflight._dynamic_sequence_binding(
                tuple(self._source_value_for_expression(value) for value in node.elts),
                kind="iterable",
            )
        if isinstance(node, ast.Dict):
            keys: list[preflight._DynamicImportBinding] = []
            values: list[preflight._DynamicImportBinding] = []
            for key, value in zip(node.keys, node.values, strict=True):
                if key is None:
                    return preflight._DYNAMIC_UNKNOWN
                keys.append(self._source_value_for_expression(key))
                values.append(self._source_value_for_expression(value))
            return preflight._dynamic_mapping_binding(keys, values)
        if isinstance(node, ast.Subscript):
            value = self._source_value_for_expression(node.value)
            index = node.slice.value if isinstance(node.slice, ast.Constant) else None
            if value.kind in {"sequence", "iterable"} and value.items is not None:
                if isinstance(index, int) and -len(value.items) <= index < len(value.items):
                    return value.items[index]
                return preflight._DYNAMIC_UNKNOWN
            if value.kind == "mapping" and value.items is not None and value.values is not None:
                key_value = self._source_value_for_expression(node.slice)
                matches = [
                    item
                    for key, item in zip(value.items, value.values, strict=True)
                    if preflight._dynamic_bindings_may_equal(key_value, key)
                ]
                return (
                    preflight._dynamic_union_binding(matches)
                    if matches
                    else preflight._DYNAMIC_UNKNOWN
                )
            return preflight._DYNAMIC_UNKNOWN
        if isinstance(node, ast.UnaryOp):
            return (
                preflight._DYNAMIC_OTHER
                if isinstance(node.op, ast.Not)
                else preflight._DYNAMIC_UNKNOWN
            )
        if isinstance(node, ast.Compare):
            return preflight._DYNAMIC_OTHER
        if isinstance(node, (ast.JoinedStr, ast.FormattedValue, ast.Call, ast.Attribute)):
            return preflight._DYNAMIC_UNKNOWN
        # Unknown AST expression kinds fail closed; the coverage receipt must
        # reconcile all encountered classes against this dispatcher.
        return preflight._DYNAMIC_UNKNOWN

    def _knowledge_for_expression(self: _Collector, node: ast.AST) -> preflight._BindingKnowledge:
        from tools.quality.validation import decomposition_preflight as preflight

        knowledge = self._target_knowledge_for_expression(node)
        source_value = self._source_value_for_expression(node)
        if not knowledge.known_possible_targets and preflight._source_value_is_closed_string(
            source_value
        ):
            # A closed string has a known value and cannot be a callable target.
            return replace(
                knowledge,
                possible_unknown=False,
                builtin_value_kinds=frozenset({"str"}),
                source_value=source_value,
            )
        return replace(knowledge, source_value=source_value)

    def _target_knowledge_for_expression(
        self: _Collector, node: ast.AST
    ) -> preflight._BindingKnowledge:
        from tools.quality.validation import decomposition_preflight as preflight

        if isinstance(node, ast.Name):
            return self._expand_import_bindings(self._binding_knowledge(node.id))

        origins = frozenset(self._source_value_origins_for_expression(node))
        if isinstance(node, (ast.Dict, ast.DictComp)):
            # Dictionary literals/comprehensions construct exact builtin dicts.
            # Their contents may be source-derived, but that does not make key
            # storage an unknown dispatch operation.
            return preflight._BindingKnowledge(
                source_value_origins=origins,
                builtin_value_kinds=frozenset({"dict"}),
            )
        if isinstance(node, ast.Call):
            builtin_result = self._builtin_dir_result_knowledge(node)
            if builtin_result is not None:
                return builtin_result
        if isinstance(node, ast.Attribute):
            receiver_knowledge = self._knowledge_for_expression(node.value)
            if (
                receiver_knowledge.builtin_value_kinds == frozenset({"str"})
                and not receiver_knowledge.known_possible_targets
                and not receiver_knowledge.source_value_origins
            ):
                # Exact builtin strings cannot resolve to source-defined methods.
                return preflight._BindingKnowledge(
                    builtin_value_kinds=frozenset({"builtin_member"})
                )
            receiver_classes = self._instance_class_targets(node.value)
            receiver_classes.update(self._class_targets(node.value))
            owner_targets, owner_incomplete = self._owner_targets_for_knowledge(receiver_knowledge)
            stored_member, stored_found = self._owner_member_knowledge(
                owner_targets, f"attr:{node.attr}"
            )
            if stored_found:
                if owner_incomplete:
                    stored_member = stored_member.join(
                        preflight._BindingKnowledge(possible_unknown=True)
                    )
                return stored_member.join(preflight._BindingKnowledge(source_value_origins=origins))
            if receiver_classes:
                member_knowledge = self._class_member_knowledge(receiver_classes, node.attr)
                if receiver_knowledge.possible_unknown or owner_incomplete:
                    member_knowledge = member_knowledge.join(
                        preflight._BindingKnowledge(possible_unknown=True)
                    )
                return member_knowledge.join(
                    preflight._BindingKnowledge(source_value_origins=origins)
                )
            parts = self._dotted_name(node)
            if len(parts) > 1:
                root = self._binding_knowledge(parts[0])
                suffix = parts[1:]
                resolved = preflight._BindingKnowledge()
                for imported in root.targets_for("import"):
                    if imported.symbol is not None:
                        symbol = ".".join([imported.symbol, *suffix])
                        exported = self.external_module_exports.get(imported.module, {}).get(symbol)
                        if exported is not None:
                            resolved = resolved.join(exported)
                    elif suffix:
                        candidate_module = ".".join([imported.module, *suffix[:-1]])
                        resolved_module = preflight._nearest_known_module(
                            candidate_module, self.module_names
                        )
                        if resolved_module:
                            exported = self.external_module_exports.get(resolved_module, {}).get(
                                suffix[-1]
                            )
                            if exported is not None:
                                resolved = resolved.join(exported)
                if not resolved.known_possible_targets and not resolved.possible_unknown:
                    # Preserve exact external module-member identity. This is a
                    # call-target fact only; it does not claim the external body
                    # or its returned value is modeled.
                    for imported in root.targets_for("import"):
                        if imported.module in self.module_names:
                            continue
                        symbol = ".".join(part for part in (imported.symbol, *suffix) if part)
                        if symbol:
                            resolved = resolved.join(
                                preflight._BindingKnowledge(
                                    frozenset(
                                        {
                                            preflight._BindingTarget(
                                                "import", imported.module, symbol
                                            )
                                        }
                                    )
                                )
                            )
                if resolved.known_possible_targets or resolved.possible_unknown:
                    if root.possible_unknown:
                        resolved = resolved.join(preflight._BindingKnowledge(possible_unknown=True))
                    return resolved.join(preflight._BindingKnowledge(source_value_origins=origins))
            return preflight._BindingKnowledge(possible_unknown=True, source_value_origins=origins)

        if isinstance(node, ast.Subscript):
            owner_knowledge = self._knowledge_for_expression(node.value)
            owner_targets, owner_incomplete = self._owner_targets_for_knowledge(owner_knowledge)
            member = self._storage_member_name(node)
            if member is not None:
                stored_member, stored_found = self._owner_member_knowledge(owner_targets, member)
                if stored_found:
                    if owner_incomplete:
                        stored_member = stored_member.join(
                            preflight._BindingKnowledge(possible_unknown=True)
                        )
                    return stored_member.join(
                        preflight._BindingKnowledge(source_value_origins=origins)
                    )
            return preflight._BindingKnowledge(possible_unknown=True, source_value_origins=origins)

        if isinstance(node, ast.Call):
            callee_knowledge = self._knowledge_for_expression(node.func)
            class_targets = self._class_targets(node.func)
            if class_targets:
                allocation_unknown = any(
                    self._callable_in_module(module, f"{class_name}.__new__")
                    for module, class_name in class_targets
                )
                return preflight._BindingKnowledge(
                    frozenset(
                        preflight._BindingTarget(
                            "instance",
                            self.module,
                            f"{module}::{class_name}",
                            node.lineno,
                            node.col_offset,
                        )
                        for module, class_name in class_targets
                    ),
                    callee_knowledge.possible_unknown or allocation_unknown,
                    origins,
                )
            invocation = self._callable_targets_for_knowledge(callee_knowledge)
            factories = {
                preflight._BindingTarget(
                    "source_call", target.module, target.symbol, target.line, target.column
                )
                for target in invocation.known_possible_targets
                if target.kind == "callable"
            }
            opaque_external_target = any(
                target.kind == "import"
                and not self._targets_from_import(target.module, target.symbol, ())
                for target in callee_knowledge.known_possible_targets
            )
            return preflight._BindingKnowledge(
                frozenset(factories),
                bool(factories) or invocation.possible_unknown or opaque_external_target,
                origins,
            )

        # Subscripts, containers, operators, and other unmodeled expression forms
        # remain unknown while retaining every source-owned child origin.
        return preflight._BindingKnowledge(possible_unknown=True, source_value_origins=origins)

    def _observation_knowledge(
        self: _Collector,
        base: preflight._BindingKnowledge,
        class_targets: set[tuple[str, str]],
        callable_targets: set[tuple[str, str, int, int]],
        reasons: set[str],
    ) -> preflight._BindingKnowledge:
        from tools.quality.validation import decomposition_preflight as preflight

        targets = set(base.known_possible_targets)
        targets.update(
            preflight._BindingTarget("dispatch_class", module, symbol)
            for module, symbol in class_targets
        )
        targets.update(
            preflight._BindingTarget("dispatch_callable", module, symbol, line, column)
            for module, symbol, line, column in callable_targets
        )
        return preflight._BindingKnowledge(
            frozenset(targets),
            base.possible_unknown or bool(reasons),
            base.source_value_origins,
        )

    def _record_dispatch_resolution(
        self: _Collector, node: ast.AST, *, call: ast.Call | None = None
    ) -> None:
        function_knowledge = self._knowledge_for_expression(node)
        invocation = self._callable_targets_for_knowledge(function_knowledge)
        callable_targets = {
            (target.module, target.symbol or "", target.line, target.column)
            for target in invocation.known_possible_targets
            if target.kind == "callable"
        }
        class_targets: set[tuple[str, str]] = set()
        source_derived_receiver = False
        receiver_knowledge = function_knowledge
        if isinstance(node, ast.Name):
            class_targets = self._class_targets(node)
            if class_targets:
                # Constructor dispatch has its own observation and allocation rules.
                return
            source_derived_receiver = invocation.possible_unknown and bool(
                function_knowledge.source_value_origins
            )
            instance_classes = self._instance_class_targets(node)
            has_unresolved_known_value = invocation.possible_unknown and bool(
                function_knowledge.known_possible_targets or function_knowledge.source_value_origins
            )
            if not instance_classes and not has_unresolved_known_value:
                return
            class_targets.update(instance_classes)
            receiver_form = "Name"
        elif isinstance(node, ast.Attribute):
            receiver = node.value
            receiver_knowledge = self._knowledge_for_expression(receiver)
            source_derived_receiver = receiver_knowledge.possible_unknown and bool(
                receiver_knowledge.source_value_origins
            )
            class_targets = self._instance_class_targets(receiver)
            class_targets.update(self._class_targets(receiver))
            callable_targets.update(self._class_method_targets(class_targets, node.attr))
            receiver_form = type(receiver).__name__
        elif isinstance(node, ast.Call):
            class_targets = self._instance_class_targets(node)
            source_derived_receiver = function_knowledge.possible_unknown and bool(
                function_knowledge.source_value_origins
            )
            receiver_form = "Call"
        else:
            return

        reasons: set[str] = set()
        if invocation.possible_unknown:
            if source_derived_receiver:
                reason = (
                    "source_callable_return_not_summarized"
                    if any(
                        target.kind == "source_call"
                        for target in receiver_knowledge.source_value_origins
                    )
                    else "source_derived_receiver_not_summarized"
                )
                reasons.add(reason)
            else:
                reasons.add(
                    "source_member_call_target_not_summarized"
                    if not function_knowledge.possible_unknown
                    and function_knowledge.known_possible_targets
                    else "source_possible_unknown_target"
                )
        if class_targets and not callable_targets and not invocation.possible_unknown:
            reasons.add("source_class_method_lookup_not_summarized")
        if not class_targets and not callable_targets and not source_derived_receiver:
            return
        observation_base = (
            function_knowledge.join(receiver_knowledge)
            if source_derived_receiver
            else function_knowledge
        )
        binding_knowledge = self._observation_knowledge(
            observation_base, class_targets, callable_targets, reasons
        )
        self._record_dispatch_observation(
            call or node,
            receiver_form=receiver_form,
            class_targets=class_targets,
            callable_targets=callable_targets,
            reasons=reasons,
            binding_knowledge=binding_knowledge,
            record_unresolved_value=source_derived_receiver,
        )

    def _record_dispatch_observation(
        self: _Collector,
        node: ast.AST,
        *,
        receiver_form: str,
        class_targets: set[tuple[str, str]],
        callable_targets: set[tuple[str, str, int, int]],
        reasons: set[str],
        binding_knowledge: preflight._BindingKnowledge,
        record_unresolved_value: bool = False,
    ) -> None:
        if not class_targets and not callable_targets and not record_unresolved_value:
            return
        try:
            expression = ast.unparse(node)
        except AttributeError, ValueError:
            expression = f"{type(node).__name__}@{node.lineno}:{node.col_offset}"
        source_targets = sorted(
            [f"{module}.{symbol}" for module, symbol in class_targets]
            + [
                f"{module}.{symbol}@{line}:{column}"
                for module, symbol, line, column in callable_targets
            ]
        )
        resolved = binding_knowledge.definitely_resolved and not reasons
        status = "resolved" if resolved else "not_established"
        reason = sorted(reasons)[0] if reasons else "source_target_resolved"
        row = {
            "status": status,
            "source_path": self.source_path,
            "source_module": self.module,
            "line": node.lineno,
            "column": node.col_offset,
            "expression": expression,
            "receiver_form": receiver_form,
            "reason": reason,
            "known_source_targets": source_targets,
            "source_value_origins": sorted(
                f"{target.module}.{target.symbol or ''}@{target.line}:{target.column}"
                for target in binding_knowledge.source_value_origins
                if target.module in self.module_names
            ),
        }
        key = (
            node.lineno,
            node.col_offset,
            expression,
            status,
            reason,
            tuple(source_targets),
        )
        self.dispatch_observations[key] = row

    def _builtin_owner_mutators(
        self: _Collector,
        function: ast.AST,
        *,
        function_knowledge: preflight._BindingKnowledge | None = None,
        attribute_receiver_knowledge: preflight._BindingKnowledge | None = None,
    ) -> tuple[frozenset[str], bool]:
        """Return possible builtin effects and whether that effect is guaranteed."""
        known_targets: set[preflight._BindingTarget] = set()
        possible_unknown = False
        implicit_builtin: str | None = None
        if isinstance(function, ast.Name):
            knowledge = function_knowledge or self._binding_knowledge(function.id)
            known_targets = set(knowledge.known_possible_targets)
            possible_unknown = knowledge.possible_unknown
            if function.id in {"setattr", "delattr"}:
                if not known_targets and not possible_unknown:
                    implicit_builtin = function.id
                elif possible_unknown:
                    # An unknown branch may be the unshadowed builtin name.
                    implicit_builtin = function.id
        elif isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
            if function.attr not in {"setattr", "delattr"}:
                return frozenset(), False
            module_knowledge = (
                attribute_receiver_knowledge
                if attribute_receiver_knowledge is not None
                else self._binding_knowledge(function.value.id)
            )
            known_targets = set(module_knowledge.known_possible_targets)
            possible_unknown = module_knowledge.possible_unknown
            if possible_unknown:
                implicit_builtin = function.attr

        mutators = {
            target.symbol
            for target in known_targets
            if target.kind == "import"
            and target.module == "builtins"
            and target.symbol in {"setattr", "delattr"}
        }
        if isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
            if any(
                target.kind == "import" and target.module == "builtins" and target.symbol is None
                for target in known_targets
            ):
                mutators.add(function.attr)
        if implicit_builtin is not None:
            mutators.add(implicit_builtin)
        exact_builtin = (
            len(mutators) == 1
            and not possible_unknown
            and (
                implicit_builtin == next(iter(mutators))
                or (
                    len(known_targets) == 1
                    and next(iter(known_targets)).kind == "import"
                    and next(iter(known_targets)).module == "builtins"
                    and next(iter(known_targets)).symbol == next(iter(mutators))
                )
                or (
                    isinstance(function, ast.Attribute)
                    and len(known_targets) == 1
                    and next(iter(known_targets)).kind == "import"
                    and next(iter(known_targets)).module == "builtins"
                    and next(iter(known_targets)).symbol is None
                )
            )
        )
        return frozenset(mutators), exact_builtin

    def _record_unresolved_builtin_override(
        self: _Collector,
        node: ast.Call,
        knowledge: preflight._BindingKnowledge,
        class_targets: set[tuple[str, str]],
    ) -> None:
        reason = "source_builtin_override_not_summarized"
        self._record_dispatch_observation(
            node,
            receiver_form="BuiltinOverride",
            class_targets=class_targets,
            callable_targets=set(),
            reasons={reason},
            binding_knowledge=self._observation_knowledge(
                knowledge, class_targets, set(), {reason}
            ),
            record_unresolved_value=True,
        )

    def _record_builtin_call_overrides(
        self: _Collector,
        node: ast.Call,
        *,
        builtin_symbol: str | None = None,
        first_argument_knowledge: preflight._BindingKnowledge | None = None,
    ) -> None:
        """Follow the evaluated builtin ``dir`` call through source class lineage."""
        from tools.quality.validation import decomposition_preflight as preflight

        resolved_symbol = (
            self._known_builtin_symbol(node.func) if builtin_symbol is None else builtin_symbol
        )
        if resolved_symbol != "dir" or not node.args:
            return
        hooks, unresolved, origins, class_targets = self._builtin_dir_hook_summary(
            node, receiver_knowledge=first_argument_knowledge
        )
        self._record_targets(hooks)
        if unresolved:
            self._record_unresolved_builtin_override(
                node,
                preflight._BindingKnowledge(
                    possible_unknown=True,
                    source_value_origins=frozenset(origins),
                ),
                class_targets,
            )

    def _record_builtin_owner_mutation(
        self: _Collector, node: ast.Call, *, frame: preflight._EvaluatedCallFrame
    ) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        mutators, mutator_is_guaranteed = self._builtin_owner_mutators(
            node.func,
            function_knowledge=frame.callable_knowledge,
            attribute_receiver_knowledge=frame.receiver_knowledge,
        )
        captured_arguments = dict(frame.argument_knowledge)

        def captured(value: ast.AST) -> preflight._BindingKnowledge:
            knowledge = captured_arguments.get(id(value))
            if knowledge is not None:
                return knowledge
            return self._knowledge_for_expression(value)

        if not mutators:
            return

        valid_setter = "setattr" in mutators and len(node.args) == 3
        valid_deleter = "delattr" in mutators and len(node.args) == 2
        has_valid_shape = not node.keywords and (valid_setter or valid_deleter)
        owner_knowledge = (
            captured(node.args[0])
            if node.args
            else preflight._BindingKnowledge(possible_unknown=True)
        )
        origins = set(owner_knowledge.source_value_origins)
        for argument in node.args:
            argument_value = captured(argument)
            origins.update(argument_value.source_value_origins)
            origins.update(self._source_origins_from_targets(argument_value.known_possible_targets))

        attribute = node.args[1] if len(node.args) > 1 else None
        member = (
            f"attr:{attribute.value}"
            if isinstance(attribute, ast.Constant) and isinstance(attribute.value, str)
            else None
        )
        value_knowledge = preflight._BindingKnowledge()
        if valid_setter:
            value_knowledge = captured(node.args[2])
        if "delattr" in mutators:
            value_knowledge = value_knowledge.join(
                preflight._BindingKnowledge(
                    possible_unknown=True,
                    source_value_origins=owner_knowledge.source_value_origins,
                )
            )
        if not has_valid_shape:
            value_knowledge = value_knowledge.join(
                preflight._BindingKnowledge(
                    possible_unknown=True,
                    source_value_origins=frozenset(origins),
                )
            )
            member = None
        must_apply = mutator_is_guaranteed and has_valid_shape and len(mutators) == 1
        self._apply_owner_member_effect(
            node,
            owner_knowledge,
            member,
            value_knowledge,
            must_apply=must_apply,
        )
