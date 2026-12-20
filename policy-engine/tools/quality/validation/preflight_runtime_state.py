"""Track scope and binding state for runtime import analysis."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_runtime_collector import (
        _RuntimeImportCollector as _Collector,
    )


class _RuntimeBindingStateMixin:
    """Provide scope and binding state operations to the collector."""

    def set_future_annotations(self: _Collector, tree: ast.Module) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        self.future_annotations = preflight._future_annotations_enabled(tree)

    def _clear_type_bindings(self: _Collector, names: set[str]) -> None:
        for name in names:
            self.type_checking_bindings.pop(name, None)

    def _clear_name_bindings(self: _Collector, names: set[str]) -> None:
        for name in names:
            self.import_bindings.pop(name, None)
            self.callable_aliases.pop(name, None)
            self.class_aliases.pop(name, None)
            self.instance_aliases.pop(name, None)
            self.type_checking_bindings.pop(name, None)
            self.unknown_bindings.discard(name)
            self.source_call_result_bindings.pop(name, None)
            self.source_value_bindings.pop(name, None)
            self.source_value_origin_bindings.pop(name, None)
            self.builtin_value_kind_bindings.pop(name, None)

    def _binding_knowledge(self: _Collector, name: str) -> preflight._BindingKnowledge:
        from tools.quality.validation import decomposition_preflight as preflight

        targets = {
            *(
                preflight._BindingTarget("import", module, symbol)
                for module, symbol in self.import_bindings.get(name, set())
            ),
            *(
                preflight._BindingTarget("callable", module, symbol, line, column)
                for module, symbol, line, column in self.callable_aliases.get(name, set())
            ),
            *(
                preflight._BindingTarget("source_call", module, symbol, line, column)
                for module, symbol, line, column in self.source_call_result_bindings.get(
                    name, set()
                )
            ),
            *(
                preflight._BindingTarget("class", module, symbol)
                for module, symbol in self.class_aliases.get(name, set())
            ),
            *(
                preflight._BindingTarget("instance", module, symbol, line, column)
                for module, symbol, line, column in self.instance_aliases.get(name, set())
            ),
        }
        origins = set(self.source_value_origin_bindings.get(name, set()))
        origins.update(self._source_origins_from_targets(targets))
        return preflight._BindingKnowledge(
            frozenset(targets),
            name in self.unknown_bindings,
            frozenset(origins),
            frozenset(self.builtin_value_kind_bindings.get(name, set())),
            self.source_value_bindings.get(
                name, preflight._DYNAMIC_UNKNOWN if name in self.unknown_bindings else None
            ),
        )

    def _source_origins_from_targets(
        self: _Collector,
        targets: Sequence[preflight._BindingTarget]
        | set[preflight._BindingTarget]
        | frozenset[preflight._BindingTarget],
    ) -> set[preflight._BindingTarget]:
        """Keep repository-owned values as provenance when later expressions transform them."""
        source_kinds = {"import", "callable", "source_call", "class", "instance"}
        return {
            target
            for target in targets
            if target.kind in source_kinds and target.module in self.module_names
        }

    def _instance_class_target(
        self: _Collector, target: preflight._BindingTarget
    ) -> tuple[str, str] | None:
        """Decode the class carried by an allocation-site instance identity."""
        from tools.quality.validation import decomposition_preflight as preflight

        return preflight._instance_class_for_target(target)

    def _owner_targets_for_knowledge(
        self: _Collector, knowledge: preflight._BindingKnowledge
    ) -> tuple[set[preflight._BindingTarget], bool]:
        """Return stable object owners and whether the owner set is incomplete."""
        from tools.quality.validation import decomposition_preflight as preflight

        expanded = self._expand_import_bindings(knowledge)
        owners = {
            target
            for target in expanded.known_possible_targets
            if target.kind == "class"
            or (target.kind == "instance" and target.line >= 0 and target.column >= 0)
        }
        owners.update(
            preflight._BindingTarget("class", module, symbol)
            for module, symbol in self._class_targets_from_knowledge(expanded)
        )
        owners.update(
            preflight._BindingTarget("module", target.module, None)
            for target in expanded.targets_for("import")
            if target.symbol is None and target.module in self.module_names
        )
        unsupported_targets = any(
            target.kind == "source_call" or (target.kind == "instance" and target not in owners)
            for target in expanded.known_possible_targets
        )
        incomplete = expanded.possible_unknown or unsupported_targets
        if expanded.source_value_origins and not owners:
            incomplete = True
        return owners, incomplete

    def _owner_member_knowledge(
        self: _Collector,
        owners: set[preflight._BindingTarget],
        member: str,
    ) -> tuple[preflight._BindingKnowledge, bool]:
        """Read exact and wildcard effects without collapsing owner identities."""
        from tools.quality.validation import decomposition_preflight as preflight

        result = preflight._BindingKnowledge()
        found = False
        for owner in sorted(owners, key=lambda target: target.sort_key()):
            local_members = self.owner_member_bindings.get(owner, {})
            local_exact = local_members.get(member)
            local_wildcard = local_members.get("*")
            if local_exact is not None:
                result = result.join(local_exact)
                found = True
            if (
                local_wildcard is not None
                and member not in self.owner_member_wildcard_overrides.get(owner, set())
            ):
                result = result.join(local_wildcard)
                found = True

            external_knowledge = preflight._BindingKnowledge()
            external_exact_found = False
            external_exports = self.external_owner_member_exports.get(owner, {})
            for source_module, exported_members in external_exports.items():
                if source_module == self.module:
                    continue
                exported_exact = exported_members.get(member)
                exported_wildcard = exported_members.get("*")
                if exported_exact is not None:
                    external_knowledge = external_knowledge.join(exported_exact)
                    external_exact_found = True
                if exported_wildcard is not None:
                    external_knowledge = external_knowledge.join(exported_wildcard)
                    found = True
            if (
                external_exact_found
                or external_knowledge.known_possible_targets
                or external_knowledge.possible_unknown
            ):
                result = result.join(external_knowledge).join(
                    preflight._BindingKnowledge(possible_unknown=True)
                )
                found = True

            # A possible write to an unknown member does not prove that it
            # replaced an exact class-suite member. Preserve both alternatives.
            if local_exact is None and not external_exact_found:
                class_target: tuple[str, str] | None = None
                if owner.kind == "class" and owner.symbol is not None:
                    class_target = (owner.module, owner.symbol)
                elif owner.kind == "instance":
                    class_target = self._instance_class_target(owner)
                if class_target is not None and member.startswith("attr:"):
                    fallback = self._class_member_knowledge(
                        {class_target}, member.removeprefix("attr:")
                    )
                    if fallback.known_possible_targets or fallback.possible_unknown:
                        result = result.join(fallback)
                        found = True
        return result, found

    def _binding_knowledge_snapshot(self: _Collector) -> dict[str, preflight._BindingKnowledge]:
        names = (
            set(self.import_bindings)
            | set(self.callable_aliases)
            | set(self.source_call_result_bindings)
            | set(self.source_value_bindings)
            | set(self.source_value_origin_bindings)
            | set(self.builtin_value_kind_bindings)
            | set(self.class_aliases)
            | set(self.instance_aliases)
            | self.unknown_bindings
        )
        return {name: self._binding_knowledge(name) for name in names}

    def _write_binding_knowledge(
        self: _Collector, name: str, knowledge: preflight._BindingKnowledge
    ) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        self.import_bindings.pop(name, None)
        self.callable_aliases.pop(name, None)
        self.unknown_bindings.discard(name)
        self.source_call_result_bindings.pop(name, None)
        self.class_aliases.pop(name, None)
        self.instance_aliases.pop(name, None)
        self.source_value_bindings.pop(name, None)
        self.source_value_origin_bindings.pop(name, None)
        self.builtin_value_kind_bindings.pop(name, None)
        for target in knowledge.known_possible_targets:
            if target.kind == "import":
                self.import_bindings.setdefault(name, set()).add((target.module, target.symbol))
            elif target.kind == "callable":
                self.callable_aliases.setdefault(name, set()).add(
                    (target.module, target.symbol or "", target.line, target.column)
                )
            elif target.kind == "source_call":
                self.source_call_result_bindings.setdefault(name, set()).add(
                    (target.module, target.symbol or "", target.line, target.column)
                )
            elif target.kind == "class":
                self.class_aliases.setdefault(name, set()).add((target.module, target.symbol or ""))
            elif target.kind == "instance":
                self.instance_aliases.setdefault(name, set()).add(
                    (target.module, target.symbol or "", target.line, target.column)
                )
        if knowledge.possible_unknown:
            self.unknown_bindings.add(name)
        if knowledge.source_value is not None:
            value = knowledge.source_value
            if knowledge.possible_unknown:
                value = preflight._join_dynamic_bindings((value, preflight._DYNAMIC_UNKNOWN))
            self.source_value_bindings[name] = value
        elif knowledge.possible_unknown:
            self.source_value_bindings[name] = preflight._DYNAMIC_UNKNOWN
        if knowledge.source_value_origins:
            self.source_value_origin_bindings[name] = set(knowledge.source_value_origins)
        if knowledge.builtin_value_kinds:
            self.builtin_value_kind_bindings[name] = set(knowledge.builtin_value_kinds)

    def _install_binding_knowledge(
        self: _Collector, bindings: Mapping[str, preflight._BindingKnowledge]
    ) -> None:
        self.import_bindings = {}
        self.callable_aliases = {}
        self.unknown_bindings = set()
        self.source_call_result_bindings = {}
        self.source_value_bindings = {}
        self.source_value_origin_bindings = {}
        self.builtin_value_kind_bindings = {}
        self.class_aliases = {}
        self.instance_aliases = {}
        for name, knowledge in bindings.items():
            self._write_binding_knowledge(name, knowledge)

    def _snapshot_bindings(self: _Collector) -> tuple[Any, ...]:
        return (
            self._binding_knowledge_snapshot(),
            self.type_checking_bindings.copy(),
            {
                class_name: members.copy()
                for class_name, members in self.class_member_bindings.items()
            },
            {owner: members.copy() for owner, members in self.owner_member_bindings.items()},
            {
                owner: members.copy()
                for owner, members in self.owner_member_wildcard_overrides.items()
            },
            tuple(dict(frame) for frame in self.global_effect_frames),
        )

    def _restore_bindings(self: _Collector, state: tuple[Any, ...]) -> None:
        bindings, type_checking, classes, owners, wildcard_overrides, global_effects = state
        self._install_binding_knowledge(bindings)
        self.type_checking_bindings = type_checking.copy()
        self.class_member_bindings = {
            class_name: members.copy() for class_name, members in classes.items()
        }
        self.owner_member_bindings = {owner: members.copy() for owner, members in owners.items()}
        self.owner_member_wildcard_overrides = {
            owner: members.copy() for owner, members in wildcard_overrides.items()
        }
        self.global_effect_frames = [dict(frame) for frame in global_effects]

    def _merge_binding_states(self: _Collector, states: Sequence[tuple[Any, ...]]) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        if not states:
            return
        bindings: dict[str, preflight._BindingKnowledge] = {}
        class_members: dict[str, dict[str, preflight._BindingKnowledge]] = {}
        owner_members: dict[preflight._BindingTarget, dict[str, preflight._BindingKnowledge]] = {}
        binding_names = set().union(*(set(state[0]) for state in states))
        for name in binding_names:
            for state in states:
                knowledge = state[0].get(name)
                if knowledge is None:
                    knowledge = preflight._BindingKnowledge(possible_unknown=True)
                bindings[name] = bindings.get(name, preflight._BindingKnowledge()).join(knowledge)

        class_names = set().union(*(set(state[2]) for state in states))
        for class_name in class_names:
            member_names = set().union(*(set(state[2].get(class_name, {})) for state in states))
            for member in member_names:
                for state in states:
                    knowledge = state[2].get(class_name, {}).get(member)
                    if knowledge is None:
                        knowledge = preflight._BindingKnowledge(possible_unknown=True)
                    member_map = class_members.setdefault(class_name, {})
                    member_map[member] = member_map.get(member, preflight._BindingKnowledge()).join(
                        knowledge
                    )
        owner_ids = set().union(*(set(state[3]) for state in states))
        for owner in owner_ids:
            member_names = set().union(*(set(state[3].get(owner, {})) for state in states))
            for member in member_names:
                for state in states:
                    knowledge = state[3].get(owner, {}).get(member)
                    if knowledge is None:
                        # A no-write branch can still expose a class-suite value
                        # or a wildcard effect. Resolve that state before using
                        # the unknown sentinel for a genuinely absent member.
                        self._restore_bindings(state)
                        knowledge, found = self._owner_member_knowledge({owner}, member)
                        if not found:
                            knowledge = preflight._BindingKnowledge(possible_unknown=True)
                    member_map = owner_members.setdefault(owner, {})
                    member_map[member] = member_map.get(member, preflight._BindingKnowledge()).join(
                        knowledge
                    )
        override_owners = set().union(*(set(state[4]) for state in states))
        wildcard_overrides: dict[preflight._BindingTarget, set[str]] = {}
        for owner in override_owners:
            common_members = set(states[0][4].get(owner, set()))
            for state in states[1:]:
                common_members.intersection_update(state[4].get(owner, set()))
            if common_members:
                wildcard_overrides[owner] = common_members
        self._install_binding_knowledge(bindings)
        self.class_member_bindings = class_members
        self.owner_member_bindings = owner_members
        self.owner_member_wildcard_overrides = wildcard_overrides
        common = dict(states[0][1])
        for state in states[1:]:
            common = {name: kind for name, kind in common.items() if state[1].get(name) == kind}
        self.type_checking_bindings = common

        frame_count = max((len(state[5]) for state in states), default=0)
        merged_frames: list[dict[str, preflight._GlobalEffect]] = []
        for frame_index in range(frame_count):
            names = set().union(
                *(set(state[5][frame_index]) for state in states if frame_index < len(state[5]))
            )
            merged: dict[str, preflight._GlobalEffect] = {}
            for name in names:
                effects: list[preflight._GlobalEffect] = []
                for state in states:
                    frame = state[5][frame_index] if frame_index < len(state[5]) else {}
                    effect = frame.get(name)
                    if effect is None:
                        # A branch without this effect keeps its binding, while
                        # the path-sensitive write possibility remains unknown.
                        effect = (
                            state[0]
                            .get(name, preflight._BindingKnowledge())
                            .join(preflight._BindingKnowledge(possible_unknown=True)),
                            state[1].get(name),
                        )
                    effects.append(effect)
                knowledge = preflight._BindingKnowledge()
                type_kinds: set[str | None] = set()
                for effect_knowledge, type_kind in effects:
                    knowledge = knowledge.join(effect_knowledge)
                    type_kinds.add(type_kind)
                type_kind = next(iter(type_kinds)) if len(type_kinds) == 1 else None
                merged[name] = (knowledge, type_kind)
            merged_frames.append(merged)
        self.global_effect_frames = merged_frames

    def _visit_binding_paths(self: _Collector, paths: Sequence[Sequence[ast.AST]]) -> None:
        base = self._snapshot_bindings()
        states: list[tuple[Any, ...]] = []
        for nodes in paths:
            self._restore_bindings(base)
            for node in nodes:
                self.visit(node)
            states.append(self._snapshot_bindings())
        self._merge_binding_states(states)

    def _binding_state_key(self: _Collector) -> tuple[Any, ...]:
        bindings = tuple(
            (
                name,
                tuple(sorted(target.sort_key() for target in knowledge.known_possible_targets)),
                knowledge.possible_unknown,
                tuple(sorted(target.sort_key() for target in knowledge.source_value_origins)),
                tuple(sorted(knowledge.builtin_value_kinds)),
                repr(knowledge.source_value),
            )
            for name, knowledge in sorted(self._binding_knowledge_snapshot().items())
        )
        class_members = tuple(
            (
                class_name,
                tuple(
                    (
                        member,
                        tuple(
                            sorted(target.sort_key() for target in knowledge.known_possible_targets)
                        ),
                        knowledge.possible_unknown,
                        tuple(
                            sorted(target.sort_key() for target in knowledge.source_value_origins)
                        ),
                        tuple(sorted(knowledge.builtin_value_kinds)),
                        repr(knowledge.source_value),
                    )
                    for member, knowledge in sorted(members.items())
                ),
            )
            for class_name, members in sorted(self.class_member_bindings.items())
        )
        owner_members = tuple(
            (
                owner.sort_key(),
                tuple(
                    (
                        member,
                        tuple(
                            sorted(target.sort_key() for target in knowledge.known_possible_targets)
                        ),
                        knowledge.possible_unknown,
                        tuple(
                            sorted(target.sort_key() for target in knowledge.source_value_origins)
                        ),
                        tuple(sorted(knowledge.builtin_value_kinds)),
                        repr(knowledge.source_value),
                    )
                    for member, knowledge in sorted(members.items())
                ),
            )
            for owner, members in sorted(
                self.owner_member_bindings.items(),
                key=lambda item: item[0].sort_key(),
            )
        )
        wildcard_overrides = tuple(
            (
                owner.sort_key(),
                tuple(sorted(members)),
            )
            for owner, members in sorted(
                self.owner_member_wildcard_overrides.items(),
                key=lambda item: item[0].sort_key(),
            )
        )
        merged_effects: dict[str, preflight._GlobalEffect] = {}
        for frame in self.global_effect_frames:
            for name, (knowledge, type_kind) in frame.items():
                previous = merged_effects.get(name)
                if previous is None:
                    merged_effects[name] = (knowledge, type_kind)
                else:
                    prior_knowledge, prior_type = previous
                    merged_effects[name] = (
                        prior_knowledge.join(knowledge),
                        prior_type if prior_type == type_kind else None,
                    )
        global_effects = tuple(
            (
                name,
                tuple(sorted(target.sort_key() for target in knowledge.known_possible_targets)),
                knowledge.possible_unknown,
                tuple(sorted(target.sort_key() for target in knowledge.source_value_origins)),
                tuple(sorted(knowledge.builtin_value_kinds)),
                repr(knowledge.source_value),
                type_kind,
            )
            for name, (knowledge, type_kind) in sorted(merged_effects.items())
        )
        return (
            bindings,
            tuple(sorted(self.type_checking_bindings.items())),
            class_members,
            owner_members,
            wildcard_overrides,
            global_effects,
        )
