"""Resolve selected source function bodies and summarize their calls."""

from __future__ import annotations

import ast
import inspect
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_scan_source import _DynamicImportSourceScanner


def _compares_compiled_code_tree(
    self: _DynamicImportSourceScanner,
    compiler_output: ast.expr,
    callee: preflight._DynamicImportBinding,
    environment: Mapping[str, preflight._DynamicImportBinding],
    scope_info: Mapping[str, set[str]],
) -> bool:
    """Prove the only consumed code capability is native tree equality."""
    from tools.quality.validation import decomposition_preflight as preflight

    if (
        not isinstance(compiler_output, ast.Name)
        or compiler_output.id not in scope_info.get("_passive_code_locals", ())
        or callee.kind != "source_function"
        or callee.origin_name in self._invalidated_function_code
        or self.module_name is None
        or not self._module_namespace_complete
    ):
        return False
    if self._lookup(compiler_output.id, environment) != preflight._DYNAMIC_PASSIVE_COMPILED_CODE:
        return False
    summary = self._module_function_summaries.get(callee.origin_name or "")
    definition = self._summary_node(summary)
    if (
        not isinstance(definition, ast.FunctionDef)
        or summary is None
        or summary.node_locator is None
        or definition.decorator_list
        or definition.type_params
    ):
        return False
    match definition.args:
        case ast.arguments(
            posonlyargs=[],
            args=[ast.arg(arg=parent), ast.arg(arg=target)],
            vararg=None,
            kwonlyargs=[],
            kwarg=None,
            defaults=[],
        ):
            pass
        case _:
            return False
    match definition.body:
        case [
            ast.If(
                test=ast.Compare(
                    left=ast.Name(id=left), ops=[ast.Eq()], comparators=[ast.Name(id=right)]
                ),
                body=[ast.Return(value=ast.Constant(value=True))],
                orelse=[],
            ),
            ast.Return(
                value=ast.Call(
                    func=ast.Name(id="any"),
                    args=[
                        ast.GeneratorExp(
                            elt=ast.Call(
                                func=ast.Name(id=recur),
                                args=[ast.Name(id=item), ast.Name(id=needle)],
                                keywords=[],
                            ),
                            generators=[
                                ast.comprehension(
                                    target=ast.Name(id=child),
                                    iter=ast.Attribute(value=ast.Name(id=tree), attr="co_consts"),
                                    ifs=[
                                        ast.Call(
                                            func=ast.Name(id="isinstance"),
                                            args=[ast.Name(id=checked), ast.Name(id=code_type)],
                                            keywords=[],
                                        )
                                    ],
                                    is_async=0,
                                )
                            ],
                        )
                    ],
                    keywords=[],
                )
            ),
        ] if left == tree == parent and right == needle == target and item == child == checked:
            return (
                recur == definition.name
                and not {parent, target, child}.intersection(
                    {recur, "any", "isinstance", code_type}
                )
                and len({parent, target, child}) == 3
                and self._lookup(recur, self._module_environment) == callee
                and "any" not in self._module_environment
                and "isinstance" not in self._module_environment
                and self._lookup(code_type, self._module_environment)
                == preflight._DynamicImportBinding("type", "types.CodeType")
                and self._passive_native_names_unchanged("builtins", "any", "isinstance")
                and self._passive_native_names_unchanged("types", "CodeType")
                and self._passive_native_names_unchanged(
                    self.module_name, recur, "any", "isinstance", code_type
                )
            )
    return False


