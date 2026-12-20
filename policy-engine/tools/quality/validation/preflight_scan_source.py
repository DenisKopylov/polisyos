"""Collect dynamic import sites and their source-owned binding evidence."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tools.quality.validation import (
    preflight_scan_bindings,
    preflight_scan_code,
    preflight_scan_expressions,
    preflight_scan_mappings,
    preflight_scan_scopes,
    preflight_scan_statements,
)

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight


class _DynamicImportSourceScanner:
    """Collect dynamic calls with statically proven importer provenance.

    Resolves import statements, direct and chained aliases, same-origin joins, lexical
    closures, built-in reflection, and known sequence/mapping transfers. Guarded provenance
    is retained across recognized value flows; an unsupported expression or boundary that
    could carry it fails closed. Arbitrary callables supplied by callers or returned by
    unmodeled calls remain outside the static inventory guarantee.
    """

    def __init__(
        self,
        source_path: Path,
        *,
        relative_path: str | None = None,
        source_bindings: preflight._DynamicImportSourceBindings | None = None,
        source_context: preflight._DynamicImportSourceContext | None = None,
        source_function_scanners: dict[str, preflight._DynamicImportSourceScanner] | None = None,
        source_function_module_stack: list[str] | None = None,
        root_model_schema_callbacks: Mapping[ast.Call, ast.FunctionDef] | None = None,
    ) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        self._definition_effects_only = root_model_schema_callbacks is not None
        self._root_model_schema_callbacks = root_model_schema_callbacks or {}
        self.source_path = source_path
        self.repo_root = source_bindings.repo_root if source_bindings is not None else None
        if source_context is not None:
            self.repo_root = source_context.repo_root
        self.relative_path = relative_path or preflight._dynamic_source_label(
            source_path, repo_root=self.repo_root
        )
        self.entries: list[dict[str, Any]] = []
        self.sink_sites: list[preflight._DynamicImportSite] = []
        self._module_environment: dict[str, preflight._DynamicImportBinding] = {}
        self.source_context = source_context
        self.future_annotations = False
        self._type_checking_invalidated_modules: set[str] = set()
        if source_context is None or source_context.type_checking_effects is None:
            # A one-file scan has not established the shared singleton's
            # complete source-visible effects, so TYPE_CHECKING is not authority.
            self._type_checking_invalidated_modules.update(preflight._DYNAMIC_TYPE_CHECKING_MODULES)
        else:
            self._type_checking_invalidated_modules.update(
                module
                for module, source_paths in source_context.type_checking_effects
                if source_paths - {self.relative_path}
            )
        self._type_checking_namespace_unknown = False
        self._module_scope_info: Mapping[str, set[str]] = {}
        self._module_group_initializers: dict[int, preflight._DynamicGroupedMapInitializer] = {}
        self._module_group_names: set[str] = set()
        self._module_group_slots: set[int] = set()
        self._module_literal_map_allocations: set[int] = set()
        self._module_literal_export_list_declaration: int | None = None
        self._module_literal_export_list_extensions: set[int] = set()
        self._module_possible_rebindings: set[str] = set()
        self._active_function_returns: list[list[preflight._DynamicImportBinding]] = []
        self._module_function_summaries: dict[str, preflight._DynamicImportFunctionSummary] = {}
        self._active_tree_is_selected = False
        self._invalidated_function_code: set[str] = set()
        self._source_code_depth = 0
        self._source_code_opaque_effect = False
        self._active_code_builtins: preflight._DynamicImportBinding | None = None
        self._module_time_scope_proofs: dict[object, bool] = {}
        self._ordinary_importer_member_lookups: dict[int, dict[ast.Attribute, bool]] = {}
        self._active_module_function_stack: list[str] = []
        self._active_module_function_invocation_states: list[
            tuple[
                str,
                tuple[
                    tuple[tuple[str, preflight._DynamicImportBinding], ...],
                    tuple[tuple[str, preflight._DynamicImportBinding], ...],
                ],
            ]
        ] = []
        self._active_module_environment: dict[str, preflight._DynamicImportBinding] | None = None
        self._recorded_entry_ids: set[str] = set()
        self._recorded_sink_sites: set[tuple[object, str]] = set()
        self._module_execution_active = False
        self._module_namespace_complete = True
        self._module_namespace_written_names: set[str] = set()
        self._module_initializer_call_ids: set[int] = set()
        self._pending_temporal_invocations: list[
            tuple[
                ast.AST,
                dict[str, preflight._DynamicImportBinding],
                dict[str, int],
                frozenset[str],
                str,
            ]
        ] = []
        self._importer_binding_revisions: dict[str, int] = {}
        self._importer_binding_mutations: dict[str, int] = {}
        self._observed_importer_binding_names: set[str] = set()
        self.source_bindings = source_bindings
        self._source_function_scanners = (
            source_function_scanners if source_function_scanners is not None else {}
        )
        self._source_function_module_stack = (
            source_function_module_stack if source_function_module_stack is not None else []
        )
        self._source_instance_summary = False
        self._source_summary_fields: frozenset[str] | None = None
        self._source_summary_locals: frozenset[str] = frozenset()
        self._source_summary_stack: tuple[tuple[str, str], ...] = ()
        self._source_root_model_string_classes: set[str] = set()
        if source_bindings is not None and source_context is not None:
            source_bindings.invalidate_source_classes(source_context.source_class_effects or ())
        try:
            source_path.resolve().relative_to(
                preflight._selected_source_root(self.repo_root).resolve()
            )
            self.module_name: str | None = preflight.module_fqn_from_path(
                source_path, repo_root=self.repo_root
            )
        except OSError, RuntimeError, ValueError:
            self.module_name = None

    def scan_with_sites(
        self, tree: ast.Module
    ) -> tuple[list[dict[str, Any]], tuple[preflight._DynamicImportSite, ...]]:
        """Return the existing inventory plus exact source-owned importer call nodes."""
        entries = self.scan(tree)
        return entries, tuple(self.sink_sites)

    def scan(self, tree: ast.Module) -> list[dict[str, Any]]:
        member = (
            self.source_context.member_for_path(self.source_path)
            if self.source_context is not None
            else None
        )
        self._active_tree_is_selected = (
            member is not None and self.source_context.tree_for(member) is tree
        )
        if self._active_tree_is_selected and member is not None and self.source_context is not None:
            self.source_context.activate_tree(member, tree)
        try:
            return self._scan_tree(tree)
        finally:
            if (
                self._active_tree_is_selected
                and member is not None
                and self.source_context is not None
            ):
                self.source_context.deactivate_tree(member, tree)

    def _scan_tree(self, tree: ast.Module) -> list[dict[str, Any]]:
        """Scan one tree while its selected source root remains pinned."""
        from tools.quality.validation import decomposition_preflight as preflight

        self.future_annotations = preflight._future_annotations_enabled(tree)
        self._module_function_summaries.clear()
        self._module_time_scope_proofs.clear()
        self._active_module_function_stack.clear()
        self._active_module_function_invocation_states.clear()
        self._active_module_environment = None
        self._module_execution_active = False
        self._module_namespace_complete = True
        self._module_namespace_written_names.clear()
        self._module_group_initializers = (
            preflight._dynamic_grouped_map_initializers(tree, self.module_name)
            if self._active_tree_is_selected
            else {}
        )
        self._module_group_names = {
            initializer.groups for initializer in self._module_group_initializers.values()
        }
        (
            self._module_literal_export_list_declaration,
            self._module_literal_export_list_extensions,
        ) = (
            preflight._dynamic_literal_export_list_extensions(tree)
            if self._module_group_names
            else (
                None,
                set(),
            )
        )
        self._module_group_slots = {
            id(target)
            for statement in tree.body
            if isinstance(statement, ast.Assign) and len(statement.targets) == 1
            for target in statement.targets
            if isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Name)
            and target.value.id in self._module_group_names
        }
        self._module_literal_map_allocations = {
            id(statement.value)
            for statement in tree.body
            if isinstance(statement, ast.Assign | ast.AnnAssign)
            and isinstance(statement.value, ast.Dict)
        }
        self._module_initializer_call_ids = {
            id(statement.value)
            for statement in tree.body
            if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
        }
        self._pending_temporal_invocations.clear()
        self._importer_binding_revisions.clear()
        self._importer_binding_mutations.clear()
        self._observed_importer_binding_names.clear()
        locals_, _, _ = preflight._scope_local_bindings(tree.body)
        environment = {name: self._unknown_binding(name) for name in locals_}
        self._module_environment = environment
        module_scope_info: dict[str, set[str]] = {
            "globals": set(),
            "nonlocals": set(),
            "_effectful": set(),
        }
        self._module_scope_info = module_scope_info
        pending: list[preflight._PendingDynamicImportScope] = []
        self._module_execution_active = True
        try:
            environment = self._scan_statements(
                tree.body,
                environment,
                locals_,
                module_scope_info,
                pending,
                {},
            )
        finally:
            self._module_execution_active = False
        self._module_environment = environment
        self._raise_for_unproven_temporal_invocations(environment, pending)
        for deferred in pending:
            scope = deferred.node
            # Module names are globals resolved at call time, not closure cells.
            closure = environment
            if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not self._definition_effects_only or scope.decorator_list:
                    self._scan_function(scope, closure, environment)
            elif isinstance(scope, ast.ClassDef):
                self._scan_class(scope, closure, environment)
            elif isinstance(scope, ast.Lambda):
                self._scan_function(scope, closure, environment)
            elif isinstance(scope, ast.TypeAlias):
                self._scan_type_parameter_fields(scope, environment, pending)
        if self._definition_effects_only and self._invalidated_function_code:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}: source function effects escape the module definition"
            )
        return self.entries

    def _source_node_identity(self, node: ast.AST) -> preflight._DynamicSourceNodeLocator | int:
        """Return a digest-bound locator for selected nodes, else invocation identity."""
        from tools.quality.validation import decomposition_preflight as preflight

        return preflight._dynamic_source_node_identity(node, self.source_path, self.source_context)

    def _record_call(
        self,
        node: ast.Call,
        binding: preflight._DynamicImportBinding,
        argument_bindings: Sequence[preflight._DynamicImportBinding] = (),
    ) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        if binding.kind in {"source_code", "reconstructed_function", "source_closure"}:
            return
        if (
            binding.kind == "union"
            and binding.items
            and all(
                item.kind in {"source_function", "reconstructed_function", "source_closure"}
                for item in binding.items
            )
        ):
            return
        if binding.kind == "callable" and binding.name == "types.FunctionType":
            return
        if binding.kind == "callable" and binding.name in preflight.DYNAMIC_CALL_NAMES:
            resolved_call = str(binding.name)
        elif binding.kind == "callable" and binding.name in {
            "builtins.getattr",
            "builtins.globals",
            "builtins.locals",
            "builtins.vars",
            "mapping.get",
            "mapping.__getitem__",
            "mapping.keys",
            "mapping.values",
            "mapping.items",
            "mapping.pop",
            "mapping.setdefault",
            "mapping.update",
            "mapping.clear",
            "mapping.popitem",
        }:
            return
        elif binding.kind == "callable" and binding.name in {
            "builtins.eval",
            "builtins.exec",
        }:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: source-visible dynamic code execution "
                f"through {binding.name} is unresolved"
            )
        elif (
            binding.callable_result_unresolved
            or preflight._is_guarded_importer_binding(binding)
            or preflight._dynamic_has_guarded_payload(binding)
        ):
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: dynamic importer binding is ambiguous or unresolved"
            )
        else:
            return

        first_argument_binding = argument_bindings[0] if argument_bindings else None
        resolved_call, pattern, allowed_targets = preflight._call_pattern(
            node,
            call_name=resolved_call,
            first_argument_binding=first_argument_binding,
            repo_root=self.repo_root,
        )
        identity = f"{self.relative_path}:{node.lineno}:{resolved_call}:{pattern}"
        entry_id = f"dynamic-{preflight._sha(identity)}"
        if entry_id not in self._recorded_entry_ids:
            self._recorded_entry_ids.add(entry_id)
            self.entries.append(
                {
                    "id": entry_id,
                    "pattern": pattern,
                    "source_file": self.relative_path,
                    "line": node.lineno,
                    "call": resolved_call,
                    "owner": preflight._owner_for_path(
                        self.source_path, relative_path=self.relative_path
                    ),
                    "target": pattern,
                    "verifier": "tools/quality/validation/decomposition_preflight.py::validate_dynamic_imports",
                    "allowed_targets": allowed_targets,
                    "notes": preflight._dynamic_notes(self.relative_path, pattern, allowed_targets),
                }
            )
        site_identity = (self._source_node_identity(node), resolved_call)
        if site_identity not in self._recorded_sink_sites:
            self._recorded_sink_sites.add(site_identity)
            self.sink_sites.append(preflight._DynamicImportSite(node=node, call_name=resolved_call))

    def _source_class_invocation_read_names(
        self,
        node: ast.Call,
        environment: Mapping[str, preflight._DynamicImportBinding],
    ) -> set[str]:
        """Return roots read by source-known class methods invoked at this call site."""
        from tools.quality.validation import decomposition_preflight as preflight

        if self.source_bindings is None:
            return set()

        class_binding: preflight._DynamicImportBinding | None = None
        method_names: set[str]
        if isinstance(node.func, ast.Name):
            class_binding = environment.get(node.func.id)
            method_names = {"__init__", "__new__"}
        elif isinstance(node.func, ast.Attribute):
            receiver = node.func.value
            method_names = {node.func.attr, "__init__", "__new__"}
            if isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Name):
                class_binding = environment.get(receiver.func.id)
            elif isinstance(receiver, ast.Name):
                class_binding = environment.get(receiver.id)
        else:
            return set()
        if class_binding is None:
            return set()

        names: set[str] = set()
        for source_name in preflight._dynamic_source_class_origins(class_binding):
            source_module = source_name.rpartition(".")[0]
            if source_module == self.module_name:
                source_environment = environment
            else:
                source_environment = self.source_bindings._module_environment(source_module, ())
            if source_environment is None:
                continue
            definition = self.source_bindings._source_class_definition(
                source_name,
                current_module=source_module,
                current_environment=source_environment,
                stack=(),
            )
            if definition is None:
                continue
            _, class_node, _ = definition
            pending: list[ast.AST] = [
                method
                for method in class_node.body
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                and method.name in method_names
            ]
            seen: set[int] = set()
            while pending:
                scope = pending.pop()
                if id(scope) in seen:
                    continue
                seen.add(id(scope))
                source_tree = self.source_bindings._module_tree(source_module)
                source_future_annotations = (
                    preflight._future_annotations_enabled(source_tree)
                    if source_tree is not None
                    else False
                )
                reads, _, children = preflight._dynamic_scope_read_dependencies(
                    scope,
                    future_annotations=source_future_annotations,
                )
                names.update(reads)
                pending.extend(children)
        return names

    def _remember_unmodeled_temporal_invocation(
        self,
        node: ast.AST,
        environment: Mapping[str, preflight._DynamicImportBinding],
        scope_info: Mapping[str, set[str]],
        label: str,
    ) -> None:
        """Retain call-time namespace evidence for a module call the scanner cannot transfer."""
        from tools.quality.validation import decomposition_preflight as preflight

        self._source_code_opaque_effect = True
        if not (self._module_execution_active or self._active_module_function_stack):
            return
        if self._active_module_environment is not None and (
            self._active_module_function_stack or "_eager_class_definition" in scope_info
        ):
            module_environment = self._active_module_environment
        elif scope_info is self._module_scope_info:
            module_environment = environment
        else:
            # Class bodies execute during module initialization but have their own namespace.
            # Method bodies resolve importer globals in the module namespace.
            module_environment = self._module_environment
        read_names = {
            child.id
            for child in ast.walk(node)
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
        }
        if isinstance(node, ast.Call):
            read_names.update(self._source_class_invocation_read_names(node, environment))
        observed_roots: set[str] = set()
        for name in self._observed_importer_binding_names:
            binding = module_environment.get(name, self._unknown_binding(name))
            namespace_owner = self._module_namespace_owner_resolution(binding, scope_info)
            is_source_namespace = namespace_owner.kind in {"selected", "unresolved"}
            if (
                name in read_names
                or name in preflight._DYNAMIC_IMPORT_GUARDED_ROOTS
                or (
                    not is_source_namespace
                    and (
                        preflight._is_guarded_importer_binding(binding)
                        or preflight._dynamic_importer_origins(binding)
                        or preflight._dynamic_unresolved_importer_origins(binding)
                        or preflight._dynamic_temporal_callable_origins(binding)
                    )
                )
            ):
                observed_roots.add(name)
        observed_roots = frozenset(observed_roots)
        self._pending_temporal_invocations.append(
            (
                node,
                dict(module_environment),
                dict(self._importer_binding_revisions),
                observed_roots,
                label,
            )
        )

    def _deferred_scope_importer_names(
        self,
        deferred: preflight._PendingDynamicImportScope,
        final_environment: Mapping[str, preflight._DynamicImportBinding],
    ) -> frozenset[str]:
        """Resolve importer roots read by a deferred scope and known local callees."""
        from tools.quality.validation import decomposition_preflight as preflight

        relevant: set[str] = set()
        pending: list[ast.AST] = [deferred.node]
        seen: set[int] = set()
        while pending:
            scope = pending.pop()
            if id(scope) in seen:
                continue
            seen.add(id(scope))
            if len(seen) > 512:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{getattr(scope, 'lineno', 1)}: deferred source "
                    "dependency graph exceeds the bounded summary limit"
                )
            reads, calls, children = preflight._dynamic_scope_read_dependencies(scope)
            pending.extend(children)
            for name in reads:
                before = deferred.environment_at_definition.get(name, self._unknown_binding(name))
                after = final_environment.get(name, self._unknown_binding(name))
                if (
                    name in preflight._DYNAMIC_IMPORT_GUARDED_ROOTS
                    or name in self._observed_importer_binding_names
                    or preflight._is_guarded_importer_binding(before)
                    or preflight._is_guarded_importer_binding(after)
                    or preflight._dynamic_import_namespace_origins(before)
                    or preflight._dynamic_import_namespace_origins(after)
                ):
                    relevant.add(name)
            for call in calls:
                if not isinstance(call.func, ast.Name):
                    continue
                binding = final_environment.get(call.func.id)
                if binding is None:
                    binding = deferred.environment_at_definition.get(call.func.id)
                if binding is None:
                    continue
                alternatives = (
                    binding.items
                    if binding.kind == "union" and binding.items is not None
                    else (binding,)
                )
                has_source_function = any(item.kind == "source_function" for item in alternatives)
                for alternative in alternatives:
                    scanner = self
                    identity = alternative.origin_name
                    if alternative.kind in {"reconstructed_function", "source_closure"}:
                        if alternative.code_origin is None:
                            raise preflight.DynamicImportCollectionError(
                                f"{self.relative_path}:{call.lineno}: source code origin is unavailable"
                            )
                        if self.source_context is None:
                            raise preflight.DynamicImportCollectionError(
                                f"{self.relative_path}:{call.lineno}: source code context is unavailable"
                            )
                        code_node = self._code_origin_node(alternative.code_origin)
                        if code_node is None:
                            raise preflight.DynamicImportCollectionError(
                                f"{self.relative_path}:{call.lineno}: source code node could not "
                                "be resolved from its exact source identity"
                            )
                        pending.append(code_node)
                        relevant.update(self._observed_importer_binding_names)
                        relevant.update(preflight._DYNAMIC_IMPORT_GUARDED_ROOTS)
                        continue
                    if alternative.kind == "other":
                        if self.source_context is None:
                            # The binding-only API has no selected source context
                            # for cross-module summaries. Keep every importer root
                            # relevant rather than guessing the callee's effects.
                            relevant.update(self._observed_importer_binding_names)
                            relevant.update(preflight._DYNAMIC_IMPORT_GUARDED_ROOTS)
                            continue
                        if identity is None or not identity.startswith("polisyos."):
                            if has_source_function:
                                raise preflight.DynamicImportCollectionError(
                                    f"{self.relative_path}:{call.lineno}: deferred source function "
                                    "target has an opaque alternative; inventory is incomplete"
                                )
                            continue
                        if self.source_bindings is None:
                            raise preflight.DynamicImportCollectionError(
                                f"{self.relative_path}:{call.lineno}: deferred source function "
                                "target lacks selected source bindings; inventory is incomplete"
                            )
                        resolved = self.source_bindings._source_function_definition(identity)
                        if resolved is None:
                            source_module = identity.rpartition(".")[0]
                            source_environment = self.source_bindings._module_environment(
                                source_module,
                                (),
                            )
                            class_definition = (
                                self.source_bindings._source_class_identity_definition(
                                    identity,
                                    current_module=source_module,
                                    current_environment=source_environment,
                                    stack=(),
                                )
                                if source_environment is not None
                                else None
                            )
                            if class_definition is not None:
                                if self.source_bindings._source_class_has_effect(
                                    identity,
                                    current_module=source_module,
                                    current_environment=source_environment,
                                    stack=(),
                                    unknown_is_effect=True,
                                ):
                                    # Escaping the class invalidates its mutable member
                                    # summary, not its still-bound source identity. With
                                    # unknown effects every tracked importer root matters.
                                    relevant.update(self._observed_importer_binding_names)
                                    relevant.update(preflight._DYNAMIC_IMPORT_GUARDED_ROOTS)
                                    continue
                                relevant.update(
                                    self._source_class_invocation_read_names(
                                        call,
                                        {
                                            call.func.id: preflight._DynamicImportBinding(
                                                "other",
                                                origin_name=identity,
                                            )
                                        },
                                    )
                                )
                                continue
                            if has_source_function:
                                raise preflight.DynamicImportCollectionError(
                                    f"{self.relative_path}:{call.lineno}: deferred source function "
                                    "target has an opaque alternative; inventory is incomplete"
                                )
                            raise preflight.DynamicImportCollectionError(
                                f"{self.relative_path}:{call.lineno}: source-owned call target "
                                "is neither a selected function nor a selected class"
                            )
                        source_module, _source_path, _function = resolved
                        scanner = self._source_function_scanner_for(source_module, call)
                        symbol = identity.rpartition(".")[2]
                        source_binding = scanner._module_environment.get(symbol)
                        if (
                            source_binding is None
                            or source_binding.kind != "source_function"
                            or source_binding.origin_name is None
                        ):
                            raise preflight.DynamicImportCollectionError(
                                f"{self.relative_path}:{call.lineno}: selected source function "
                                "binding changed during independent module analysis"
                            )
                        identity = source_binding.origin_name
                    elif alternative.kind != "source_function":
                        if has_source_function:
                            raise preflight.DynamicImportCollectionError(
                                f"{self.relative_path}:{call.lineno}: deferred source function "
                                "target has an opaque alternative; inventory is incomplete"
                            )
                        continue
                    if identity is None:
                        raise preflight.DynamicImportCollectionError(
                            f"{self.relative_path}:{call.lineno}: deferred source function "
                            "identity is missing; inventory is incomplete"
                        )
                    summary = scanner._module_function_summaries.get(identity)
                    if summary is None:
                        raise preflight.DynamicImportCollectionError(
                            f"{self.relative_path}:{call.lineno}: deferred source function "
                            "summary is unavailable; inventory is incomplete"
                        )
                    if scanner is self:
                        function = self._summary_node(summary)
                        if function is None:
                            raise preflight.DynamicImportCollectionError(
                                f"{self.relative_path}:{call.lineno}: deferred source function "
                                "node could not be resolved from its exact source identity"
                            )
                        pending.append(function)
        return frozenset(relevant)

    def _raise_for_unproven_temporal_invocations(
        self,
        final_environment: Mapping[str, preflight._DynamicImportBinding],
        pending_scopes: Sequence[preflight._PendingDynamicImportScope],
    ) -> None:
        """Fail closed when a call crosses a change to an observed importer root."""
        from tools.quality.validation import decomposition_preflight as preflight

        for deferred in pending_scopes:
            if self._module_time_scope_proofs.get(self._source_node_identity(deferred.node)):
                continue
            mutated = [
                name
                for name in self._deferred_scope_importer_names(deferred, final_environment)
                if self._importer_binding_mutations.get(name, 0)
                > deferred.importer_binding_mutations.get(name, 0)
            ]
            if mutated:
                names = ", ".join(sorted(mutated))
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{getattr(deferred.node, 'lineno', 1)}: deferred source "
                    f"effects cross a proven importer rebind ({names}); inventory is incomplete"
                )
        for (
            node,
            call_environment,
            revisions_at_call,
            observed_roots_at_call,
            label,
        ) in self._pending_temporal_invocations:
            changed: list[str] = []
            unresolved: list[str] = []
            # The captured set already includes guarded and importer-bearing
            # roots present at invocation time, even when the call does not
            # syntactically read them. Do not add names discovered later in
            # module execution: they were not part of this call's namespace.
            for name in sorted(observed_roots_at_call):
                before = call_environment.get(name, self._unknown_binding(name))
                after = final_environment.get(name, self._unknown_binding(name))
                revision_changed = self._importer_binding_revisions.get(
                    name, 0
                ) != revisions_at_call.get(name, 0)
                if revision_changed or before != after:
                    changed.append(name)
                elif before.kind in {"unknown", "ambiguous"} and (
                    name in preflight._DYNAMIC_IMPORT_GUARDED_ROOTS
                    or name in self._observed_importer_binding_names
                ):
                    unresolved.append(name)
            if changed or unresolved:
                names = sorted(set(changed + unresolved))
                detail = ", ".join(names) if names else "an unresolved guarded importer"
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{getattr(node, 'lineno', 1)}: {label} has an "
                    f"unproven module-time dynamic-import namespace ({detail}); inventory is incomplete"
                )

    _invalidate_type_checking_modules = preflight_scan_bindings._invalidate_type_checking_modules
    _invalidate_type_checking_namespace_bindings = (
        preflight_scan_bindings._invalidate_type_checking_namespace_bindings
    )
    _type_checking_bindings = preflight_scan_bindings._type_checking_bindings
    _bind_name = preflight_scan_bindings._bind_name
    _note_importer_binding_write = preflight_scan_bindings._note_importer_binding_write
    _register_deferred_scope_effects = preflight_scan_bindings._register_deferred_scope_effects
    _unknown_binding = staticmethod(preflight_scan_bindings._unknown_binding)
    _unmodeled_operator_result = preflight_scan_bindings._unmodeled_operator_result
    _reject_guarded_escape = preflight_scan_bindings._reject_guarded_escape
    _lookup = preflight_scan_bindings._lookup
    _invalidate_source_function_code = preflight_scan_bindings._invalidate_source_function_code
    _has_current_stdlib_cache_wrapper = preflight_scan_bindings._has_current_stdlib_cache_wrapper
    _invalidate_source_class_effects = preflight_scan_bindings._invalidate_source_class_effects
    _native_utf8_builtin_is_unchanged = preflight_scan_bindings._native_utf8_builtin_is_unchanged
    _native_subclasscheck_call = preflight_scan_bindings._native_subclasscheck_call
    _assign_target = preflight_scan_bindings._assign_target
    _check_cross_scope_write = preflight_scan_bindings._check_cross_scope_write
    _import_binding = preflight_scan_bindings._import_binding
    _is_stdlib_lru_cache_declaration = preflight_scan_bindings._is_stdlib_lru_cache_declaration

    _module_registry_lookup_result = preflight_scan_mappings._module_registry_lookup_result
    _invalidate_mutable_mapping_aliases = (
        preflight_scan_mappings._invalidate_mutable_mapping_aliases
    )
    _invalidate_unmodeled_source_mapping_inputs = (
        preflight_scan_mappings._invalidate_unmodeled_source_mapping_inputs
    )
    _update_local_mapping_slot = preflight_scan_mappings._update_local_mapping_slot
    _module_namespace_owner_resolution = preflight_scan_mappings._module_namespace_owner_resolution
    _module_namespace_owner = preflight_scan_mappings._module_namespace_owner
    _module_namespace_write = preflight_scan_mappings._module_namespace_write
    _record_module_namespace_mapping_update = (
        preflight_scan_mappings._record_module_namespace_mapping_update
    )
    _record_module_registry_mutator = preflight_scan_mappings._record_module_registry_mutator
    _native_module_values_snapshot_operand = (
        preflight_scan_mappings._native_module_values_snapshot_operand
    )
    _replace_source_owned_mapping = preflight_scan_mappings._replace_source_owned_mapping
    _apply_source_grouped_map_initializer = (
        preflight_scan_mappings._apply_source_grouped_map_initializer
    )
    _apply_source_grouped_map_update = preflight_scan_mappings._apply_source_grouped_map_update
    _source_lazy_export_comprehension_value = staticmethod(
        preflight_scan_mappings._source_lazy_export_comprehension_value
    )
    _source_lazy_export_update_entries = preflight_scan_mappings._source_lazy_export_update_entries
    _apply_source_lazy_export_map_update = (
        preflight_scan_mappings._apply_source_lazy_export_map_update
    )

    _check_annotation = preflight_scan_scopes._check_annotation
    _scan_type_parameter_fields = preflight_scan_scopes._scan_type_parameter_fields
    _scan_comprehension = preflight_scan_scopes._scan_comprehension
    _filter_comprehension_values = preflight_scan_scopes._filter_comprehension_values
    _known_comprehension_condition = preflight_scan_scopes._known_comprehension_condition
    _known_comprehension_value = preflight_scan_scopes._known_comprehension_value
    _known_comprehension_binding = preflight_scan_scopes._known_comprehension_binding
    _known_string_members = staticmethod(preflight_scan_scopes._known_string_members)
    _iterable_element_binding = staticmethod(preflight_scan_scopes._iterable_element_binding)
    _refinement_expression_binding = staticmethod(
        preflight_scan_scopes._refinement_expression_binding
    )
    _refine_none_check_branch = preflight_scan_scopes._refine_none_check_branch
    _refine_passive_code_branch = preflight_scan_scopes._refine_passive_code_branch
    _is_passive_function_code = preflight_scan_scopes._is_passive_function_code
    _is_deferred_passive_scope = preflight_scan_scopes._is_deferred_passive_scope
    _passive_native_names_unchanged = preflight_scan_scopes._passive_native_names_unchanged
    _is_passive_compile_call = preflight_scan_scopes._is_passive_compile_call
    _refine_mapping_membership_branch = preflight_scan_scopes._refine_mapping_membership_branch
    _scan_function = preflight_scan_scopes._scan_function
    _scan_class = preflight_scan_scopes._scan_class

    _compares_compiled_code_tree = preflight_scan_code._compares_compiled_code_tree
    _selected_code_origin = preflight_scan_code._selected_code_origin
    _summary_node = preflight_scan_code._summary_node
    _code_origin_node = preflight_scan_code._code_origin_node
    _capture_source_code = preflight_scan_code._capture_source_code
    _construct_source_function = preflight_scan_code._construct_source_function
    _source_function_scanner_for = preflight_scan_code._source_function_scanner_for
    _source_function_call = preflight_scan_code._source_function_call
    _source_function_parameter_bindings = preflight_scan_code._source_function_parameter_bindings

    _process_statement = preflight_scan_statements._process_statement
    _pattern_names = staticmethod(preflight_scan_statements._pattern_names)
    _assign_match_capture = preflight_scan_statements._assign_match_capture
    _bind_match_pattern = preflight_scan_statements._bind_match_pattern
    _join_environments = preflight_scan_statements._join_environments
    _join_expression_paths = preflight_scan_statements._join_expression_paths
    _block_terminates = staticmethod(preflight_scan_statements._block_terminates)
    _scan_statements = preflight_scan_statements._scan_statements

    _expression_binding = preflight_scan_expressions._expression_binding
