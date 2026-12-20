"""Propagate importer bindings through statements and control-flow joins."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_scan_source import _DynamicImportSourceScanner


def _process_statement(
    self: _DynamicImportSourceScanner,
    node: ast.stmt,
    environment: dict[str, preflight._DynamicImportBinding],
    local_names: set[str],
    scope_info: Mapping[str, set[str]],
    pending: list[preflight._PendingDynamicImportScope],
    closure_env: Mapping[str, preflight._DynamicImportBinding],
) -> dict[str, preflight._DynamicImportBinding]:
    from tools.quality.validation import decomposition_preflight as preflight

    if preflight._dynamic_type_checking_namespace_reflection(node, environment):
        self._invalidate_type_checking_namespace_bindings(environment)
    self._invalidate_type_checking_modules(
        preflight._dynamic_type_checking_module_effects(node, environment), environment
    )
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        if preflight._dynamic_deferred_scope_namespace_reflection(node, environment):
            self._invalidate_type_checking_namespace_bindings(environment)
        self._invalidate_type_checking_modules(
            preflight._dynamic_deferred_scope_module_effects(node, environment), environment
        )
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        global_writes, nonlocal_writes = preflight._dynamic_scope_cross_writes(node)
        self._register_deferred_scope_effects(
            global_writes, nonlocal_writes, environment, scope_info, closure_env
        )
        for expression in node.decorator_list:
            binding = self._expression_binding(expression, environment, pending, scope_info)
            self._reject_guarded_escape(binding, expression, "a function decorator")
            self._remember_unmodeled_temporal_invocation(
                node, environment, scope_info, "implicit function decorator application"
            )
        defaults: dict[str, preflight._DynamicImportBinding] = {}
        positional_parameters = (*node.args.posonlyargs, *node.args.args)
        default_offset = len(positional_parameters) - len(node.args.defaults)
        for index, expression in enumerate(node.args.defaults):
            binding = self._expression_binding(expression, environment, pending, scope_info)
            self._reject_guarded_escape(binding, expression, "a function default")
            defaults[positional_parameters[default_offset + index].arg] = binding
        for argument, expression in zip(
            node.args.kwonlyargs,
            node.args.kw_defaults,
            strict=True,
        ):
            if expression is not None:
                binding = self._expression_binding(expression, environment, pending, scope_info)
                self._reject_guarded_escape(binding, expression, "a function default")
                defaults[argument.arg] = binding
        for argument in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
            *((node.args.vararg,) if node.args.vararg else ()),
            *((node.args.kwarg,) if node.args.kwarg else ()),
        ):
            if argument.annotation is not None:
                self._check_annotation(
                    argument.annotation,
                    environment,
                    pending,
                    scope_info,
                    "a function annotation",
                )
        if node.returns is not None:
            self._check_annotation(
                node.returns,
                environment,
                pending,
                scope_info,
                "a function annotation",
            )
        if self._source_code_depth and scope_info is not self._module_scope_info:
            if node.decorator_list or node.args.defaults or any(node.args.kw_defaults):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: reconstructed nested callable "
                    "defaults or decorators are unsupported"
                )
            reads, _, children = preflight._dynamic_scope_read_dependencies(node)
            all_reads = set(reads)
            for child in children:
                all_reads.update(preflight._dynamic_scope_read_dependencies(child)[0])
            free = tuple(sorted(all_reads & scope_info.get("_source_lexical", set())))
            if not set(free) <= scope_info.get("_source_stable_cells", set()):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: reconstructed nested callable "
                    "has mutable or unproven closure cells"
                )
            captures = tuple(environment[name] for name in free)
            if any(
                value.kind in {"unknown", "ambiguous", "object", "mapping", "namespace"}
                for value in captures
            ):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: reconstructed closure value is unresolved"
                )
            origin = self._selected_code_origin(node, node, free_variables=free)
            environment[node.name] = preflight._DynamicImportBinding(
                "source_closure",
                origin_name=origin.identity,
                code_origin=origin,
                globals_owner=self.module_name,
                function_builtins=self._active_code_builtins,
                closure_names=free,
                source_arguments=captures,
            )
        elif scope_info is self._module_scope_info:
            identity = f"{self.relative_path}:{node.lineno}:{node.col_offset}"
            member = (
                self.source_context.member_for_path(self.source_path)
                if self.source_context is not None
                else None
            )
            node_locator = (
                self.source_context.node_locator(member, node)
                if (
                    self._active_tree_is_selected
                    and self.source_context is not None
                    and member is not None
                )
                else None
            )
            self._module_function_summaries[identity] = preflight._DynamicImportFunctionSummary(
                defaults=defaults,
                node_locator=node_locator,
                node_without_source_context=node if node_locator is None else None,
                stdlib_lru_cache_wrapper=self._is_stdlib_lru_cache_declaration(
                    node.decorator_list, environment
                ),
            )
            environment[node.name] = preflight._DynamicImportBinding(
                "source_function",
                name=node.name,
                origin_name=identity,
            )
        elif "_eager_class_definition" in scope_info:
            identity = f"{self.relative_path}:{node.lineno}:{node.col_offset}"
            scope_info["_eager_class_definition"].add(identity)
            environment[node.name] = preflight._DynamicImportBinding(
                "source_function",
                name=node.name,
                origin_name=identity,
            )
        else:
            environment[node.name] = preflight._DYNAMIC_OTHER
        pending.append(
            preflight._PendingDynamicImportScope(
                node,
                environment.copy(),
                dict(self._importer_binding_mutations),
            )
        )
        return environment
    if isinstance(node, ast.ClassDef):
        global_writes, nonlocal_writes = preflight._dynamic_scope_cross_writes(node)
        self._register_deferred_scope_effects(
            global_writes, nonlocal_writes, environment, scope_info, closure_env
        )
        for expression in node.decorator_list:
            binding = self._expression_binding(expression, environment, pending, scope_info)
            self._reject_guarded_escape(binding, expression, "a class decorator")
            self._remember_unmodeled_temporal_invocation(
                node, environment, scope_info, "implicit class decorator application"
            )
        for expression in node.bases:
            binding = self._expression_binding(expression, environment, pending, scope_info)
            self._reject_guarded_escape(binding, expression, "a class definition")
        for keyword in node.keywords:
            binding = self._expression_binding(keyword.value, environment, pending, scope_info)
            self._reject_guarded_escape(binding, keyword.value, "a class definition")
        eager_definition = self._definition_effects_only and (
            self._active_module_function_stack
            or (
                self._module_execution_active
                and (scope_info is self._module_scope_info or "_class" in scope_info)
            )
        )
        if eager_definition:
            previous_module_environment = self._active_module_environment
            module_environment = (
                environment
                if scope_info is self._module_scope_info
                else previous_module_environment or self._module_environment
            )
            self._active_module_environment = module_environment
            try:
                self._scan_class(
                    node,
                    closure_env if "_class" in scope_info else environment,
                    module_environment,
                    definition_namespace_only=True,
                )
            finally:
                self._active_module_environment = previous_module_environment
        source_tree = (
            self.source_bindings._module_tree(self.module_name)
            if self.source_bindings is not None and self.module_name is not None
            else None
        )
        if source_tree is not None and any(statement is node for statement in source_tree.body):
            environment[node.name] = replace(
                preflight._DYNAMIC_OTHER,
                origin_name=f"{self.module_name}.{node.name}",
            )
        else:
            environment[node.name] = preflight._DYNAMIC_OTHER
        if eager_definition:
            return environment
        eager_calls = preflight._DefinitionTimeCallVisitor(
            future_annotations=self.future_annotations
        )
        eager_calls.visit(node)
        for call in eager_calls.calls:
            self._remember_unmodeled_temporal_invocation(
                call,
                environment,
                scope_info,
                "a deferred definition-time source scope",
            )
        pending.append(
            preflight._PendingDynamicImportScope(
                node,
                environment.copy(),
                dict(self._importer_binding_mutations),
            )
        )
        return environment
    if isinstance(node, ast.Import):
        for alias in node.names:
            bound_name = alias.asname or alias.name.split(".", 1)[0]
            imported_module = alias.name if alias.asname else alias.name.split(".", 1)[0]
            value = self._import_binding(imported_module, None, bound_name)
            self._check_cross_scope_write(
                ast.Name(id=bound_name, ctx=ast.Store()),
                value,
                environment,
                scope_info,
                node.lineno,
            )
            self._assign_target(
                ast.Name(id=bound_name, ctx=ast.Store()),
                value,
                environment,
                pending,
                scope_info,
            )
        return environment
    if isinstance(node, ast.ImportFrom):
        if any(alias.name == "*" for alias in node.names):
            for name, value in tuple(environment.items()):
                if value.guarded:
                    environment[name] = preflight._dynamic_unknown_projection(value)
            for name in preflight._DYNAMIC_IMPORT_GUARDED_ROOTS:
                unknown = self._unknown_binding(name)
                self._note_importer_binding_write(
                    name, environment.get(name, self._unknown_binding(name)), unknown
                )
                environment[name] = unknown
            return environment
        module = ("." * node.level) + (node.module or "")
        for alias in node.names:
            bound_name = alias.asname or alias.name
            value = self._import_binding(module, alias.name, bound_name)
            self._check_cross_scope_write(
                ast.Name(id=bound_name, ctx=ast.Store()),
                value,
                environment,
                scope_info,
                node.lineno,
            )
            self._assign_target(
                ast.Name(id=bound_name, ctx=ast.Store()),
                value,
                environment,
                pending,
                scope_info,
            )
        return environment
    if isinstance(node, ast.Assign):
        if (
            self._source_instance_summary
            and self._source_summary_fields is not None
            and all(
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
                and target.attr not in self._source_summary_fields
                for target in node.targets
            )
        ):
            return environment
        value = self._expression_binding(node.value, environment, pending, scope_info)
        if self._is_passive_compile_call(node.value, environment, scope_info):
            value = preflight._DYNAMIC_PASSIVE_COMPILED_CODE
            passive_locals = scope_info.get("_passive_code_locals", ())
            if (
                len(node.targets) != 1
                or not isinstance(node.targets[0], ast.Name)
                or node.targets[0].id not in passive_locals
            ):
                self._reject_guarded_escape(value, node, "compiler result storage")
        if id(node) == self._module_literal_export_list_declaration:
            value = replace(value, origin_name=f"{self.module_name}.__all__")
        if (
            scope_info is self._module_scope_info
            and self._module_execution_active
            and self.source_bindings is not None
            and self.module_name in self.source_bindings._selected_source_module_names()
            and isinstance(node.value, ast.Dict)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and preflight._dynamic_is_source_lazy_export_map(
                self.module_name,
                node.targets[0].id,
                node.value,
                value,
                grouped_declaration=node.targets[0].id in self._module_group_names,
            )
        ):
            value = replace(
                value,
                origin_name=f"{self.module_name}.{node.targets[0].id}",
                mapping_allocation=(
                    self._source_node_identity(node.value)
                    if id(node.value) in self._module_literal_map_allocations
                    else None
                ),
            )
        for target in node.targets:
            self._check_cross_scope_write(target, value, environment, scope_info, node.lineno)
            self._assign_target(target, value, environment, pending, scope_info)
        return environment
    if isinstance(node, ast.AnnAssign):
        self._check_annotation(node.annotation, environment, pending, scope_info, "an annotation")
        if node.value is None and "_eager_class_definition" in scope_info:
            return environment
        if (
            self._source_instance_summary
            and self._source_summary_fields is not None
            and isinstance(node.target, ast.Attribute)
            and isinstance(node.target.value, ast.Name)
            and node.target.value.id == "self"
            and node.target.attr not in self._source_summary_fields
        ):
            return environment
        value = (
            self._expression_binding(node.value, environment, pending, scope_info)
            if node.value is not None
            else preflight._DYNAMIC_UNKNOWN
        )
        if (
            node.value is not None
            and scope_info is self._module_scope_info
            and self._module_execution_active
            and self.source_bindings is not None
            and self.module_name in self.source_bindings._selected_source_module_names()
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Dict)
            and preflight._dynamic_is_source_lazy_export_map(
                self.module_name,
                node.target.id,
                node.value,
                value,
                grouped_declaration=node.target.id in self._module_group_names,
            )
        ):
            value = replace(
                value,
                origin_name=f"{self.module_name}.{node.target.id}",
                mapping_allocation=(
                    self._source_node_identity(node.value)
                    if id(node.value) in self._module_literal_map_allocations
                    else None
                ),
            )
        self._check_cross_scope_write(node.target, value, environment, scope_info, node.lineno)
        self._assign_target(node.target, value, environment, pending, scope_info)
        return environment
    if isinstance(node, ast.TypeAlias):
        value = self._expression_binding(node.value, environment, pending, scope_info)
        self._reject_guarded_escape(value, node.value, "a type alias")
        self._assign_target(node.name, preflight._DYNAMIC_OTHER, environment, pending, scope_info)
        pending.append(
            preflight._PendingDynamicImportScope(
                node,
                environment.copy(),
                dict(self._importer_binding_mutations),
            )
        )
        return environment
    if isinstance(node, ast.NamedExpr):
        value = self._expression_binding(node.value, environment, pending, scope_info)
        self._assign_target(node.target, value, environment, pending, scope_info)
        return environment
    if isinstance(node, ast.Expr):
        if isinstance(node.value, ast.Yield | ast.YieldFrom) and node.value.value is not None:
            yielded = self._expression_binding(
                node.value.value,
                environment,
                pending,
                scope_info,
            )
            self._reject_guarded_escape(yielded, node.value, "yield")
            self._invalidate_source_class_effects((yielded,))
        else:
            self._expression_binding(node.value, environment, pending, scope_info)
        return environment
    if isinstance(node, ast.Delete):
        if "_eager_class_definition" in scope_info and any(
            isinstance(child, ast.Name) and isinstance(child.ctx, ast.Del)
            for target in node.targets
            for child in ast.walk(target)
        ):
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: class namespace deletion is unresolved"
            )
        for target in node.targets:
            if isinstance(target, ast.Name):
                self._check_cross_scope_write(
                    target,
                    self._unknown_binding(target.id),
                    environment,
                    scope_info,
                    node.lineno,
                )
                deleted = preflight._DYNAMIC_UNBOUND
                if scope_info is self._module_scope_info or target.id in scope_info.get(
                    "globals", set()
                ):
                    self._note_importer_binding_write(
                        target.id,
                        environment.get(target.id, self._unknown_binding(target.id)),
                        deleted,
                    )
                environment[target.id] = deleted
                if (
                    self._active_module_function_stack
                    and self._active_module_environment is not None
                    and target.id in scope_info.get("globals", set())
                ):
                    self._active_module_environment[target.id] = preflight._DYNAMIC_UNBOUND
            elif isinstance(target, ast.Attribute):
                receiver = self._expression_binding(target.value, environment, pending, scope_info)
                owner = self._module_namespace_owner(receiver, scope_info)
                if owner is not None:
                    self._module_namespace_write(owner, target.attr, None)
                else:
                    self._assign_target(
                        target, preflight._DYNAMIC_OTHER, environment, pending, scope_info
                    )
            elif isinstance(target, ast.Subscript):
                receiver = self._expression_binding(target.value, environment, pending, scope_info)
                owner = self._module_namespace_owner(receiver, scope_info)
                if owner is not None:
                    key = self._expression_binding(target.slice, environment, pending, scope_info)
                    key_known, key_value = preflight._dynamic_binding_literal_key_value(key)
                    self._module_namespace_write(
                        owner,
                        key_value if key_known and isinstance(key_value, str) else None,
                        None,
                    )
                else:
                    self._assign_target(
                        target,
                        preflight._DYNAMIC_OTHER,
                        environment,
                        pending,
                        scope_info,
                        delete=True,
                    )
            else:
                self._assign_target(
                    target, preflight._DYNAMIC_OTHER, environment, pending, scope_info
                )
        return environment
    if isinstance(node, ast.If):
        if (
            self._source_instance_summary
            and self._source_summary_fields is not None
            and self.source_bindings is not None
            and not self.source_bindings._summary_block_writes_relevant(
                (*node.body, *node.orelse),
                self._source_summary_fields,
                self._source_summary_locals,
            )
        ):
            return environment
        condition = self._expression_binding(node.test, environment, pending, scope_info)
        if (
            condition.kind in {"unknown", "ambiguous", "object", "other"}
            and not condition.literal_key_known
        ):
            self._source_code_opaque_effect = True
        runtime_type_checking_branch = preflight._type_checking_runtime_branch(
            node.test, bindings=self._type_checking_bindings(environment)
        )
        if runtime_type_checking_branch is not None:
            selected = node.body if runtime_type_checking_branch else node.orelse
            return self._scan_statements(
                selected,
                environment,
                local_names,
                scope_info,
                pending,
                closure_env,
            )
        known_branch = self._known_comprehension_condition(node.test, environment)
        if isinstance(node.test, ast.Constant) and isinstance(node.test.value, bool):
            # Ordinary source branches remain inventory candidates. Only a
            # source-proven TYPE_CHECKING sentinel above prunes a branch.
            known_branch = None
        if known_branch is not None:
            selected = node.body if known_branch else node.orelse
            return self._scan_statements(
                selected,
                environment,
                local_names,
                scope_info,
                pending,
                closure_env,
            )
        body_environment = self._refine_none_check_branch(node.test, environment, truthy=True)
        body_environment = self._refine_mapping_membership_branch(
            node.test, body_environment, truthy=True
        )
        body_environment = self._refine_passive_code_branch(
            node.test, body_environment, local_names, scope_info, truthy=True
        )
        body = self._scan_statements(
            node.body,
            body_environment,
            local_names,
            scope_info,
            pending,
            closure_env,
        )
        else_environment = self._refine_none_check_branch(node.test, environment, truthy=False)
        else_environment = self._refine_mapping_membership_branch(
            node.test, else_environment, truthy=False
        )
        else_environment = self._refine_passive_code_branch(
            node.test, else_environment, local_names, scope_info, truthy=False
        )
        otherwise = self._scan_statements(
            node.orelse,
            else_environment,
            local_names,
            scope_info,
            pending,
            closure_env,
        )
        if self._block_terminates(node.body):
            return otherwise
        if node.orelse and self._block_terminates(node.orelse):
            return body
        return self._join_environments((body, otherwise), local_names)
    if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
        initializer = self._module_group_initializers.get(id(node))
        if initializer is not None and self._apply_source_grouped_map_initializer(
            initializer, environment, scope_info
        ):
            return environment
        if isinstance(node, ast.While):
            self._expression_binding(node.test, environment, pending, scope_info)
            loop_value = preflight._DYNAMIC_UNKNOWN
        else:
            iterable = self._expression_binding(node.iter, environment, pending, scope_info)
            loop_value = self._iterable_element_binding(iterable)
        body_env = environment.copy()
        if not isinstance(node, ast.While):
            self._check_cross_scope_write(
                node.target,
                loop_value,
                body_env,
                scope_info,
                node.lineno,
            )
            self._assign_target(node.target, loop_value, body_env, pending, scope_info)
        body = self._scan_statements(
            node.body, body_env, local_names, scope_info, pending, closure_env
        )
        otherwise = self._scan_statements(
            node.orelse, environment.copy(), local_names, scope_info, pending, closure_env
        )
        return self._join_environments((environment, body, otherwise), local_names)
    if isinstance(node, (ast.With, ast.AsyncWith)):
        for item in node.items:
            context = self._expression_binding(item.context_expr, environment, pending, scope_info)
            self._reject_guarded_escape(context, item.context_expr, "a context-manager boundary")
            if item.optional_vars is not None:
                self._check_cross_scope_write(
                    item.optional_vars,
                    preflight._DYNAMIC_UNKNOWN,
                    environment,
                    scope_info,
                    node.lineno,
                )
                self._assign_target(
                    item.optional_vars, preflight._DYNAMIC_UNKNOWN, environment, pending, scope_info
                )
        return self._scan_statements(
            node.body, environment, local_names, scope_info, pending, closure_env
        )
    if isinstance(node, (ast.Try, ast.TryStar)):
        if "_eager_class_definition" in scope_info and any(
            handler.name is not None for handler in node.handlers
        ):
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: class handler name lifetimes are unresolved"
            )
        branches = [
            self._scan_statements(
                node.body, environment.copy(), local_names, scope_info, pending, closure_env
            )
        ]
        for handler in node.handlers:
            branch = environment.copy()
            if handler.type is not None:
                self._expression_binding(handler.type, environment, pending, scope_info)
            if handler.name:
                branch[handler.name] = preflight._DYNAMIC_UNKNOWN
            branches.append(
                self._scan_statements(
                    handler.body, branch, local_names, scope_info, pending, closure_env
                )
            )
        joined = self._join_environments(branches, local_names)
        if (
            isinstance(node, ast.Try)
            and not node.finalbody
            and all(
                isinstance(handler.body[-1], (ast.Raise, ast.Return)) for handler in node.handlers
            )
        ):
            # A raised source read/compile cannot reach the later code observation.
            for name, binding in branches[0].items():
                if binding.passive_native_type == "compiled_code":
                    joined[name] = binding
        joined = self._scan_statements(
            node.orelse, joined, local_names, scope_info, pending, closure_env
        )
        return self._scan_statements(
            node.finalbody, joined, local_names, scope_info, pending, closure_env
        )
    if isinstance(node, ast.Match):
        subject = self._expression_binding(node.subject, environment, pending, scope_info)
        branches = [environment.copy()]
        for case in node.cases:
            branch = environment.copy()
            self._bind_match_pattern(case.pattern, subject, branch, pending, scope_info)
            if case.guard is not None:
                self._expression_binding(case.guard, branch, pending, scope_info)
            branches.append(
                self._scan_statements(
                    case.body, branch, local_names, scope_info, pending, closure_env
                )
            )
        return self._join_environments(branches, local_names)
    if isinstance(node, ast.Assert):
        self._expression_binding(node.test, environment, pending, scope_info)
        if node.msg is not None:
            self._expression_binding(node.msg, environment, pending, scope_info)
        return environment
    if isinstance(node, ast.Return):
        if node.value is not None:
            returned = self._expression_binding(node.value, environment, pending, scope_info)
            if preflight._is_guarded_importer_binding(
                returned
            ) or preflight._dynamic_has_guarded_payload(returned):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: guarded importer value escapes through a function return"
                )
            self._invalidate_source_class_effects((returned,))
        else:
            returned = preflight._DYNAMIC_NONE
        if self._active_function_returns:
            self._active_function_returns[-1].append(returned)
        return environment
    if isinstance(node, ast.Raise):
        for expression in (
            getattr(node, "exc", None),
            getattr(node, "cause", None),
        ):
            if expression is not None:
                self._expression_binding(expression, environment, pending, scope_info)
        return environment
    if isinstance(node, ast.AugAssign):
        current = (
            self._lookup(node.target.id, environment)
            if isinstance(node.target, ast.Name)
            else self._expression_binding(node.target, environment, pending, scope_info)
        )
        value = self._expression_binding(node.value, environment, pending, scope_info)
        if isinstance(node.op, ast.BitOr) and current.kind in {"mapping", "namespace"}:
            module_owner = self._module_namespace_owner(current, scope_info)
            if current.origin_name == "sys.modules":
                module_owner = "sys.modules"
            if module_owner is not None:
                self._record_module_namespace_mapping_update(
                    module_owner,
                    value,
                    node.value,
                )
        if current.kind == "mapping" or (
            current.kind == "sequence" and current.sequence_type != "tuple"
        ):
            self._invalidate_unmodeled_source_mapping_inputs(
                (current, value),
                environment,
            )
        joined = preflight._join_dynamic_bindings((current, value))
        self._check_cross_scope_write(node.target, joined, environment, scope_info, node.lineno)
        self._assign_target(node.target, joined, environment, pending, scope_info)
        return environment
    if isinstance(node, (ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
        return environment

    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.expr):
            self._expression_binding(child, environment, pending, scope_info)
    return environment


def _pattern_names(pattern: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(pattern):
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
    return names


def _assign_match_capture(
    self: _DynamicImportSourceScanner,
    name: str,
    value: preflight._DynamicImportBinding,
    pattern: ast.AST,
    environment: dict[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
) -> None:
    target = ast.Name(id=name, ctx=ast.Store())
    line = getattr(pattern, "lineno", 1)
    self._check_cross_scope_write(target, value, environment, scope_info, line)
    self._assign_target(target, value, environment, pending, scope_info)


def _bind_match_pattern(
    self: _DynamicImportSourceScanner,
    pattern: ast.AST,
    value: preflight._DynamicImportBinding,
    environment: dict[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
) -> None:
    from tools.quality.validation import decomposition_preflight as preflight

    if isinstance(pattern, ast.MatchAs):
        if pattern.pattern is not None:
            self._bind_match_pattern(pattern.pattern, value, environment, pending, scope_info)
        if pattern.name is not None:
            self._assign_match_capture(
                pattern.name,
                value,
                pattern,
                environment,
                pending,
                scope_info,
            )
        return
    if isinstance(pattern, ast.MatchSequence):
        items = value.items if value.kind == "sequence" else None
        star_positions = [
            index
            for index, child in enumerate(pattern.patterns)
            if isinstance(child, ast.MatchStar)
        ]
        if items is not None and not star_positions and len(items) == len(pattern.patterns):
            children = tuple(zip(pattern.patterns, items, strict=True))
        elif items is not None and len(star_positions) == 1:
            star_index = star_positions[0]
            trailing_count = len(pattern.patterns) - star_index - 1
            if len(items) >= star_index + trailing_count:
                middle_stop = len(items) - trailing_count if trailing_count else len(items)
                children_list: list[tuple[ast.AST, preflight._DynamicImportBinding]] = []
                children_list.extend(
                    zip(
                        pattern.patterns[:star_index],
                        items[:star_index],
                        strict=True,
                    )
                )
                star_items = preflight._dynamic_sequence_binding(items[star_index:middle_stop])
                children_list.append(
                    (
                        pattern.patterns[star_index],
                        preflight._dynamic_join_with_guarded_origin((value,), star_items),
                    )
                )
                if trailing_count:
                    children_list.extend(
                        zip(
                            pattern.patterns[star_index + 1 :],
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
            for child_pattern, child_value in children:
                self._bind_match_pattern(
                    child_pattern,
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
                )
        elif value.guarded:
            for name in self._pattern_names(pattern):
                self._assign_match_capture(
                    name,
                    preflight._dynamic_unknown_projection(value),
                    pattern,
                    environment,
                    pending,
                    scope_info,
                )
        return
    if isinstance(pattern, ast.MatchStar) and pattern.name is not None:
        self._assign_match_capture(
            pattern.name,
            value,
            pattern,
            environment,
            pending,
            scope_info,
        )
        return
    if value.guarded:
        for name in self._pattern_names(pattern):
            self._assign_match_capture(
                name,
                preflight._dynamic_unknown_projection(value),
                pattern,
                environment,
                pending,
                scope_info,
            )


def _join_environments(
    self: _DynamicImportSourceScanner,
    environments: Sequence[Mapping[str, preflight._DynamicImportBinding]],
    local_names: set[str],
) -> dict[str, preflight._DynamicImportBinding]:
    from tools.quality.validation import decomposition_preflight as preflight

    merged = dict(environments[0]) if environments else {}
    all_names = set().union(*(environment.keys() for environment in environments))
    for name in all_names | local_names:
        values = [
            environment.get(name, self._unknown_binding(name)) for environment in environments
        ]
        merged[name] = preflight._join_dynamic_bindings(values)
    return merged


def _join_expression_paths(
    self: _DynamicImportSourceScanner,
    destination: dict[str, preflight._DynamicImportBinding],
    paths: Sequence[Mapping[str, preflight._DynamicImportBinding]],
) -> None:
    """Join expression side effects across every possible short-circuit path."""
    if not paths:
        return
    names = set().union(*(path.keys() for path in paths))
    joined = self._join_environments(paths, names)
    destination.clear()
    destination.update(joined)


def _block_terminates(statements: Sequence[ast.stmt]) -> bool:
    """Recognize direct terminal branches without interpreting general control flow."""
    from tools.quality.validation import decomposition_preflight as preflight

    if not statements:
        return False
    final = statements[-1]
    if isinstance(final, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
        return True
    return (
        isinstance(final, ast.If)
        and bool(final.orelse)
        and preflight._DynamicImportSourceScanner._block_terminates(final.body)
        and preflight._DynamicImportSourceScanner._block_terminates(final.orelse)
    )


def _scan_statements(
    self: _DynamicImportSourceScanner,
    statements: Sequence[ast.stmt],
    environment: dict[str, preflight._DynamicImportBinding],
    local_names: set[str],
    scope_info: Mapping[str, set[str]],
    pending: list[preflight._PendingDynamicImportScope],
    closure_env: Mapping[str, preflight._DynamicImportBinding],
) -> dict[str, preflight._DynamicImportBinding]:
    for statement in statements:
        environment = self._process_statement(
            statement, environment, local_names, scope_info, pending, closure_env
        )
        if scope_info is self._module_scope_info:
            self._module_environment = environment
    return environment