def _selected_code_origin(
    self: _DynamicImportSourceScanner,
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    node: ast.AST,
    *,
    free_variables: tuple[str, ...] = (),
) -> preflight._DynamicSourceCodeOrigin:
    """Bind a plain source body to the invocation-local selected byte context."""
    from tools.quality.validation import decomposition_preflight as preflight

    member = (
        self.source_context.member_for_path(self.source_path)
        if self.source_context is not None
        else None
    )
    node_locator = (
        self.source_context.node_locator(member, function)
        if self.source_context is not None and member is not None
        else None
    )
    selected_node = (
        self.source_context.resolve_node(node_locator)
        if self.source_context is not None and node_locator is not None
        else None
    )
    if (
        member is None
        or self.module_name is None
        or not isinstance(function, ast.FunctionDef)
        or function.decorator_list
        or getattr(function, "type_params", ())
        or node_locator is None
        or not isinstance(selected_node, ast.FunctionDef)
        or any(
            isinstance(item, ast.Name) and item.id in {"__class__", "super"}
            for item in ast.walk(function)
        )
    ):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{getattr(node, 'lineno', 1)}: selected code origin is unsupported"
        )
    identity = f"{self.relative_path}:{function.lineno}:{function.col_offset}"
    return preflight._DynamicSourceCodeOrigin(
        identity,
        self.source_context.identity,
        member.content_sha256,
        self.module_name,
        self.relative_path,
        node_locator,
        free_variables,
    )


def _summary_node(
    self: _DynamicImportSourceScanner,
    summary: preflight._DynamicImportFunctionSummary | None,
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """Resolve a module function summary from its exact locator when evicted."""
    if summary is None:
        return None
    node = summary.node_without_source_context
    if node is None and summary.node_locator is not None and self.source_context is not None:
        node = self.source_context.resolve_node(summary.node_locator)
    return node if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else None


def _code_origin_node(
    self: _DynamicImportSourceScanner,
    origin: preflight._DynamicSourceCodeOrigin,
) -> ast.FunctionDef | None:
    """Resolve captured code only from its original exact source member."""
    if (
        self.source_context is None
        or origin.context_identity != self.source_context.identity
        or origin.relative_path != origin.node_locator.relative_path
        or origin.content_sha256 != origin.node_locator.content_sha256
    ):
        return None
    node = self.source_context.resolve_node(origin.node_locator)
    return node if isinstance(node, ast.FunctionDef) else None


def _capture_source_code(
    self: _DynamicImportSourceScanner,
    binding: preflight._DynamicImportBinding,
    node: ast.AST,
) -> preflight._DynamicImportBinding:
    """Freeze code at capture; subsequent function writes invalidate only later lookups."""
    from tools.quality.validation import decomposition_preflight as preflight

    alternatives = binding.items if binding.kind == "union" else (binding,)
    captures: list[preflight._DynamicImportBinding] = []
    for target in alternatives or ():
        if target.origin_name in self._invalidated_function_code:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{getattr(node, 'lineno', 1)}: source function code was mutated"
            )
        if target.kind == "source_function":
            summary = self._module_function_summaries.get(target.origin_name or "")
            summary_node = self._summary_node(summary) if summary else None
            origin = self._selected_code_origin(summary_node, node) if summary_node else None
        elif target.kind == "source_method":
            origin = target.code_origin
        else:
            origin = None
        if origin is None or origin.free_variables:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{getattr(node, 'lineno', 1)}: code capture lacks a "
                "plain selected function with no free cells"
            )
        captures.append(preflight._DynamicImportBinding("source_code", code_origin=origin))
    if not captures:
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}: code alternatives are unresolved"
        )
    return preflight._dynamic_union_binding(captures)


