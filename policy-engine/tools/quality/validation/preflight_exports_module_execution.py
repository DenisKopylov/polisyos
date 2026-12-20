"""Selected-source helpers for the decomposition preflight: track module execution and lazy export effects."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from tools.quality.validation.decomposition_preflight_scope_bindings import (
    _dynamic_scope_read_dependencies,
    _future_annotations_enabled,
)

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight


class _DynamicImportModuleExecution:
    """Track module execution and lazy export effects."""

    def _export_binding(
        self,
        module: str,
        symbol: str,
        *,
        stack: tuple[tuple[str, str], ...],
    ) -> preflight._DynamicImportBinding:
        from tools.quality.validation import decomposition_preflight as preflight

        key = (module, symbol)
        if key in stack or len(stack) >= 32:
            return preflight._DYNAMIC_AMBIGUOUS
        if module in self.environments:
            environment = self.environments[module]
        else:
            environment = self._module_environment(module, (*stack, key))
        if environment is None:
            # Namespace packages have no module file whose exports can be
            # inspected. A direct child selected from the same source root is
            # still an exact module import; do not infer arbitrary attributes.
            child_module = f"{module}.{symbol}"
            if module not in self.module_paths and self._has_module(child_module):
                return preflight._DynamicImportBinding("module", child_module)
            return preflight._DYNAMIC_AMBIGUOUS
        if symbol in environment:
            value = environment[symbol]
            if value.kind != "ambiguous":
                return value
            # A module-level PEP 562 export may be a bounded branch over a
            # literal name and a statically imported module. Resolve that narrow
            # source contract without executing the hook.
            lazy_value = self._module_getattr_export(module, symbol, stack=stack)
            return lazy_value if lazy_value is not None else value
        child_module = f"{module}.{symbol}"
        if self._has_module(child_module):
            return preflight._DynamicImportBinding("module", child_module)
        lazy_value = self._module_getattr_export(module, symbol, stack=stack)
        return lazy_value if lazy_value is not None else preflight._DYNAMIC_AMBIGUOUS

    def _module_execution_snapshot(
        self, module: str
    ) -> preflight._DynamicImportModuleExecutionSnapshot | None:
        """Return an immutable namespace snapshot after selected module-time calls."""
        from tools.quality.validation import decomposition_preflight as preflight

        if module in self._module_execution_scans_in_progress:
            return None
        if module in self._module_execution_snapshots:
            return self._module_execution_snapshots[module]

        path = self.module_paths.get(module)
        if path is None:
            self._module_execution_snapshots[module] = None
            return None
        member = (
            self.source_context.member_for_path(path) if self.source_context is not None else None
        )
        if self.source_context is not None and member is None:
            self._module_execution_snapshots[module] = None
            return None
        tree = (
            self.source_context.tree_for(member)
            if member is not None and self.source_context is not None
            else self._module_tree(module)
        )
        if tree is None:
            self._module_execution_snapshots[module] = None
            return None
        relative_path = (
            member.relative_path
            if member is not None
            else preflight._dynamic_source_label(path, repo_root=self.repo_root)
        )

        self._module_execution_scans_in_progress.add(module)
        try:
            # Replays use isolated mutable namespaces. Only immutable snapshots
            # and the recursion guard are shared across these exact source bytes.
            isolated_bindings = preflight._DynamicImportSourceBindings(
                self.source_paths,
                source_context=self.source_context,
            )
            isolated_bindings._module_execution_snapshots = self._module_execution_snapshots
            # Keep the exact selected AST snapshot, including an explicit overlay
            # used by tests or the source context, while isolating mutable bindings.
            isolated_bindings.trees = dict(self.trees)
            isolated_bindings._module_execution_scans_in_progress = (
                self._module_execution_scans_in_progress
            )
            isolated_bindings._cross_module_namespace_writes = self._cross_module_namespace_writes
            isolated_bindings._source_mapping_effects = self._source_mapping_effects
            scanner = preflight._DynamicImportSourceScanner(
                path,
                relative_path=relative_path,
                source_bindings=isolated_bindings,
                source_context=self.source_context,
            )
            scanner.scan(tree)
            snapshot = preflight._DynamicImportModuleExecutionSnapshot(
                hook=scanner._module_environment.get("__getattr__"),
                namespace=tuple(sorted(scanner._module_environment.items())),
                namespace_complete=scanner._module_namespace_complete,
                written_names=frozenset(scanner._module_namespace_written_names),
            )
        except preflight.DynamicImportCollectionError:
            snapshot = None
        finally:
            self._module_execution_scans_in_progress.remove(module)
        self._module_execution_snapshots[module] = snapshot
        return snapshot

    def _module_getattr_export(
        self,
        module: str,
        symbol: str,
        *,
        stack: tuple[tuple[str, str], ...],
    ) -> preflight._DynamicImportBinding | None:
        from tools.quality.validation import decomposition_preflight as preflight

        tree = self._module_tree(module)
        path = self.module_paths.get(module)
        if tree is None or path is None:
            return None
        future_annotations = _future_annotations_enabled(tree)

        class _ModuleGetattrBindings(ast.NodeVisitor):
            """Find the effective module hook and source-visible rebinding."""

            def __init__(self) -> None:
                self.hooks: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
                self.rebound = False
                self.namespace_aliases: set[str] = set()

            def _namespace_expression(self, node: ast.AST, aliases: set[str]) -> bool:
                if isinstance(node, ast.Name):
                    return node.id in aliases
                if not isinstance(node, ast.Call):
                    return False
                binding = self_outer._expression_binding(node.func, environment, module, stack)
                if binding.kind != "callable":
                    return False
                if binding.name == "builtins.vars":
                    # ``vars(module)`` and zero-argument ``vars()`` both expose
                    # a namespace mapping; keep the receiver opaque here and
                    # let the effect checks fail closed on a relevant write.
                    return len(node.args) <= 1 and not node.keywords
                if binding.name == "builtins.getattr":
                    return (
                        len(node.args) >= 2
                        and isinstance(node.args[1], ast.Constant)
                        and node.args[1].value == "__dict__"
                        and not node.keywords
                    )
                return (
                    binding.name in preflight._DYNAMIC_MODULE_NAMESPACE_FACTORIES
                    and not node.args
                    and not node.keywords
                )

            def _namespace_value(self, node: ast.AST) -> bool:
                """Return whether an expression carries the module namespace mapping."""
                if self._namespace_expression(node, self.namespace_aliases):
                    return True
                if isinstance(node, ast.Call):
                    return any(self._namespace_value(argument) for argument in node.args) or any(
                        self._namespace_value(keyword.value) for keyword in node.keywords
                    )
                if isinstance(node, ast.Attribute):
                    return self._namespace_value(node.value)
                return any(self._namespace_value(child) for child in ast.iter_child_nodes(node))

            def _record_namespace_assignment(self, target: ast.AST, value: ast.AST) -> None:
                direct_alias = self._namespace_expression(value, self.namespace_aliases) or (
                    isinstance(value, ast.Name) and value.id in self.namespace_aliases
                )
                if direct_alias and isinstance(target, ast.Name):
                    self.namespace_aliases.add(target.id)
                elif self._namespace_value(value):
                    # Aliasing through a container, property, or unsupported
                    # expression escapes the bounded namespace-flow grammar.
                    self.rebound = True

            @staticmethod
            def _literal_key(node: ast.AST) -> str | None:
                return (
                    node.value
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)
                    else None
                )

            def _check_namespace_target(self, target: ast.AST) -> None:
                if isinstance(target, ast.Attribute) and target.attr == "__getattr__":
                    self.rebound = True
                    return
                if isinstance(target, ast.Subscript) and self._namespace_expression(
                    target.value, self.namespace_aliases
                ):
                    key = self._literal_key(target.slice)
                    if key is None or key == "__getattr__":
                        self.rebound = True

            def _check_namespace_call(self, node: ast.Call) -> None:
                function = node.func
                if not isinstance(function, ast.Attribute) or not self._namespace_expression(
                    function.value, self.namespace_aliases
                ):
                    return
                if function.attr in {"get", "keys", "values", "items", "copy"}:
                    return
                if function.attr in {"clear", "popitem"}:
                    self.rebound = True
                    return
                if function.attr in {"setdefault", "pop"}:
                    key = self._literal_key(node.args[0]) if node.args else None
                    if key is None or key == "__getattr__":
                        self.rebound = True
                    return
                if function.attr == "update":
                    if node.keywords and any(keyword.arg is None for keyword in node.keywords):
                        self.rebound = True
                        return
                    keys: set[str] = {keyword.arg for keyword in node.keywords if keyword.arg}
                    if node.args:
                        source = node.args[0]
                        if isinstance(source, ast.Dict) and all(
                            key is not None
                            and isinstance(key, ast.Constant)
                            and isinstance(key.value, str)
                            for key in source.keys
                        ):
                            keys.update(
                                key.value for key in source.keys if isinstance(key, ast.Constant)
                            )
                        else:
                            binding = self_outer._expression_binding(
                                source, environment, module, stack
                            )
                            if (
                                binding.kind != "mapping"
                                or binding.items is None
                                or not binding.immutable
                                or any(
                                    item.kind != "string" or item.name is None
                                    for item in binding.items
                                )
                            ):
                                self.rebound = True
                                return
                            keys.update(
                                item.name for item in binding.items if item.name is not None
                            )
                    if "__getattr__" in keys:
                        self.rebound = True
                    return
                # An unknown mutating operation on a module namespace cannot
                # establish that the original hook is still installed.
                self.rebound = True

            def visit_Name(self, node: ast.Name) -> None:
                if isinstance(node.ctx, (ast.Store, ast.Del)) and node.id == "__getattr__":
                    self.rebound = True

            def visit_Import(self, node: ast.Import) -> None:
                if any(
                    (alias.asname or alias.name.split(".", 1)[0]) == "__getattr__"
                    for alias in node.names
                ):
                    self.rebound = True

            def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
                if any((alias.asname or alias.name) == "__getattr__" for alias in node.names):
                    self.rebound = True

            def visit_Assign(self, node: ast.Assign) -> None:
                for target in node.targets:
                    self._record_namespace_assignment(target, node.value)
                    self._check_namespace_target(target)
                self.generic_visit(node)

            def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
                if node.value is not None:
                    self._record_namespace_assignment(node.target, node.value)
                self._check_namespace_target(node.target)
                self.generic_visit(node)

            def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
                self._record_namespace_assignment(node.target, node.value)
                self._check_namespace_target(node.target)
                self.generic_visit(node)

            def visit_AugAssign(self, node: ast.AugAssign) -> None:
                if isinstance(node.target, ast.Name) and node.target.id in self.namespace_aliases:
                    self.rebound = True
                self._check_namespace_target(node.target)
                self.generic_visit(node)

            def visit_Delete(self, node: ast.Delete) -> None:
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in self.namespace_aliases:
                        self.namespace_aliases.remove(target.id)
                    else:
                        self._check_namespace_target(target)
                self.generic_visit(node)

            def visit_Call(self, node: ast.Call) -> None:
                self._check_namespace_call(node)
                callee = self_outer._expression_binding(node.func, environment, module, stack)
                lazy_export_contract = (
                    self_outer._lazy_export_call_contract(
                        node,
                        environment,
                        module,
                        stack,
                        callee=callee,
                    )
                    if callee.kind == "callable"
                    and callee.name == preflight._DYNAMIC_LAZY_EXPORT_RESOLVER_FQN
                    else None
                )
                passes_namespace = any(
                    self._namespace_value(argument) for argument in node.args
                ) or any(self._namespace_value(keyword.value) for keyword in node.keywords)
                if (
                    callee.kind == "callable"
                    and callee.name == preflight._DYNAMIC_LAZY_EXPORT_RESOLVER_FQN
                    and lazy_export_contract is None
                ) or (passes_namespace and lazy_export_contract is None):
                    self.rebound = True
                if callee.kind == "callable" and callee.name in {
                    "builtins.eval",
                    "builtins.exec",
                }:
                    self.rebound = True
                if callee.kind == "callable" and callee.name in {
                    "builtins.setattr",
                    "builtins.delattr",
                }:
                    key = self._literal_key(node.args[1]) if len(node.args) > 1 else None
                    if key is None or key == "__getattr__":
                        self.rebound = True
                self.generic_visit(node)

            def visit_Attribute(self, node: ast.Attribute) -> None:
                if node.attr == "__dict__":
                    namespace = self_outer._expression_binding(
                        node.value, environment, module, stack
                    )
                    if namespace.kind in {"module", "namespace", "unknown", "ambiguous"}:
                        # A module namespace reached through __dict__ is outside
                        # the local globals/locals transfer grammar.
                        self.rebound = True
                self.generic_visit(node)

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                if node.name == "__getattr__":
                    self.hooks.append(node)
                self._visit_definition_expressions(node)

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                if node.name == "__getattr__":
                    self.hooks.append(node)
                self._visit_definition_expressions(node)

            def _visit_definition_expressions(
                self, node: ast.FunctionDef | ast.AsyncFunctionDef
            ) -> None:
                for expression in (*node.decorator_list, *node.args.defaults):
                    if self._namespace_value(expression):
                        self.rebound = True
                    self.visit(expression)
                for expression in node.args.kw_defaults:
                    if expression is not None:
                        if self._namespace_value(expression):
                            self.rebound = True
                        self.visit(expression)
                if not future_annotations:
                    for argument in (
                        *node.args.posonlyargs,
                        *node.args.args,
                        *node.args.kwonlyargs,
                        *((node.args.vararg,) if node.args.vararg else ()),
                        *((node.args.kwarg,) if node.args.kwarg else ()),
                    ):
                        if argument.annotation is not None:
                            if self._namespace_value(argument.annotation):
                                self.rebound = True
                            self.visit(argument.annotation)
                    if node.returns is not None:
                        if self._namespace_value(node.returns):
                            self.rebound = True
                        self.visit(node.returns)

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                if node.name == "__getattr__":
                    self.rebound = True
                for expression in (*node.decorator_list, *node.bases, *node.keywords):
                    if self._namespace_value(expression):
                        self.rebound = True
                    self.visit(expression)

        self_outer = self
        environment = self.environments.get(module) or {}
        bindings = _ModuleGetattrBindings()
        bindings.visit(tree)

        def unresolved_module_getattr_export() -> preflight._DynamicImportBinding:
            return preflight._dynamic_unresolved_importer_binding((f"{module}.__getattr__",))

        if not bindings.hooks:
            return unresolved_module_getattr_export() if bindings.rebound else None
        if len(bindings.hooks) != 1 or bindings.rebound:
            return unresolved_module_getattr_export()
        hook = bindings.hooks[0]
        snapshot = self._module_execution_snapshot(module)
        source_label = preflight._dynamic_source_label(path, repo_root=self.repo_root)
        expected_hook_identity = f"{source_label}:{hook.lineno}:{hook.col_offset}"
        if (
            snapshot is None
            or not snapshot.namespace_complete
            or snapshot.hook is None
            or snapshot.hook.kind != "source_function"
            or snapshot.hook.origin_name != expected_hook_identity
        ):
            return unresolved_module_getattr_export()

        hook_globals = preflight._dynamic_hook_global_names(
            hook,
            future_annotations=future_annotations,
        )
        external_effects = (
            dict(self.source_context.module_namespace_effects or ())
            if self.source_context is not None
            else {}
        )
        if module in external_effects:
            changed_names = external_effects[module]
            if (
                changed_names is None
                or {"__getattr__"} & set(changed_names)
                or (hook_globals & set(changed_names))
            ):
                return unresolved_module_getattr_export()

        initial_environment = environment
        environment = dict(snapshot.namespace)
        observed_hook_globals: set[str] = set()

        def record_hook_global_reads(node: ast.AST) -> None:
            if isinstance(node, ast.Assign):
                expressions = [*node.targets, node.value]
            elif isinstance(node, ast.AnnAssign):
                expressions = [node.target]
                if node.value is not None:
                    expressions.append(node.value)
                if not future_annotations:
                    expressions.append(node.annotation)
            elif isinstance(node, ast.AugAssign):
                expressions = [node.target, node.value]
            elif isinstance(node, ast.Raise):
                expressions = [node.exc]
                if node.cause is not None:
                    expressions.append(node.cause)
            elif isinstance(node, ast.expr):
                expressions = [node]
            else:
                expressions = []

            for expression in expressions:
                expression_scope = ast.Lambda(
                    args=ast.arguments(
                        posonlyargs=[],
                        args=[],
                        vararg=None,
                        kwonlyargs=[],
                        kw_defaults=[],
                        kwarg=None,
                        defaults=[],
                    ),
                    body=expression,
                )
                reads, _, _ = _dynamic_scope_read_dependencies(
                    expression_scope,
                    future_annotations=future_annotations,
                )
                observed_hook_globals.update(hook_globals.intersection(reads))

        positional_arguments = [*hook.args.posonlyargs, *hook.args.args]
        if (
            isinstance(hook, ast.AsyncFunctionDef)
            or hook.decorator_list
            or len(positional_arguments) != 1
            or hook.args.defaults
            or hook.args.vararg is not None
            or hook.args.kwarg is not None
            or hook.args.kwonlyargs
            or any(default is not None for default in hook.args.kw_defaults)
            or getattr(hook, "type_params", ())
            or any(isinstance(node, (ast.Global, ast.Nonlocal)) for node in ast.walk(hook))
        ):
            return unresolved_module_getattr_export()
        if not future_annotations:
            annotations = [
                argument.annotation
                for argument in positional_arguments
                if argument.annotation is not None
            ]
            if hook.returns is not None:
                annotations.append(hook.returns)
            if any(
                not isinstance(annotation, (ast.Name, ast.Constant)) for annotation in annotations
            ):
                return unresolved_module_getattr_export()
        parameter = positional_arguments[0].arg
        environment = dict(environment)
        environment[parameter] = preflight._dynamic_string_binding(symbol)

        def condition_result(
            node: ast.expr,
            local_environment: Mapping[str, preflight._DynamicImportBinding],
        ) -> bool | None:
            record_hook_global_reads(node)
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                value = condition_result(node.operand, local_environment)
                return None if value is None else not value
            if isinstance(node, ast.BoolOp):
                values = [condition_result(value, local_environment) for value in node.values]
                if isinstance(node.op, ast.And):
                    if False in values:
                        return False
                    return True if all(value is True for value in values) else None
                if True in values:
                    return True
                return False if all(value is False for value in values) else None
            if not isinstance(node, ast.Compare) or len(node.ops) != 1:
                return None
            left, right = node.left, node.comparators[0]
            operation = node.ops[0]
            left_binding = self._expression_binding(left, local_environment, module, stack)
            right_binding = self._expression_binding(right, local_environment, module, stack)
            if isinstance(operation, (ast.In, ast.NotIn)):
                found: bool | None = None
                source_owned_export_map = (
                    isinstance(right, ast.Name)
                    and right.id in local_environment
                    and (
                        self._source_literal_mapping_is_current(right_binding)
                        or (
                            right_binding.kind == "mapping"
                            and not right_binding.guarded
                            and right_binding.items is not None
                            and right_binding.values is not None
                            and right_binding == dict(snapshot.namespace).get(right.id)
                            and all(
                                preflight._dynamic_binding_literal_key_value(key)[0]
                                for key in right_binding.items
                            )
                        )
                    )
                )
                if right_binding.kind == "mapping" and (
                    right_binding.immutable or source_owned_export_map
                ):
                    lookup = preflight._dynamic_mapping_lookup(
                        right_binding,
                        left_binding,
                        default=preflight._DYNAMIC_NONE,
                    )
                    if lookup.kind == "none":
                        found = False
                    elif lookup.kind not in {"unknown", "ambiguous"}:
                        found = True
                elif (
                    right_binding.kind in {"sequence", "iterable"}
                    and right_binding.items is not None
                ):
                    candidates = preflight._dynamic_binding_alternatives(left_binding)
                    if candidates is not None:
                        possible = [
                            preflight._dynamic_bindings_may_equal(candidate, item)
                            for candidate in candidates
                            for item in right_binding.items
                        ]
                        found = any(possible) if possible else False
                if found is None:
                    return None
                return not found if isinstance(operation, ast.NotIn) else found
            equal: bool | None = None
            if left_binding.kind == right_binding.kind == "none":
                equal = True
            elif (
                left_binding.kind == "none"
                and right_binding.kind
                in {"callable", "iterable", "mapping", "module", "sequence", "string", "type"}
            ) or (
                right_binding.kind == "none"
                and left_binding.kind
                in {"callable", "iterable", "mapping", "module", "sequence", "string", "type"}
            ):
                equal = False
            elif (
                left_binding.kind == right_binding.kind == "string"
                and left_binding.name is not None
                and right_binding.name is not None
            ):
                equal = left_binding.name == right_binding.name
            if equal is None:
                return None
            if isinstance(operation, (ast.Eq, ast.Is)):
                return equal
            if isinstance(operation, (ast.NotEq, ast.IsNot)):
                return not equal
            return None

        def assign_target(
            target: ast.AST,
            value: preflight._DynamicImportBinding,
            local_environment: dict[str, preflight._DynamicImportBinding],
        ) -> bool:
            if isinstance(target, ast.Name):
                local_environment[target.id] = value
                return True
            if isinstance(target, (ast.Tuple, ast.List)):
                if (
                    value.kind != "sequence"
                    or value.sequence_type != "tuple"
                    or not value.immutable
                    or value.items is None
                    or len(target.elts) != len(value.items)
                ):
                    return False
                return all(
                    assign_target(item, item_value, local_environment)
                    for item, item_value in zip(target.elts, value.items, strict=True)
                )
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Call)
                and isinstance(target.value.func, ast.Name)
                and target.value.func.id == "globals"
                and not target.value.args
                and not target.value.keywords
                and isinstance(target.slice, ast.Name)
                and target.slice.id == parameter
                and value.kind not in {"unknown", "ambiguous"}
            ):
                # PEP 562 facades commonly cache the proven export in their
                # module namespace. The exact requested export name is the
                # only admitted global write; it cannot alter the source map.
                namespace = self._expression_binding(
                    target.value.func, local_environment, module, stack
                )
                return namespace.kind == "callable" and namespace.name == "builtins.globals"
            return False

        def execute(
            statements: Sequence[ast.stmt],
            local_environment: dict[str, preflight._DynamicImportBinding],
        ) -> preflight._DynamicImportBinding | None:
            remaining = statements
            if (
                remaining
                and isinstance(remaining[0], ast.Expr)
                and isinstance(remaining[0].value, ast.Constant)
                and isinstance(remaining[0].value.value, str)
            ):
                # A function docstring has no import-binding effect. This is
                # the only expression statement admitted by the bounded hook
                # evaluator; arbitrary expressions remain unresolved.
                remaining = remaining[1:]
            for statement in remaining:
                if isinstance(statement, ast.If):
                    selected = condition_result(statement.test, local_environment)
                    if selected is None:
                        return preflight._DYNAMIC_AMBIGUOUS
                    result = execute(
                        statement.body if selected else statement.orelse,
                        local_environment,
                    )
                    if result is not None:
                        return result
                elif isinstance(statement, ast.Import):
                    for alias in statement.names:
                        bound_name = alias.asname or alias.name.split(".", 1)[0]
                        imported_module = (
                            alias.name if alias.asname else alias.name.split(".", 1)[0]
                        )
                        local_environment[bound_name] = self.import_binding(
                            imported_module,
                            None,
                            current_module=module,
                            is_package=path.name == "__init__.py",
                            stack=stack,
                        )
                elif isinstance(statement, ast.ImportFrom):
                    imported_module = ("." * statement.level) + (statement.module or "")
                    if any(alias.name == "*" for alias in statement.names):
                        return preflight._DYNAMIC_AMBIGUOUS
                    for alias in statement.names:
                        bound_name = alias.asname or alias.name
                        local_environment[bound_name] = self.import_binding(
                            imported_module,
                            alias.name,
                            current_module=module,
                            is_package=path.name == "__init__.py",
                            stack=stack,
                        )
                elif isinstance(statement, ast.Assign):
                    record_hook_global_reads(statement)
                    value = self._expression_binding(
                        statement.value, local_environment, module, stack
                    )
                    if not all(
                        assign_target(target, value, local_environment)
                        for target in statement.targets
                    ):
                        return preflight._DYNAMIC_AMBIGUOUS
                elif isinstance(statement, ast.AnnAssign):
                    record_hook_global_reads(statement)
                    if statement.value is not None:
                        value = self._expression_binding(
                            statement.value, local_environment, module, stack
                        )
                        if not assign_target(statement.target, value, local_environment):
                            return preflight._DYNAMIC_AMBIGUOUS
                elif isinstance(statement, ast.Return):
                    if statement.value is None:
                        return preflight._DYNAMIC_OTHER
                    record_hook_global_reads(statement.value)
                    if isinstance(statement.value, ast.Call):
                        callee = self._expression_binding(
                            statement.value.func, local_environment, module, stack
                        )
                        if callee.kind == "type" and callee.name == "builtins.type":
                            return unresolved_module_getattr_export()
                    return self._expression_binding(
                        statement.value, local_environment, module, stack
                    )
                elif isinstance(statement, ast.Raise):
                    record_hook_global_reads(statement)
                    if (
                        isinstance(statement.exc, ast.Call)
                        and isinstance(statement.exc.func, ast.Name)
                        and statement.exc.func.id == "AttributeError"
                    ):
                        return preflight._DYNAMIC_NONE
                    return preflight._DYNAMIC_AMBIGUOUS
                elif isinstance(statement, ast.Pass):
                    continue
                else:
                    return preflight._DYNAMIC_AMBIGUOUS
            return None

        resolved = execute(hook.body, environment)

        if (
            resolved is not None
            and resolved.kind in {"ambiguous", "unknown"}
            and any(
                (
                    environment[name].grouped_string_map is not None
                    or environment[name].kind in {"mapping", "unknown", "ambiguous"}
                )
                for name in observed_hook_globals
                if name in environment
            )
        ):
            return unresolved_module_getattr_export()
        for name in observed_hook_globals:
            before = initial_environment.get(name, preflight._DYNAMIC_UNKNOWN)
            after = environment.get(name, preflight._DYNAMIC_UNKNOWN)
            if after.mapping_allocation is not None:
                if not self._source_literal_mapping_is_current(after):
                    return unresolved_module_getattr_export()
                continue
            if (before != after or name in snapshot.written_names) and not (
                preflight._dynamic_importer_origins(after)
                or preflight._dynamic_unresolved_importer_origins(after)
                or preflight._dynamic_binding_is_proven_nonimporter(after)
                or preflight._dynamic_binding_is_same_module_namespace_refinement(before, after)
            ):
                return unresolved_module_getattr_export()
        return None if resolved is not None and resolved.kind == "none" else resolved
