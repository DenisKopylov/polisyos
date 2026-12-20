"""Track source call and class targets for runtime import analysis."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_runtime_collector import (
        _RuntimeImportCollector as _Collector,
    )


class _RuntimeTargetResolutionMixin:
    """Provide source call and class target resolution to the collector."""

    def _record_candidate(self: _Collector, candidate: str) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        resolved = preflight._nearest_known_module(candidate, self.module_names)
        if not resolved:
            return
        parts = resolved.split(".")
        for index in range(2, len(parts) + 1):
            parent = ".".join(parts[:index])
            if parent in self.module_names and parent != self.module:
                self.edges.add(parent)

    def _dotted_name(self: _Collector, node: ast.AST) -> list[str]:
        if isinstance(node, ast.Name):
            return [node.id]
        if isinstance(node, ast.Attribute):
            return [*self._dotted_name(node.value), node.attr]
        return []

    def _local_callable_targets(self: _Collector, name: str) -> set[tuple[str, str, int, int]]:
        prefixes = self.scope_prefix.split(".") if self.scope_prefix else []
        while True:
            symbol = ".".join([*prefixes, name]) if prefixes else name
            targets = self._callable_in_module(self.module, symbol)
            if targets:
                return targets
            if not prefixes:
                return set()
            prefixes.pop()

    def _local_class_symbols(self: _Collector, name: str) -> set[str]:
        knowledge = self._binding_knowledge(name)
        if knowledge.targets_for("import") or knowledge.possible_unknown:
            return set()
        prefixes = self.scope_prefix.split(".") if self.scope_prefix else []
        while True:
            symbol = ".".join([*prefixes, name]) if prefixes else name
            if symbol in self.classes:
                return {symbol}
            if not prefixes:
                return set()
            prefixes.pop()

    def _expand_import_bindings(
        self: _Collector,
        knowledge: preflight._BindingKnowledge,
        seen: frozenset[tuple[str, str]] = frozenset(),
    ) -> preflight._BindingKnowledge:
        """Preserve imported bindings while joining their complete source export."""
        expanded = knowledge
        for target in knowledge.targets_for("import"):
            if target.symbol is None:
                continue
            key = (target.module, target.symbol)
            if key in seen:
                continue
            exported = self.external_module_exports.get(target.module, {}).get(target.symbol)
            if exported is not None:
                expanded = expanded.join(self._expand_import_bindings(exported, seen | {key}))
        return expanded

    def _class_targets_from_knowledge(
        self: _Collector,
        knowledge: preflight._BindingKnowledge,
        seen: frozenset[tuple[str, str]] = frozenset(),
    ) -> set[tuple[str, str]]:
        """Resolve source class values through complete module export bindings."""
        targets: set[tuple[str, str]] = set()
        for target in knowledge.known_possible_targets:
            if target.kind == "class" and target.symbol is not None:
                targets.add((target.module, target.symbol))
            elif target.kind == "import" and target.symbol is not None:
                key = (target.module, target.symbol)
                if key in self.class_index:
                    targets.add(key)
                    continue
                if key in seen:
                    continue
                exported = self.external_module_exports.get(target.module, {}).get(target.symbol)
                if exported is not None:
                    targets.update(self._class_targets_from_knowledge(exported, seen | {key}))
        return targets

    def _class_targets(self: _Collector, node: ast.AST) -> set[tuple[str, str]]:
        """Resolve source-known class values through joined binding knowledge."""
        from tools.quality.validation import decomposition_preflight as preflight

        if isinstance(node, ast.Name):
            knowledge = self._binding_knowledge(node.id)
            targets = self._class_targets_from_knowledge(knowledge)
            if (
                not targets
                and not knowledge.known_possible_targets
                and not knowledge.possible_unknown
            ):
                targets.update(
                    (self.module, symbol) for symbol in self._local_class_symbols(node.id)
                )
            return targets

        if not isinstance(node, ast.Attribute):
            return set()
        parts = self._dotted_name(node)
        if len(parts) < 2:
            return set()
        first, suffix = parts[0], parts[1:]
        knowledge = self._binding_knowledge(first)
        targets: set[tuple[str, str]] = set()
        for module, class_name in self._class_targets_from_knowledge(knowledge):
            symbol = ".".join([class_name, *suffix])
            if (module, symbol) in self.class_index:
                targets.add((module, symbol))

        for imported in knowledge.targets_for("import"):
            if imported.symbol is not None:
                symbol = ".".join([imported.symbol, *suffix])
                if (imported.module, symbol) in self.class_index:
                    targets.add((imported.module, symbol))
                exported = self.external_module_exports.get(imported.module, {}).get(symbol)
                if exported is not None:
                    targets.update(self._class_targets_from_knowledge(exported))
                if suffix:
                    candidate_module = ".".join([imported.module, imported.symbol, *suffix[:-1]])
                    resolved_module = preflight._nearest_known_module(
                        candidate_module, self.module_names
                    )
                    if resolved_module:
                        candidate_symbol = suffix[-1]
                        if (resolved_module, candidate_symbol) in self.class_index:
                            targets.add((resolved_module, candidate_symbol))
                        exported = self.external_module_exports.get(resolved_module, {}).get(
                            candidate_symbol
                        )
                        if exported is not None:
                            targets.update(self._class_targets_from_knowledge(exported))
            elif suffix:
                candidate_module = ".".join([imported.module, *suffix[:-1]])
                resolved_module = preflight._nearest_known_module(
                    candidate_module, self.module_names
                )
                if resolved_module:
                    candidate_symbol = suffix[-1]
                    if (resolved_module, candidate_symbol) in self.class_index:
                        targets.add((resolved_module, candidate_symbol))
                    exported = self.external_module_exports.get(resolved_module, {}).get(
                        candidate_symbol
                    )
                    if exported is not None:
                        targets.update(self._class_targets_from_knowledge(exported))

        if not targets and not knowledge.known_possible_targets and not knowledge.possible_unknown:
            for class_symbol in self._local_class_symbols(first):
                symbol = ".".join([class_symbol, *suffix])
                if (self.module, symbol) in self.class_index:
                    targets.add((self.module, symbol))
            candidate_module = ".".join(parts[:-1])
            resolved_module = preflight._nearest_known_module(candidate_module, self.module_names)
            if resolved_module:
                candidate_symbol = parts[-1]
                if (resolved_module, candidate_symbol) in self.class_index:
                    targets.add((resolved_module, candidate_symbol))
                exported = self.external_module_exports.get(resolved_module, {}).get(
                    candidate_symbol
                )
                if exported is not None:
                    targets.update(self._class_targets_from_knowledge(exported))
        return targets

    def _instance_class_targets(self: _Collector, node: ast.AST) -> set[tuple[str, str]]:
        """Resolve instances produced by source class calls or joined aliases."""
        if isinstance(node, ast.Name):
            targets = self._binding_knowledge(node.id).targets_for("instance")
        elif isinstance(node, ast.Call):
            return self._class_targets(node.func)
        else:
            targets = self._knowledge_for_expression(node).targets_for("instance")
        return {
            class_target
            for target in targets
            if (class_target := self._instance_class_target(target)) is not None
        }

    def _class_member_knowledge(
        self: _Collector,
        class_targets: set[tuple[str, str]],
        member: str,
        seen: frozenset[tuple[str, str, str]] = frozenset(),
    ) -> preflight._BindingKnowledge:
        """Join complete member bindings, including source base-class members."""
        from tools.quality.validation import decomposition_preflight as preflight

        knowledge = preflight._BindingKnowledge()
        found = False
        for module, class_name in class_targets:
            key = (module, class_name, member)
            if key in seen:
                knowledge = knowledge.join(preflight._BindingKnowledge(possible_unknown=True))
                continue
            members = (
                self.class_member_bindings
                if module == self.module
                else self.external_class_exports.get(module, {})
            ).get(class_name, {})
            member_knowledge = members.get(member)
            if member_knowledge is not None:
                invocation = self._callable_targets_for_knowledge(member_knowledge)
                if not invocation.known_possible_targets:
                    direct_methods = self._indexed_source_method_targets(
                        (module, class_name), member
                    )
                    if direct_methods:
                        member_knowledge = member_knowledge.join(
                            preflight._BindingKnowledge(
                                frozenset(
                                    preflight._BindingTarget("callable", *reference)
                                    for reference in direct_methods
                                )
                            )
                        )
                knowledge = knowledge.join(member_knowledge)
                found = True
                continue
            direct_methods = self._indexed_source_method_targets((module, class_name), member)
            if direct_methods:
                knowledge = knowledge.join(
                    preflight._BindingKnowledge(
                        frozenset(
                            preflight._BindingTarget("callable", *reference)
                            for reference in direct_methods
                        )
                    )
                )
                found = True
                continue
            bases = self.source_class_bases.get((module, class_name), set())
            if bases:
                inherited = self._class_member_knowledge(bases, member, seen | {key})
                knowledge = knowledge.join(inherited)
                found = found or bool(inherited.known_possible_targets)
                continue
            if module in self.module_names:
                knowledge = knowledge.join(preflight._BindingKnowledge(possible_unknown=True))
        if class_targets and not found and not knowledge.possible_unknown:
            return preflight._BindingKnowledge(possible_unknown=True)
        return knowledge

    def _callable_targets_for_knowledge(
        self: _Collector,
        knowledge: preflight._BindingKnowledge,
        seen: frozenset[tuple[str, str, str]] = frozenset(),
    ) -> preflight._BindingKnowledge:
        """Derive callable source targets without dropping any possible value."""
        from tools.quality.validation import decomposition_preflight as preflight

        callable_targets: set[preflight._BindingTarget] = set()
        possible_unknown = knowledge.possible_unknown
        for target in knowledge.known_possible_targets:
            if target.kind == "callable":
                callable_targets.add(target)
                continue
            if target.kind == "source_call":
                callable_targets.add(
                    preflight._BindingTarget(
                        "callable", target.module, target.symbol, target.line, target.column
                    )
                )
                possible_unknown = True
                continue
            if target.kind == "import":
                imported_classes = self._class_targets_from_knowledge(
                    preflight._BindingKnowledge(frozenset({target}))
                )
                if imported_classes:
                    invocation = self._callable_targets_for_knowledge(
                        preflight._BindingKnowledge(
                            frozenset(
                                preflight._BindingTarget("class", module, class_name)
                                for module, class_name in imported_classes
                            )
                        ),
                        seen,
                    )
                    callable_targets.update(invocation.known_possible_targets)
                    possible_unknown = possible_unknown or invocation.possible_unknown
                    continue
                resolved = self._targets_from_import(target.module, target.symbol, ())
                callable_targets.update(
                    preflight._BindingTarget("callable", module, symbol, line, column)
                    for module, symbol, line, column in resolved
                )
                if not resolved and target.module in self.module_names:
                    possible_unknown = True
                continue
            if target.kind == "class" and target.symbol is not None:
                class_key = (target.module, target.symbol, "<call>")
                if class_key in seen:
                    possible_unknown = True
                    continue
                class_targets = {(target.module, target.symbol)}
                constructors = self._class_member_knowledge(
                    class_targets, "__new__", seen | {class_key}
                ).join(self._class_member_knowledge(class_targets, "__init__", seen | {class_key}))
                invocation = self._callable_targets_for_knowledge(constructors, seen | {class_key})
                callable_targets.update(invocation.known_possible_targets)
                possible_unknown = possible_unknown or invocation.possible_unknown
                if not constructors.known_possible_targets and not constructors.possible_unknown:
                    callable_targets.add(
                        preflight._BindingTarget("class_call", target.module, target.symbol)
                    )
                continue
            if target.kind == "instance" and target.symbol is not None:
                instance_class = self._instance_class_target(target)
                if instance_class is None:
                    possible_unknown = True
                    continue
                class_key = (*instance_class, "__call__")
                if class_key in seen:
                    possible_unknown = True
                    continue
                method_targets, method_incomplete = self._source_method_targets_for_class(
                    instance_class, "__call__"
                )
                callable_targets.update(
                    preflight._BindingTarget("callable", *reference) for reference in method_targets
                )
                possible_unknown = possible_unknown or method_incomplete
                if not method_targets:
                    # A source class with no resolved __call__ can still be an
                    # unsupported callable through an unmodeled base/runtime hook.
                    possible_unknown = True
                continue
            possible_unknown = True
        return preflight._BindingKnowledge(
            frozenset(callable_targets),
            possible_unknown,
            knowledge.source_value_origins,
        )

    def _class_method_targets(
        self: _Collector,
        class_targets: set[tuple[str, str]],
        member: str,
    ) -> set[tuple[str, str, int, int]]:
        knowledge = self._class_member_knowledge(class_targets, member)
        invocation = self._callable_targets_for_knowledge(knowledge)
        targets = {
            (target.module, target.symbol or "", target.line, target.column)
            for target in invocation.known_possible_targets
            if target.kind == "callable"
        }
        for class_target in class_targets:
            source_targets, _unresolved = self._source_method_targets_for_class(
                class_target, member
            )
            targets.update(source_targets)
        return targets

    def _enclosing_class(self: _Collector, callable_name: str) -> str | None:
        parts = callable_name.split(".")
        for length in range(len(parts) - 1, 0, -1):
            candidate = ".".join(parts[:length])
            if candidate in self.classes:
                return candidate
        return None

    def _targets_from_import(
        self: _Collector,
        imported_module: str,
        imported_symbol: str | None,
        suffix: Sequence[str],
    ) -> set[tuple[str, str, int, int]]:
        from tools.quality.validation import decomposition_preflight as preflight

        if imported_symbol is not None:
            symbol = ".".join([imported_symbol, *suffix]) if suffix else imported_symbol
            if not suffix:
                exported = self.external_module_exports.get(imported_module, {}).get(symbol)
                if exported is not None:
                    invocation = self._callable_targets_for_knowledge(exported)
                    return {
                        (target.module, target.symbol or "", target.line, target.column)
                        for target in invocation.known_possible_targets
                        if target.kind == "callable"
                    }
            return self._callable_in_module(imported_module, symbol)
        if not suffix:
            return set()
        module_candidate = ".".join([imported_module, *suffix[:-1]])
        resolved_module = preflight._nearest_known_module(module_candidate, self.module_names)
        if resolved_module is None:
            return set()
        exported = self.external_module_exports.get(resolved_module, {}).get(suffix[-1])
        if exported is not None:
            invocation = self._callable_targets_for_knowledge(exported)
            return {
                (target.module, target.symbol or "", target.line, target.column)
                for target in invocation.known_possible_targets
                if target.kind == "callable"
            }
        return self._callable_in_module(resolved_module, suffix[-1])

    def _callable_target(self: _Collector, node: ast.AST) -> set[tuple[str, str, int, int]]:
        from tools.quality.validation import decomposition_preflight as preflight

        targets: set[tuple[str, str, int, int]] = set()
        if isinstance(node, ast.Call):
            invocation = self._callable_targets_for_knowledge(self._knowledge_for_expression(node))
            return {
                (target.module, target.symbol or "", target.line, target.column)
                for target in invocation.known_possible_targets
                if target.kind == "callable"
            }
        if isinstance(node, ast.Attribute):
            receiver_classes = self._instance_class_targets(node.value)
            receiver_classes.update(self._class_targets(node.value))
            targets.update(self._class_method_targets(receiver_classes, node.attr))
        parts = self._dotted_name(node)
        if not parts:
            return targets
        if len(parts) == 1:
            name = parts[0]
            knowledge = self._binding_knowledge(name)
            invocation = self._callable_targets_for_knowledge(knowledge)
            targets.update(
                (target.module, target.symbol or "", target.line, target.column)
                for target in invocation.known_possible_targets
                if target.kind == "callable"
            )
            for imported in knowledge.targets_for("import"):
                targets.update(self._targets_from_import(imported.module, imported.symbol, ()))
            if (
                not targets
                and not knowledge.targets_for("import")
                and not knowledge.possible_unknown
            ):
                targets.update(self._local_callable_targets(name))
            return targets

        first = parts[0]
        suffix = parts[1:]
        knowledge = self._binding_knowledge(first)
        for target in knowledge.targets_for("callable"):
            if len(suffix) == 1:
                targets.update(
                    self._callable_in_module(target.module, f"{target.symbol}.{suffix[0]}")
                )
        for imported in knowledge.targets_for("import"):
            targets.update(self._targets_from_import(imported.module, imported.symbol, suffix))
        if not targets and not knowledge.targets_for("import") and not knowledge.possible_unknown:
            for class_symbol in self._local_class_symbols(first):
                targets.update(
                    self._callable_in_module(
                        self.module,
                        f"{class_symbol}.{'.'.join(suffix)}",
                    )
                )
            module_candidate = ".".join(parts[:-1])
            resolved_module = preflight._nearest_known_module(module_candidate, self.module_names)
            if resolved_module is not None:
                targets.update(self._callable_in_module(resolved_module, parts[-1]))
        return targets

    def _callable_in_module(
        self: _Collector, module: str, symbol: str
    ) -> set[tuple[str, str, int, int]]:
        if module == self.module:
            if "." in symbol:
                class_name, _, member = symbol.rpartition(".")
                knowledge = self.class_member_bindings.get(class_name, {}).get(member)
                if knowledge is not None:
                    invocation = self._callable_targets_for_knowledge(knowledge)
                    return {
                        (target.module, target.symbol or "", target.line, target.column)
                        for target in invocation.known_possible_targets
                        if target.kind == "callable"
                    }
            else:
                targets = self.callable_aliases.get(symbol)
                if targets:
                    return set(targets)
            direct = {reference for reference in self.functions if reference[1] == symbol}
            if direct:
                return direct
            constructor = f"{symbol}.__init__"
            return {reference for reference in self.functions if reference[1] == constructor}
        if "." in symbol:
            class_name, _, member = symbol.rpartition(".")
            knowledge = self.external_class_exports.get(module, {}).get(class_name, {}).get(member)
            if knowledge is not None:
                invocation = self._callable_targets_for_knowledge(knowledge)
                return {
                    (target.module, target.symbol or "", target.line, target.column)
                    for target in invocation.known_possible_targets
                    if target.kind == "callable"
                }
        if (module, symbol) in self.callable_index:
            return {(module, symbol, -1, -1)}
        constructor = f"{symbol}.__init__"
        if (module, constructor) in self.callable_index:
            return {(module, constructor, -1, -1)}
        return set()

    def _record_targets(self: _Collector, targets: set[tuple[str, str, int, int]]) -> None:
        for target in sorted(targets):
            if target[0] == self.module and target[2] >= 0:
                self.visit_callable(target)
            else:
                self.called.add(target)

    def _record_callable(self: _Collector, node: ast.AST) -> None:
        self._record_targets(self._callable_target(node))

    def _record_class_constructors(
        self: _Collector,
        node: ast.AST,
        call: ast.Call,
        *,
        class_targets: set[tuple[str, str]] | None = None,
        knowledge: preflight._BindingKnowledge | None = None,
    ) -> None:
        class_targets = self._class_targets(node) if class_targets is None else class_targets
        knowledge = self._knowledge_for_expression(node) if knowledge is None else knowledge
        if class_targets:
            if knowledge.possible_unknown:
                constructor_targets = set().union(
                    *(
                        self._class_method_targets({(module, class_name)}, method)
                        for module, class_name in class_targets
                        for method in ("__new__", "__init__")
                    )
                )
                self._record_dispatch_observation(
                    call,
                    receiver_form="Call",
                    class_targets=class_targets,
                    callable_targets=constructor_targets,
                    reasons={"source_possible_unknown_target"},
                    binding_knowledge=self._observation_knowledge(
                        knowledge,
                        class_targets,
                        constructor_targets,
                        {"source_possible_unknown_target"},
                    ),
                )
            self.pending_class_constructor_calls.append((call, class_targets))
        for module, class_name in sorted(class_targets):
            for method in ("__new__", "__init__"):
                self._record_targets(self._class_method_targets({(module, class_name)}, method))

    def _inherited_source_method_targets(
        self: _Collector,
        class_target: tuple[str, str],
        method: str,
        seen: set[tuple[str, str]] | None = None,
    ) -> set[tuple[str, str, int, int]]:
        seen = set() if seen is None else seen
        if class_target in seen:
            return set()
        seen.add(class_target)
        targets: set[tuple[str, str, int, int]] = set()
        for base in sorted(self.source_class_bases.get(class_target, set())):
            direct = self._callable_in_module(base[0], f"{base[1]}.{method}")
            if direct:
                targets.update(direct)
            else:
                targets.update(self._inherited_source_method_targets(base, method, seen))
        return targets

    def resolve_pending_class_constructor_calls(self: _Collector) -> bool:
        from tools.quality.validation import decomposition_preflight as preflight

        pending = self.pending_class_constructor_calls
        self.pending_class_constructor_calls = []
        for call, class_targets in pending:
            inherited_targets: set[tuple[str, str, int, int]] = set()
            for target in class_targets:
                for method in ("__new__", "__init__"):
                    if self._callable_in_module(target[0], f"{target[1]}.{method}"):
                        continue
                    inherited_targets.update(self._inherited_source_method_targets(target, method))
            if not inherited_targets:
                continue
            for target in sorted(inherited_targets):
                self._record_targets({target})
            self._record_dispatch_observation(
                call,
                receiver_form="Call",
                class_targets=class_targets,
                callable_targets=inherited_targets,
                reasons={"source_class_base_constructor_lookup_not_summarized"},
                binding_knowledge=self._observation_knowledge(
                    preflight._BindingKnowledge(),
                    class_targets,
                    inherited_targets,
                    {"source_class_base_constructor_lookup_not_summarized"},
                ),
            )
        return bool(pending)