def _construct_source_function(
    self: _DynamicImportSourceScanner,
    node: ast.Call,
    arguments: Sequence[preflight._DynamicImportBinding],
) -> preflight._DynamicImportBinding:
    """Admit selected code with same-origin live globals and fixed native builtins."""
    from tools.quality.validation import decomposition_preflight as preflight

    if (
        len(node.args) != 2
        or node.keywords
        or len(arguments) != 2
        or any(isinstance(item, ast.Starred) for item in node.args)
    ):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: FunctionType defaults, closure or call shape unsupported"
        )
    if self._source_code_opaque_effect:
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: FunctionType construction crosses opaque source effects"
        )
    code, namespace = arguments
    if (
        namespace.kind != "mapping"
        or namespace.origin_name != "scope:globals"
        or namespace.globals_owner != self.module_name
        or self.module_name is None
        or not self._module_namespace_complete
    ):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: FunctionType requires same-origin live globals"
        )
    effects = (
        dict(self.source_context.module_namespace_effects or ()) if self.source_context else {}
    )
    if "builtins" in effects or "types" in effects or self.module_name in effects:
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: FunctionType namespace has cross-module effects"
        )
    live = self._active_module_environment or self._module_environment
    native_builtins = live.get("__builtins__")
    if native_builtins is not None and not (
        native_builtins.kind in {"module", "namespace"} and native_builtins.name == "builtins"
    ):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: FunctionType construction builtins are unsupported"
        )
    builtins = preflight._dynamic_builtin_namespace_binding()
    alternatives = code.items if code.kind == "union" else (code,)
    callables: list[preflight._DynamicImportBinding] = []
    for value in alternatives or ():
        origin = value.code_origin
        if (
            value.kind != "source_code"
            or origin is None
            or self.source_context is None
            or origin.context_identity != self.source_context.identity
            or origin.source_module != self.module_name
            or origin.relative_path != origin.node_locator.relative_path
            or origin.content_sha256 != origin.node_locator.content_sha256
            or origin.free_variables
        ):
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: FunctionType code origin is unresolved"
            )
        callables.append(
            preflight._DynamicImportBinding(
                "reconstructed_function",
                code_origin=origin,
                globals_owner=self.module_name,
                function_builtins=builtins,
            )
        )
    if not callables:
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}: FunctionType has no selected code"
        )
    return preflight._dynamic_union_binding(callables)


def _source_function_scanner_for(
    self: _DynamicImportSourceScanner,
    source_module: str,
    node: ast.Call,
) -> preflight._DynamicImportSourceScanner:
    """Get an independently scanned selected source module for one call target."""
    from tools.quality.validation import decomposition_preflight as preflight

    if source_module == self.module_name:
        return self
    if source_module in self._source_function_module_stack:
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: recursive cross-module source function "
            "analysis is unresolved"
        )
    if self.source_bindings is None or self.source_context is None:
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: source function target lacks a selected "
            "source context"
        )
    scanner = self._source_function_scanners.get(source_module)
    if scanner is not None:
        return scanner
    source_path = self.source_bindings.module_paths.get(source_module)
    member = self.source_context.member_for_path(source_path) if source_path is not None else None
    if member is None:
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: source function target is outside the "
            "selected source context"
        )
    if len(self._source_function_module_stack) >= 24:
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: cross-module source function depth exceeds "
            "the bounded summary limit"
        )
    self._source_function_module_stack.append(source_module)
    try:
        scanner = preflight._DynamicImportSourceScanner(
            member.path,
            relative_path=member.relative_path,
            source_bindings=self.source_bindings,
            source_context=self.source_context,
            source_function_scanners=self._source_function_scanners,
            source_function_module_stack=self._source_function_module_stack,
        )
        scanner.scan(self.source_context.tree_for(member))
        self._source_function_scanners[source_module] = scanner
        return scanner
    finally:
        self._source_function_module_stack.pop()


