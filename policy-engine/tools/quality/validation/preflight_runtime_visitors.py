"""Track AST scope and binding visits for runtime import analysis."""
# ruff: noqa: N802

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_runtime_collector import (
        _RuntimeImportCollector as _Collector,
    )


class _RuntimeAstVisitorMixin:
    """Provide AST scope and binding traversal to the collector."""

    def visit_Import(self: _Collector, node: ast.Import) -> None:
        for alias in node.names:
            self._record_candidate(alias.name)
            bound_name = alias.asname or alias.name.split(".")[0]
            bound_module = alias.name if alias.asname else alias.name.split(".")[0]
            self._clear_name_bindings({bound_name})
            self.import_bindings[bound_name] = {(bound_module, None)}
            if alias.name in {"typing", "typing_extensions"}:
                self.type_checking_bindings[bound_name] = "typing_module"

    def visit_ImportFrom(self: _Collector, node: ast.ImportFrom) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        base = preflight._runtime_relative_import(
            self.module,
            node.module,
            node.level,
            is_package=self.is_package,
        )
        if base:
            self._record_candidate(base)
        for alias in node.names:
            if alias.name == "*":
                self.type_checking_bindings.clear()
                if self.resolve_import_name_guards:
                    self._invalidate_import_name()
                continue
            candidate = f"{base}.{alias.name}" if base else alias.name
            self._record_candidate(candidate)
            resolved_candidate = preflight._nearest_known_module(candidate, self.module_names)
            bound_name = alias.asname or alias.name
            self._clear_name_bindings({bound_name})
            if node.module in {"typing", "typing_extensions"} and alias.name == "TYPE_CHECKING":
                self.type_checking_bindings[bound_name] = "type_checking"
            if resolved_candidate == candidate:
                self.import_bindings[bound_name] = {(candidate, None)}
            else:
                resolved_base = (
                    preflight._nearest_known_module(base, self.module_names) if base else None
                )
                self.import_bindings[bound_name] = {(resolved_base or base, alias.name)}

    def _import_name_guard_branch(self: _Collector, node: ast.AST) -> bool | None:
        """Resolve a main guard only while its string binding remains established."""
        if not self.resolve_import_name_guards:
            return None
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            branch = self._import_name_guard_branch(node.operand)
            return None if branch is None else not branch
        if not (
            isinstance(node, ast.Compare)
            and len(node.ops) == len(node.comparators) == 1
            and isinstance(node.ops[0], (ast.Eq, ast.NotEq))
        ):
            return None
        left, right = node.left, node.comparators[0]
        if isinstance(left, ast.Constant) and isinstance(right, ast.Name):
            left, right = right, left
        if not (
            isinstance(left, ast.Name)
            and left.id == "__name__"
            and isinstance(right, ast.Constant)
            and right.value == "__main__"
        ):
            return None
        value = self._source_value_for_expression(left)
        if value.kind != "string" or value.name is None:
            return None
        equal = value.name == "__main__"
        return equal if isinstance(node.ops[0], ast.Eq) else not equal

    def _invalidate_import_name(self: _Collector) -> None:
        """Retain uncertainty when the current module namespace can escape."""
        from tools.quality.validation import decomposition_preflight as preflight

        shadowed = self.function_local_names_stack[-1] if self.function_local_names_stack else set()
        self._apply_global_effect(
            "__name__",
            (preflight._BindingKnowledge(possible_unknown=True), None),
            shadowed_names=shadowed,
        )

    def visit_Name(self: _Collector, node: ast.Name) -> None:
        if not self.resolve_import_name_guards or not isinstance(node.ctx, ast.Load):
            return
        builtin = self._known_builtin_symbol(node)
        imports = self._binding_knowledge(node.id).targets_for("import")
        if (
            node.id == "__builtins__"
            or builtin in {"globals", "locals", "vars", "exec", "eval", "__import__"}
            or any(
                (target.module == "sys" and target.symbol in {None, "modules"})
                or (target.module == "builtins" and target.symbol is None)
                for target in imports
            )
        ):
            self._invalidate_import_name()

    def visit_Attribute(self: _Collector, node: ast.Attribute) -> None:
        if self.resolve_import_name_guards and node.attr in {"modules", "__dict__"}:
            self._invalidate_import_name()
        self.visit(node.value)

    def visit_If(self: _Collector, node: ast.If) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        self.visit(node.test)
        runtime_branch = preflight._type_checking_runtime_branch(
            node.test,
            bindings=self.type_checking_bindings,
        )
        if runtime_branch is None:
            runtime_branch = self._import_name_guard_branch(node.test)
        if runtime_branch is False:
            for statement in node.orelse:
                self.visit(statement)
            return
        if runtime_branch is True:
            for statement in node.body:
                self.visit(statement)
            return
        self._visit_binding_paths((node.body, node.orelse))

    def visit_Match(self: _Collector, node: ast.Match) -> None:
        subject_knowledge = self._knowledge_for_expression(node.subject)
        self.visit(node.subject)
        base = self._snapshot_bindings()
        states = [base]
        for case in node.cases:
            self._restore_bindings(base)
            self._bind_pattern_values(
                case.pattern, node.subject, subject_knowledge=subject_knowledge
            )
            if case.guard is not None:
                self.visit(case.guard)
            for statement in case.body:
                self.visit(statement)
            states.append(self._snapshot_bindings())
        self._merge_binding_states(states)

    def visit_FunctionDef(self: _Collector, node: ast.FunctionDef) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                self._record_callable(decorator)
            self.visit(decorator)
        qualified_name = f"{self.scope_prefix}.{node.name}" if self.scope_prefix else node.name
        reference = (self.module, qualified_name, node.lineno, node.col_offset)
        default_bindings: dict[str, preflight._BindingKnowledge] = {}
        positional = [*node.args.posonlyargs, *node.args.args]
        first_default = len(positional) - len(node.args.defaults)
        for parameter, default in zip(positional[first_default:], node.args.defaults, strict=True):
            default_bindings[parameter.arg] = self._knowledge_for_expression(default)
            self.visit(default)
        for parameter, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
            if default is not None:
                default_bindings[parameter.arg] = self._knowledge_for_expression(default)
                self.visit(default)
        if default_bindings:
            previous_defaults = self.function_default_bindings.get(reference, {})
            joined_defaults = dict(previous_defaults)
            for parameter, knowledge in default_bindings.items():
                joined_defaults[parameter] = joined_defaults.get(
                    parameter, preflight._BindingKnowledge()
                ).join(knowledge)
            self.function_default_bindings[reference] = joined_defaults
        if not self.future_annotations:
            annotation_arguments = [
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
            ]
            if node.args.vararg is not None:
                annotation_arguments.append(node.args.vararg)
            if node.args.kwarg is not None:
                annotation_arguments.append(node.args.kwarg)
            for argument in annotation_arguments:
                if argument.annotation is not None:
                    self.visit(argument.annotation)
            if node.returns is not None:
                self.visit(node.returns)
        self._clear_name_bindings({node.name})
        self.callable_aliases[node.name] = {
            (self.module, qualified_name, node.lineno, node.col_offset)
        }

    # ast.NodeVisitor requires these exact protocol spellings.
    visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

    def visit_Lambda(self: _Collector, node: ast.Lambda) -> None:
        defaults = [*node.args.defaults, *(item for item in node.args.kw_defaults if item)]
        for default in defaults:
            self.visit(default)

    def visit_ClassDef(self: _Collector, node: ast.ClassDef) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        saved_scope_kind = self.scope_kind
        saved_scope_prefix = self.scope_prefix
        saved_class_context = self.class_context
        base_targets: set[tuple[str, str]] = set()
        unknown_base = False
        metaclass_knowledge: preflight._BindingKnowledge | None = None
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                self._record_callable(decorator)
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
            resolved_bases = self._class_targets(base)
            base_targets.update(resolved_bases)
            if not resolved_bases and not self._is_known_builtin_class_expression(base):
                unknown_base = True
        for keyword in node.keywords:
            if keyword.arg == "metaclass":
                if self._known_builtin_symbol(keyword.value) != "type":
                    metaclass_knowledge = self._knowledge_for_expression(keyword.value)
                self._record_callable(keyword.value)
            self.visit(keyword.value)
        # Decorators, bases, and class keywords run in the enclosing scope. Keep
        # their effects when the separate class-body namespace is discarded.
        saved_bindings = self._snapshot_bindings()
        qualified_name = f"{self.scope_prefix}.{node.name}" if self.scope_prefix else node.name
        class_target = (self.module, qualified_name)
        if unknown_base:
            self.source_class_base_unknown.add(class_target)
        if metaclass_knowledge is not None:
            self.source_class_metaclasses[class_target] = self.source_class_metaclasses.get(
                class_target, preflight._BindingKnowledge()
            ).join(metaclass_knowledge)
        if base_targets:
            self.source_class_bases.setdefault((self.module, qualified_name), set()).update(
                base_targets
            )
        class_global_writes = preflight._global_writes_in_statements(node.body)
        class_scope_collector = preflight._FunctionBindingCollector()
        for statement in node.body:
            class_scope_collector.visit(statement)
        class_bound_names = class_scope_collector.bound - class_global_writes
        self.scope_prefix = qualified_name
        self.scope_kind = "class"
        self.class_context = qualified_name
        self.function_local_names_stack.append(class_bound_names)
        self.global_effect_frames.append({})
        for statement in node.body:
            self.visit(statement)
        class_bindings = self._snapshot_bindings()
        class_effects = dict(class_bindings[5][-1])
        for global_name in class_global_writes:
            class_effects[global_name] = (
                class_bindings[0].get(global_name, preflight._BindingKnowledge()),
                class_bindings[1].get(global_name),
            )
        self._restore_bindings(saved_bindings)
        self.function_local_names_stack.pop()
        self.owner_member_bindings = {
            owner: members.copy() for owner, members in class_bindings[3].items()
        }
        self.owner_member_wildcard_overrides = {
            owner: members.copy() for owner, members in class_bindings[4].items()
        }
        self.scope_kind = saved_scope_kind
        self.scope_prefix = saved_scope_prefix
        self.class_context = saved_class_context
        self._clear_name_bindings({node.name} | class_global_writes)
        (
            class_knowledge,
            _class_type_checking,
            _class_member_exports,
            _class_owner_members,
            _class_wildcard_overrides,
            _class_global_effect_frames,
        ) = class_bindings
        self.class_member_bindings[qualified_name] = {
            name: knowledge
            for name, knowledge in class_knowledge.items()
            if name in class_bound_names
        }
        constructor_targets = self._callable_in_module(self.module, f"{qualified_name}.__init__")
        class_knowledge = preflight._BindingKnowledge(
            frozenset(
                {
                    preflight._BindingTarget("class", self.module, qualified_name),
                    *(
                        preflight._BindingTarget("callable", module, symbol, line, column)
                        for module, symbol, line, column in constructor_targets
                    ),
                }
            )
        )
        self._write_binding_knowledge(node.name, class_knowledge)
        caller_locals = (
            self.function_local_names_stack[-1] if self.function_local_names_stack else set()
        )
        for global_name, effect in class_effects.items():
            self._apply_global_effect(global_name, effect, shadowed_names=caller_locals)

    def _bind_knowledge_to_names(
        self: _Collector, names: set[str], knowledge: preflight._BindingKnowledge
    ) -> None:
        """Write one complete binding lattice through the shared assignment sink."""
        self._clear_name_bindings(names)
        for name in names:
            self._write_binding_knowledge(name, knowledge)

    def _bind_pattern_values(
        self: _Collector,
        pattern: ast.pattern,
        subject: ast.AST,
        *,
        subject_knowledge: preflight._BindingKnowledge | None = None,
    ) -> None:
        """Carry subject provenance into captures without inventing element types."""
        from tools.quality.validation import decomposition_preflight as preflight

        names = preflight._pattern_binding_names(pattern)
        if not names:
            return
        if subject_knowledge is None:
            subject_knowledge = self._knowledge_for_expression(subject)
        self._bind_unknown(names, source_value_origins=subject_knowledge.source_value_origins)
        # A top-level MatchAs captures the subject itself. Nested captures may
        # select an element or attribute, so retain provenance but not its type.
        if isinstance(pattern, ast.MatchAs) and pattern.name:
            self._bind_knowledge_to_names({pattern.name}, subject_knowledge)

    def visit_Assign(self: _Collector, node: ast.Assign) -> None:
        knowledge = self._knowledge_for_expression(node.value)
        self.visit(node.value)
        for target in node.targets:
            self.visit(target)
            self._bind_target_knowledge(target, knowledge)

    def visit_AnnAssign(self: _Collector, node: ast.AnnAssign) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        knowledge = self._knowledge_for_expression(node.value) if node.value is not None else None
        self.visit(node.target)
        if self.scope_kind != "function" and not self.future_annotations:
            self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)
        if knowledge is None:
            self._bind_unknown(preflight._binding_names(node.target))
        else:
            self._bind_target_knowledge(node.target, knowledge)

    def visit_AugAssign(self: _Collector, node: ast.AugAssign) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        prior = self._knowledge_for_expression(node.target)
        right = self._knowledge_for_expression(node.value)
        origins = set(prior.source_value_origins | right.source_value_origins)
        origins.update(self._source_value_origins_for_expression(node.target))
        origins.update(self._source_value_origins_for_expression(node.value))
        self.visit(node.target)
        self.visit(node.value)
        if isinstance(node.target, ast.Name):
            old_value = prior.source_value or preflight._DYNAMIC_UNKNOWN
            right_value = right.source_value or preflight._DYNAMIC_UNKNOWN
            source_value = (
                preflight._source_value_add(old_value, right_value)
                if isinstance(node.op, ast.Add)
                else preflight._DYNAMIC_UNKNOWN
            )
            self._bind_target_knowledge(
                node.target,
                replace(prior.join(right), source_value=source_value),
            )
        else:
            self._bind_unknown_target(node.target, origins)

    def _storage_targets(self: _Collector, target: ast.AST) -> list[ast.AST]:
        if isinstance(target, (ast.Tuple, ast.List)):
            return [stored for item in target.elts for stored in self._storage_targets(item)]
        if isinstance(target, ast.Starred):
            return self._storage_targets(target.value)
        return [target] if isinstance(target, (ast.Attribute, ast.Subscript)) else []

    def _storage_member_name(self: _Collector, target: ast.AST) -> str | None:
        if isinstance(target, ast.Attribute):
            return f"attr:{target.attr}"
        if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
            value = target.slice.value
            if value is None or isinstance(value, (bool, int, str, bytes)):
                return f"sub:{type(value).__name__}:{value!r}"
        return None

    def _record_unresolved_storage(
        self: _Collector, target: ast.AST, origins: Iterable[preflight._BindingTarget]
    ) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        self._record_dispatch_observation(
            target,
            receiver_form="BindingTarget",
            class_targets=set(),
            callable_targets=set(),
            reasons={"source_derived_binding_target_not_summarized"},
            binding_knowledge=preflight._BindingKnowledge(
                possible_unknown=True,
                source_value_origins=frozenset(origins),
            ),
            record_unresolved_value=True,
        )

    def _apply_owner_member_effect(
        self: _Collector,
        node: ast.AST,
        owner_knowledge: preflight._BindingKnowledge,
        member: str | None,
        value_knowledge: preflight._BindingKnowledge,
        *,
        must_apply: bool,
    ) -> None:
        """Transfer one possible/guaranteed write without erasing prior origins."""
        from tools.quality.validation import decomposition_preflight as preflight

        owners, owner_incomplete = self._owner_targets_for_knowledge(owner_knowledge)
        origins = set(owner_knowledge.source_value_origins)
        origins.update(value_knowledge.source_value_origins)
        effect_is_exact = (
            must_apply and not owner_incomplete and len(owners) == 1 and member is not None
        )

        # Exact owner/key state can retain a possible effect without producing a
        # premature gate finding: a later source-member read observes the joined
        # value. Untrackable owners and dynamic keys need an explicit observation.
        exact_builtin_dict_storage = (
            owner_knowledge.builtin_value_kinds == frozenset({"dict"})
            and not owner_knowledge.possible_unknown
            and member is not None
            and member.startswith("sub:")
        )
        if (
            origins
            and (not owners or owner_incomplete or member is None)
            and not exact_builtin_dict_storage
        ):
            self._record_unresolved_storage(node, origins)

        effect_knowledge = (
            value_knowledge
            if effect_is_exact
            else value_knowledge.join(preflight._BindingKnowledge(possible_unknown=True))
        )
        for owner in owners:
            member_map = self.owner_member_bindings.setdefault(owner, {})
            if member is None:
                member_map["*"] = member_map.get("*", preflight._BindingKnowledge()).join(
                    effect_knowledge
                )
                self.owner_member_wildcard_overrides.pop(owner, None)
            elif effect_is_exact:
                member_map[member] = effect_knowledge
                self.owner_member_wildcard_overrides.setdefault(owner, set()).add(member)
            else:
                prior, _found = self._owner_member_knowledge({owner}, member)
                member_map[member] = prior.join(effect_knowledge)

    def _bind_target_knowledge(
        self: _Collector,
        target: ast.AST,
        knowledge: preflight._BindingKnowledge,
        *,
        member_effect_must_apply: bool = True,
    ) -> None:
        """Write lexical bindings and transfer the complete owner/member effect."""
        from tools.quality.validation import decomposition_preflight as preflight

        names = preflight._binding_names(target)
        if names:
            self._bind_knowledge_to_names(names, knowledge)

        for owner_name in preflight._binding_target_owner_names(target):
            owner_knowledge = self._binding_knowledge(owner_name).join(
                preflight._BindingKnowledge(source_value_origins=knowledge.source_value_origins)
            )
            self._bind_knowledge_to_names({owner_name}, owner_knowledge)

        storage_targets = self._storage_targets(target)
        unpacked = isinstance(target, (ast.Tuple, ast.List, ast.Starred))
        for stored in storage_targets:
            owner_expression = stored.value
            owner_knowledge = self._knowledge_for_expression(owner_expression)
            stored_knowledge = (
                preflight._BindingKnowledge(
                    possible_unknown=True,
                    source_value_origins=knowledge.source_value_origins,
                )
                if unpacked
                else knowledge
            )
            self._apply_owner_member_effect(
                stored,
                owner_knowledge,
                self._storage_member_name(stored),
                stored_knowledge,
                must_apply=member_effect_must_apply,
            )

    def _bind_unknown_target(
        self: _Collector,
        target: ast.AST,
        source_value_origins: Iterable[preflight._BindingTarget] = (),
        *,
        member_effect_must_apply: bool = True,
    ) -> None:
        """Bind unknown values while retaining whether the member write is certain."""
        from tools.quality.validation import decomposition_preflight as preflight

        self._bind_target_knowledge(
            target,
            preflight._BindingKnowledge(
                possible_unknown=True,
                source_value_origins=frozenset(source_value_origins),
            ),
            member_effect_must_apply=member_effect_must_apply,
        )

    def _bind_unknown(
        self: _Collector,
        names: set[str],
        *,
        source_value_origins: Iterable[preflight._BindingTarget] = (),
    ) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        self._bind_knowledge_to_names(
            names,
            preflight._BindingKnowledge(
                possible_unknown=True,
                source_value_origins=frozenset(source_value_origins),
            ),
        )

    def visit_NamedExpr(self: _Collector, node: ast.NamedExpr) -> None:
        knowledge = self._knowledge_for_expression(node.value)
        self.visit(node.value)
        self._bind_target_knowledge(node.target, knowledge)

    def visit_Delete(self: _Collector, node: ast.Delete) -> None:
        for target in node.targets:
            origins = self._source_value_origins_for_expression(target)
            self._bind_unknown_target(target, origins)
            self.visit(target)

    def visit_For(self: _Collector, node: ast.For) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        iter_knowledge = self._knowledge_for_expression(node.iter)
        self.visit(node.iter)
        self._bind_target_knowledge(
            node.target,
            preflight._BindingKnowledge(
                possible_unknown=True,
                source_value_origins=iter_knowledge.source_value_origins,
                builtin_value_kinds=self._iterated_builtin_value_kinds(iter_knowledge),
            ),
            member_effect_must_apply=False,
        )
        self._visit_binding_paths(((), (*node.body, *node.orelse)))

    # ast.NodeVisitor requires these exact protocol spellings.
    visit_AsyncFor = visit_For  # noqa: N815

    def visit_While(self: _Collector, node: ast.While) -> None:
        self.visit(node.test)
        self._visit_binding_paths(((), (*node.body, *node.orelse)))

    def visit_Try(self: _Collector, node: ast.Try) -> None:
        base = self._snapshot_bindings()
        states = []
        self._restore_bindings(base)
        for statement in (*node.body, *node.orelse, *node.finalbody):
            self.visit(statement)
        states.append(self._snapshot_bindings())
        for handler in node.handlers:
            self._restore_bindings(base)
            handler_origins = (
                self._source_value_origins_for_expression(handler.type)
                if handler.type is not None
                else set()
            )
            if handler.type is not None:
                self.visit(handler.type)
            if handler.name:
                self._bind_unknown({handler.name}, source_value_origins=handler_origins)
            for statement in (*handler.body, *node.finalbody):
                self.visit(statement)
            if handler.name:
                self._bind_unknown({handler.name})
            states.append(self._snapshot_bindings())
        self._merge_binding_states(states)

    # ast.NodeVisitor requires these exact protocol spellings.
    visit_TryStar = visit_Try  # noqa: N815

    def visit_ExceptHandler(self: _Collector, node: ast.ExceptHandler) -> None:
        handler_origins = (
            self._source_value_origins_for_expression(node.type) if node.type is not None else set()
        )
        if node.type is not None:
            self.visit(node.type)
        if node.name:
            self._bind_unknown({node.name}, source_value_origins=handler_origins)
        for statement in node.body:
            self.visit(statement)
        if node.name:
            self._bind_unknown({node.name})

    def visit_With(self: _Collector, node: ast.With) -> None:
        for item in node.items:
            context_origins = self._source_value_origins_for_expression(item.context_expr)
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._bind_unknown_target(item.optional_vars, context_origins)
        for statement in node.body:
            self.visit(statement)

    # ast.NodeVisitor requires these exact protocol spellings.
    visit_AsyncWith = visit_With  # noqa: N815

    def _visit_comprehension(
        self: _Collector, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
    ) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        generators = node.generators
        target_names = (
            set().union(*(preflight._binding_names(generator.target) for generator in generators))
            if generators
            else set()
        )
        previous_bindings = self._binding_knowledge_snapshot()
        previous_type_bindings = self.type_checking_bindings.copy()
        try:
            for generator in generators:
                iter_knowledge = self._knowledge_for_expression(generator.iter)
                self.visit(generator.iter)
                self._bind_target_knowledge(
                    generator.target,
                    preflight._BindingKnowledge(
                        possible_unknown=True,
                        source_value_origins=iter_knowledge.source_value_origins,
                        builtin_value_kinds=self._iterated_builtin_value_kinds(iter_knowledge),
                    ),
                    member_effect_must_apply=False,
                )
                for condition in generator.ifs:
                    self.visit(condition)
            if isinstance(node, ast.DictComp):
                self.visit(node.key)
                self.visit(node.value)
            else:
                self.visit(node.elt)
        finally:
            for name in target_names:
                self._clear_name_bindings({name})
                if name in previous_bindings:
                    self._write_binding_knowledge(name, previous_bindings[name])
                if name in previous_type_bindings:
                    self.type_checking_bindings[name] = previous_type_bindings[name]

    def visit_ListComp(self: _Collector, node: ast.ListComp) -> None:
        self._visit_comprehension(node)

    # ast.NodeVisitor requires these exact protocol spellings.
    visit_SetComp = visit_ListComp  # noqa: N815
    # ast.NodeVisitor requires these exact protocol spellings.
    visit_DictComp = visit_ListComp  # noqa: N815
    # ast.NodeVisitor requires these exact protocol spellings.
    visit_GeneratorExp = visit_ListComp  # noqa: N815