def _source_function_call(
    self: _DynamicImportSourceScanner,
    node: ast.Call,
    callee: preflight._DynamicImportBinding,
    argument_bindings: Sequence[preflight._DynamicImportBinding],
    environment: dict[str, preflight._DynamicImportBinding],
    scope_info: Mapping[str, set[str]],
    *,
    awaited: bool,
) -> preflight._DynamicImportBinding | None:
    """Join finite, selected source-function alternatives in their own namespaces."""
    from tools.quality.validation import decomposition_preflight as preflight

    selected_external = (
        bool(self._source_code_depth)
        and callee.kind == "other"
        and callee.origin_name is not None
        and self.source_bindings is not None
        and self.source_bindings._source_function_definition(callee.origin_name) is not None
    )
    alternatives = (
        callee.items
        if callee.kind == "union" and callee.items is not None
        else (callee,)
        if callee.kind in {"source_function", "reconstructed_function", "source_closure"}
        or selected_external
        else ()
    )
    function_bindings = tuple(
        binding
        for binding in alternatives
        if binding.kind in {"source_function", "reconstructed_function", "source_closure"}
        or selected_external
    )
    if not function_bindings:
        return None
    if any(binding.opaque_payload_origins for binding in (*argument_bindings, *function_bindings)):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: guarded importer value escapes through "
            "a call argument; unresolved source-object payload has no invocation summary"
        )
    source_code_call = any(
        binding.kind in {"reconstructed_function", "source_closure"}
        for binding in function_bindings
    )
    eager_class_body = (
        self._definition_effects_only and self._module_execution_active and "_class" in scope_info
    )
    if (
        scope_info is not self._module_scope_info
        and not self._active_module_function_stack
        and not source_code_call
        and not eager_class_body
    ):
        # Nominal source identity is not proof of an untransferred deferred effect.
        self._source_code_opaque_effect = True
        return None
    if not alternatives or len(alternatives) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT:
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: module-time local function target is unresolved"
        )

    pushed_module = self.module_name is not None and (
        not self._source_function_module_stack
        or self._source_function_module_stack[-1] != self.module_name
    )
    if pushed_module:
        if self.module_name in self._source_function_module_stack:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: recursive source function module "
                "analysis is unresolved"
            )
        self._source_function_module_stack.append(self.module_name)

    try:
        candidates: list[
            tuple[
                preflight._DynamicImportSourceScanner,
                str,
                preflight._DynamicImportFunctionSummary,
                preflight._DynamicImportBinding,
            ]
        ] = []
        for binding in alternatives:
            scanner = self
            identity: str | None = None
            if binding.kind in {"reconstructed_function", "source_closure"}:
                origin = binding.code_origin
                if (
                    origin is None
                    or self.source_context is None
                    or origin.context_identity != self.source_context.identity
                    or origin.source_module != self.module_name
                    or binding.globals_owner != self.module_name
                ):
                    raise preflight.DynamicImportCollectionError(
                        f"{self.relative_path}:{node.lineno}: reconstructed code context is unresolved"
                    )
                identity = origin.identity
            elif binding.kind == "source_function":
                identity = binding.origin_name
                if identity in self._invalidated_function_code:
                    raise preflight.DynamicImportCollectionError(
                        f"{self.relative_path}:{node.lineno}: source function code was mutated"
                    )
            elif (
                binding.kind == "other"
                and binding.origin_name is not None
                and binding.origin_name.startswith("polisyos.")
                and self.source_bindings is not None
            ):
                resolved = self.source_bindings._source_function_definition(binding.origin_name)
                if resolved is not None:
                    source_module, _source_path, _function = resolved
                    scanner = self._source_function_scanner_for(source_module, node)
                    symbol = binding.origin_name.rpartition(".")[2]
                    source_binding = scanner._module_environment.get(symbol)
                    if (
                        source_binding is None
                        or source_binding.kind != "source_function"
                        or source_binding.origin_name is None
                    ):
                        raise preflight.DynamicImportCollectionError(
                            f"{self.relative_path}:{node.lineno}: selected source function "
                            "binding changed during independent module analysis"
                        )
                    identity = source_binding.origin_name
            if identity is None:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: module-time local function target "
                    "is ambiguous"
                )
            summary = (
                preflight._DynamicImportFunctionSummary(
                    defaults={},
                    node_locator=binding.code_origin.node_locator,
                )
                if binding.kind in {"reconstructed_function", "source_closure"}
                and binding.code_origin is not None
                else scanner._module_function_summaries.get(identity)
            )
            if summary is None:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: selected source function summary "
                    "is unavailable"
                )
            candidates.append((scanner, identity, summary, binding))

        scanners = tuple(dict.fromkeys(candidate[0] for candidate in candidates))
        base_environments: dict[
            preflight._DynamicImportSourceScanner, dict[str, preflight._DynamicImportBinding]
        ] = {}
        for scanner in scanners:
            module_environment = (
                (
                    self._active_module_environment or self._module_environment
                    if source_code_call or eager_class_body
                    else self._active_module_environment or environment
                )
                if scanner is self
                else scanner._module_environment
            )
            if module_environment is None:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: source module namespace snapshot "
                    "is unavailable"
                )
            base_environments[scanner] = module_environment

        branch_states: dict[
            preflight._DynamicImportSourceScanner, list[dict[str, preflight._DynamicImportBinding]]
        ] = {scanner: [] for scanner in scanners}
        branch_returns: list[preflight._DynamicImportBinding] = []
        valid_return = False
        for scanner, identity, summary, binding in candidates:
            for other_scanner in scanners:
                if other_scanner is not scanner:
                    branch_states[other_scanner].append(dict(base_environments[other_scanner]))
            base_environment = base_environments[scanner]
            branch_environment = dict(base_environment)
            previous_active_environment = scanner._active_module_environment
            previous_builtins = scanner._active_code_builtins
            previous_code_depth = scanner._source_code_depth
            # A selected helper in another module still executes on the protected path.
            scanner._source_code_depth = max(previous_code_depth, self._source_code_depth)
            if binding.kind in {"reconstructed_function", "source_closure"}:
                if scanner._source_code_opaque_effect:
                    raise preflight.DynamicImportCollectionError(
                        f"{self.relative_path}:{node.lineno}: reconstructed invocation crosses opaque source effects"
                    )
                if not scanner._module_namespace_complete:
                    raise preflight.DynamicImportCollectionError(
                        f"{self.relative_path}:{node.lineno}: reconstructed globals have opaque writes"
                    )
                scanner._source_code_depth += 1
                scanner._active_code_builtins = binding.function_builtins
            scanner._active_module_environment = branch_environment
            function = scanner._summary_node(summary)
            if function is None:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: selected source function node "
                    "could not be resolved from its exact source identity"
                )
            branch_result = preflight._DYNAMIC_OTHER
            branch_invoked = False
            pushed_target_module = scanner is not self and scanner.module_name is not None
            try:
                if pushed_target_module:
                    if scanner.module_name in self._source_function_module_stack:
                        raise preflight.DynamicImportCollectionError(
                            f"{self.relative_path}:{node.lineno}: recursive cross-module "
                            "source function analysis is unresolved"
                        )
                    self._source_function_module_stack.append(scanner.module_name)
                if isinstance(function, ast.AsyncFunctionDef):
                    if awaited:
                        raise preflight.DynamicImportCollectionError(
                            f"{self.relative_path}:{node.lineno}: awaited source async "
                            "function timing is unresolved"
                        )
                elif function.decorator_list:
                    raise preflight.DynamicImportCollectionError(
                        f"{self.relative_path}:{node.lineno}: decorated source function call "
                        "timing is unresolved"
                    )
                else:
                    parameter_bindings = scanner._source_function_parameter_bindings(
                        function,
                        node,
                        argument_bindings,
                        summary.defaults,
                    )
                    if parameter_bindings is None:
                        if scanner._source_code_depth:
                            raise preflight.DynamicImportCollectionError(
                                f"{self.relative_path}:{node.lineno}: reconstructed arguments do not bind"
                            )
                        scanner._module_time_scope_proofs[
                            scanner._source_node_identity(function)
                        ] = False
                    else:
                        invocation_state = (
                            tuple(sorted(parameter_bindings.items())),
                            tuple(sorted(branch_environment.items())),
                        )
                        repeated_invocation = any(
                            active_identity == identity and active_state == invocation_state
                            for active_identity, active_state in scanner._active_module_function_invocation_states
                        )
                        if repeated_invocation and scanner._source_code_depth:
                            raise preflight.DynamicImportCollectionError(
                                f"{self.relative_path}:{node.lineno}: reconstructed recursion is unresolved"
                            )
                        if repeated_invocation:
                            # The active body already covers this same abstract
                            # module-time state. Close the recursive return without
                            # discarding importer provenance carried by its inputs.
                            branch_result = preflight._dynamic_join_with_guarded_origin(
                                tuple(parameter_bindings.values()),
                                preflight._DYNAMIC_UNKNOWN,
                            )
                            branch_invoked = True
                        else:
                            if len(scanner._active_module_function_stack) >= 24:
                                raise preflight.DynamicImportCollectionError(
                                    f"{self.relative_path}:{node.lineno}: module-time function "
                                    "call depth exceeds the bounded summary limit"
                                )
                            returned: list[preflight._DynamicImportBinding] = []
                            lookups: dict[ast.Attribute, bool] | None = (
                                None if scanner._source_code_depth else {}
                            )
                            scanner._active_module_function_stack.append(identity)
                            scanner._active_module_function_invocation_states.append(
                                (identity, invocation_state)
                            )
                            try:
                                scanner._scan_function(
                                    function,
                                    dict(
                                        zip(
                                            binding.closure_names,
                                            binding.source_arguments or (),
                                            strict=True,
                                        )
                                    )
                                    if binding.kind == "source_closure"
                                    else {},
                                    branch_environment,
                                    return_bindings=returned,
                                    parameter_bindings=parameter_bindings,
                                    importer_member_lookups=lookups,
                                )
                                implicit = (
                                    preflight._dynamic_function_has_unmodeled_implicit_dispatch(
                                        function, lookups
                                    )
                                )
                                if implicit and scanner._source_code_depth:
                                    raise preflight.DynamicImportCollectionError(
                                        f"{self.relative_path}:{node.lineno}: reconstructed source body "
                                        "has opaque implicit dispatch"
                                    )
                                scope = scanner._source_node_identity(function)
                                # Every transferred invocation must support the scope proof.
                                scanner._module_time_scope_proofs[scope] = (
                                    not implicit
                                    and scanner._module_time_scope_proofs.get(scope, True)
                                )
                            finally:
                                scanner._active_module_function_invocation_states.pop()
                                scanner._active_module_function_stack.pop()
                            branch_result = preflight._join_dynamic_bindings(
                                returned or (preflight._DYNAMIC_NONE,)
                            )
                            branch_invoked = True
            finally:
                scanner._active_module_environment = previous_active_environment
                scanner._active_code_builtins = previous_builtins
                scanner._source_code_depth = previous_code_depth
                if pushed_target_module:
                    if self._source_function_module_stack[-1] != scanner.module_name:
                        raise preflight.DynamicImportCollectionError(
                            f"{self.relative_path}:{node.lineno}: source module execution "
                            "scope was not balanced"
                        )
                    self._source_function_module_stack.pop()
            branch_states[scanner].append(
                branch_environment if branch_invoked else dict(base_environment)
            )
            if branch_invoked:
                branch_returns.append(branch_result)
                valid_return = True

        for scanner, states in branch_states.items():
            if not states:
                continue
            joined = scanner._join_environments(
                states,
                set().union(*(state.keys() for state in states)),
            )
            target_environment = base_environments[scanner]
            target_environment.clear()
            target_environment.update(joined)

        if not valid_return:
            return preflight._DYNAMIC_OTHER
        return preflight._join_dynamic_bindings(branch_returns)
    finally:
        if pushed_module:
            self._source_function_module_stack.pop()


def _source_function_parameter_bindings(
    self: _DynamicImportSourceScanner,
    function: ast.FunctionDef,
    call_node: ast.Call,
    argument_bindings: Sequence[preflight._DynamicImportBinding],
    defaults: Mapping[str, preflight._DynamicImportBinding],
) -> dict[str, preflight._DynamicImportBinding] | None:
    """Bind source-known Python call shapes without executing user code."""
    from tools.quality.validation import decomposition_preflight as preflight

    if len(argument_bindings) != len(call_node.args) + len(call_node.keywords):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{call_node.lineno}: local function arguments are not source-bound"
        )

    positional: list[preflight._DynamicImportBinding] = []
    keyword_values: dict[str, preflight._DynamicImportBinding] = {}
    offset = 0
    for argument in call_node.args:
        value = argument_bindings[offset]
        offset += 1
        if not isinstance(argument, ast.Starred):
            positional.append(value)
            continue
        if value.kind in {"sequence", "iterable"} and value.items is not None:
            if value.kind == "iterable" and len(value.items) > 1:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{call_node.lineno}: starred local function argument order is unresolved"
                )
            if len(positional) + len(value.items) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{call_node.lineno}: starred local function argument exceeds the bounded source limit"
                )
            positional.extend(value.items)
            continue
        if value.kind == "string" and value.name is not None:
            if len(positional) + len(value.name) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{call_node.lineno}: starred string argument exceeds the bounded source limit"
                )
            positional.extend(
                preflight._dynamic_string_binding(character) for character in value.name
            )
            continue
        if value.kind == "mapping" and value.items is not None and value.origin_name is None:
            expanded_keys: list[preflight._DynamicImportBinding] = []
            seen_keys: set[object] = set()
            for key in value.items:
                key_known, key_value = preflight._dynamic_binding_literal_key_value(key)
                if not key_known:
                    raise preflight.DynamicImportCollectionError(
                        f"{self.relative_path}:{call_node.lineno}: starred mapping key is not source-known"
                    )
                if key_value in seen_keys:
                    continue
                seen_keys.add(key_value)
                expanded_keys.append(key)
            if len(positional) + len(expanded_keys) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{call_node.lineno}: starred mapping argument exceeds the bounded source limit"
                )
            positional.extend(expanded_keys)
            continue
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{call_node.lineno}: starred local function argument is not a source-bounded ordered iterable"
        )

    for keyword in call_node.keywords:
        value = argument_bindings[offset]
        offset += 1
        if keyword.arg is not None:
            name = keyword.arg
            if name in keyword_values:
                return None
            keyword_values[name] = value
            continue
        if value.kind not in {"mapping", "namespace"} or (
            value.items is None or value.values is None
        ):
            if value.kind in {"sequence", "iterable", "string", "none", "boolean"}:
                return None
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{call_node.lineno}: expanded local function keyword mapping is unresolved"
            )
        if len(value.items) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{call_node.lineno}: expanded local function keyword mapping exceeds the bounded source limit"
            )
        if len(value.items) != len(value.values):
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{call_node.lineno}: expanded local function keyword mapping has inconsistent source shape"
            )
        expanded_keywords: dict[str, preflight._DynamicImportBinding] = {}
        for key, item in zip(value.items, value.values, strict=True):
            key_known, key_value = preflight._dynamic_binding_literal_key_value(key)
            if not key_known:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{call_node.lineno}: expanded local function keyword name is not source-known"
                )
            if not isinstance(key_value, str):
                return None
            expanded_keywords[key_value] = item
        if set(keyword_values).intersection(expanded_keywords):
            return None
        keyword_values.update(expanded_keywords)

    parameters: list[inspect.Parameter] = []
    for argument in function.args.posonlyargs:
        default = defaults.get(argument.arg, inspect.Parameter.empty)
        parameters.append(
            inspect.Parameter(
                argument.arg,
                inspect.Parameter.POSITIONAL_ONLY,
                default=default,
            )
        )
    for argument in function.args.args:
        default = defaults.get(argument.arg, inspect.Parameter.empty)
        parameters.append(
            inspect.Parameter(
                argument.arg,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=default,
            )
        )
    if function.args.vararg is not None:
        argument = function.args.vararg
        parameters.append(inspect.Parameter(argument.arg, inspect.Parameter.VAR_POSITIONAL))
    for argument in function.args.kwonlyargs:
        default = defaults.get(argument.arg, inspect.Parameter.empty)
        parameters.append(
            inspect.Parameter(
                argument.arg,
                inspect.Parameter.KEYWORD_ONLY,
                default=default,
            )
        )
    if function.args.kwarg is not None:
        argument = function.args.kwarg
        parameters.append(inspect.Parameter(argument.arg, inspect.Parameter.VAR_KEYWORD))

    try:
        signature = inspect.Signature(parameters)
        bound = signature.bind(*positional, **keyword_values)
    except (TypeError, ValueError):
        # Invalid call shapes do not execute the function body.
        return None
    bound.apply_defaults()

    result: dict[str, preflight._DynamicImportBinding] = {}
    for parameter in parameters:
        name = parameter.name
        value = bound.arguments[name]
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            result[name] = preflight._dynamic_sequence_binding(
                value,
                sequence_type="tuple",
            )
        elif parameter.kind is inspect.Parameter.VAR_KEYWORD:
            keys = tuple(preflight._dynamic_string_binding(key) for key in value)
            result[name] = preflight._dynamic_mapping_binding(keys, tuple(value.values()))
        else:
            if not isinstance(value, preflight._DynamicImportBinding):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{call_node.lineno}: bound local function parameter is not a source binding"
                )
            result[name] = value
    return result
