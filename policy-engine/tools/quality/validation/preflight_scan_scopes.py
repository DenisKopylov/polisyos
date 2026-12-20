"""Analyze nested scopes and deferred or conditional expression bindings."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_scan_source import _DynamicImportSourceScanner


def _check_annotation(
    self: _DynamicImportSourceScanner,
    node: ast.expr,
    environment: dict[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
    boundary: str,
) -> None:
    """Keep deferred annotation names from acting like runtime value escapes.

    The expression is still analyzed for importer calls a later annotation resolver
    could evaluate, while guarded names are rejected only when the definition evaluates
    the annotation immediately.
    """
    binding = self._expression_binding(node, environment, pending, scope_info)
    if not self.future_annotations:
        self._reject_guarded_escape(binding, node, boundary)


def _scan_type_parameter_fields(
    self: _DynamicImportSourceScanner,
    owner: ast.AST,
    environment: Mapping[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
) -> None:
    """Scan every expression-bearing AST field in a PEP 695 type-parameter scope."""
    from tools.quality.validation import decomposition_preflight as preflight

    owner_fields = dict(ast.iter_fields(owner))
    if "type_params" not in owner_fields:
        return
    parameters = owner_fields["type_params"]
    if not isinstance(parameters, (list, tuple)):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{getattr(owner, 'lineno', 1)}: unsupported type parameter collection"
        )
    parameter_types = tuple(
        node_type
        for node_type in (
            getattr(ast, "TypeVar", None),
            getattr(ast, "ParamSpec", None),
            getattr(ast, "TypeVarTuple", None),
        )
        if isinstance(node_type, type)
    )
    parameters = tuple(parameters)
    parameter_names: list[str] = []
    for parameter in parameters:
        if not isinstance(parameter, parameter_types):
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{getattr(owner, 'lineno', 1)}: unsupported type parameter AST carrier {type(parameter).__name__}"
            )
        name = getattr(parameter, "name", None)
        if not isinstance(name, str) or not name:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{getattr(owner, 'lineno', 1)}: unsupported type parameter name"
            )
        parameter_names.append(name)

    annotation_environment = dict(environment)
    for name in parameter_names:
        # PEP 695 names shadow same-spelled outer bindings in annotation scopes.
        annotation_environment[name] = preflight._DYNAMIC_OTHER

    inert_ast_markers = (
        ast.expr_context,
        ast.operator,
        ast.unaryop,
        ast.boolop,
        ast.cmpop,
    )

    def expression_roots(value: object) -> list[ast.expr]:
        roots: list[ast.expr] = []
        stack = [value]
        while stack:
            current = stack.pop()
            if isinstance(current, ast.expr):
                roots.append(current)
                continue
            if isinstance(current, (list, tuple)):
                stack.extend(reversed(current))
                continue
            if not isinstance(current, ast.AST):
                # Names, flags, and other scalar fields are syntax metadata.
                continue
            if isinstance(current, inert_ast_markers):
                continue
            if isinstance(current, (ast.stmt, ast.pattern, ast.mod)):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{getattr(owner, 'lineno', 1)}: unsupported executable AST carrier in type parameter"
                )
            children = [child for _, child in ast.iter_fields(current)]
            if not children:
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{getattr(owner, 'lineno', 1)}: unsupported type parameter AST carrier {type(current).__name__}"
                )
            stack.extend(reversed(children))
        return roots

    for parameter in parameters:
        # Field discovery is intentionally generic: new expression-bearing PEP 695
        # fields flow through the same transfer domain without another spelling list.
        for _, value in ast.iter_fields(parameter):
            for expression in expression_roots(value):
                binding = self._expression_binding(
                    expression,
                    annotation_environment,
                    pending,
                    {},
                )
                self._reject_guarded_escape(
                    binding,
                    expression,
                    "a type parameter bound, constraint, or default",
                )


def _scan_comprehension(
    self: _DynamicImportSourceScanner,
    node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp,
    environment: dict[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    generators = node.generators
    if not generators:
        return preflight._DYNAMIC_OTHER
    # Python evaluates the first iterable in the containing scope.
    first_iterable = self._expression_binding(generators[0].iter, environment, pending, scope_info)
    local_env = environment.copy()
    comp_outer = environment
    for index, generator in enumerate(generators):
        iterable = (
            first_iterable
            if index == 0
            else self._expression_binding(generator.iter, local_env, pending, scope_info)
        )
        self._assign_target(
            generator.target,
            self._iterable_element_binding(iterable),
            local_env,
            pending,
            scope_info,
            comprehension_target=True,
        )
        for condition in generator.ifs:
            self._expression_binding(
                condition,
                local_env,
                pending,
                scope_info,
                comprehension_outer=comp_outer,
            )
            iterable = self._filter_comprehension_values(
                iterable,
                generator.target,
                condition,
                local_env,
                pending,
                scope_info,
            )
            self._assign_target(
                generator.target,
                self._iterable_element_binding(iterable),
                local_env,
                pending,
                scope_info,
                comprehension_target=True,
            )
    if isinstance(node, ast.DictComp):
        key = self._expression_binding(
            node.key,
            local_env,
            pending,
            scope_info,
            comprehension_outer=comp_outer,
        )
        value = self._expression_binding(
            node.value,
            local_env,
            pending,
            scope_info,
            comprehension_outer=comp_outer,
        )
        return preflight._dynamic_mapping_binding(
            None,
            None,
            guarded=key.guarded
            or key.kind == "ambiguous"
            or value.guarded
            or value.kind == "ambiguous",
            erased_members=(key, value),
        )
    else:
        element = self._expression_binding(
            node.elt,
            local_env,
            pending,
            scope_info,
            comprehension_outer=comp_outer,
        )
        return preflight._dynamic_sequence_binding(
            None,
            kind="iterable" if isinstance(node, ast.SetComp) else "sequence",
            guarded=element.guarded or element.kind == "ambiguous",
            erased_members=(element,),
            sequence_type="list" if isinstance(node, ast.ListComp) else None,
        )


def _filter_comprehension_values(
    self: _DynamicImportSourceScanner,
    iterable: preflight._DynamicImportBinding,
    target: ast.AST,
    condition: ast.expr,
    environment: dict[str, preflight._DynamicImportBinding],
    pending: list[preflight._PendingDynamicImportScope],
    scope_info: Mapping[str, set[str]],
) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    if iterable.kind not in {"mapping", "sequence", "iterable"} or iterable.items is None:
        return iterable
    if len(iterable.items) > preflight._DYNAMIC_COMPREHENSION_VALUE_LIMIT:
        return iterable
    retained: list[preflight._DynamicImportBinding] = []
    for candidate in iterable.items:
        candidate_environment = environment.copy()
        self._assign_target(
            target,
            candidate,
            candidate_environment,
            pending,
            scope_info,
            comprehension_target=True,
        )
        if self._known_comprehension_condition(condition, candidate_environment) is not False:
            retained.append(candidate)
    return preflight._dynamic_sequence_binding(retained, kind="iterable")


def _known_comprehension_condition(
    self: _DynamicImportSourceScanner,
    node: ast.expr,
    environment: Mapping[str, preflight._DynamicImportBinding],
) -> bool | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.Name):
        binding = environment.get(node.id)
        if binding is not None and binding.kind == "boolean":
            return binding.boolean
        return None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        value = self._known_comprehension_condition(node.operand, environment)
        return None if value is None else not value
    if isinstance(node, ast.BoolOp):
        values = [self._known_comprehension_condition(value, environment) for value in node.values]
        if isinstance(node.op, ast.And):
            if False in values:
                return False
            return True if all(value is True for value in values) else None
        if True in values:
            return True
        return False if all(value is False for value in values) else None
    if isinstance(node, ast.Compare) and len(node.ops) == len(node.comparators) == 1:
        left_binding = self._known_comprehension_binding(node.left, environment)
        right_binding = self._known_comprehension_binding(node.comparators[0], environment)
        operation = node.ops[0]
        if isinstance(operation, ast.In | ast.NotIn):
            members = self._known_string_members(right_binding)
            if members is None or left_binding.kind != "string" or left_binding.name is None:
                return None
            found = left_binding.name in members
            return not found if isinstance(operation, ast.NotIn) else found
        left = self._known_comprehension_value(node.left, environment)
        right = self._known_comprehension_value(node.comparators[0], environment)
        if (
            isinstance(operation, ast.Eq | ast.NotEq)
            and left is not None
            and right is not None
            and type(left) is type(right)
        ):
            found = left == right
            return not found if isinstance(operation, ast.NotEq) else found
        return None
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "startswith"
        and len(node.args) == 1
        and not node.keywords
    ):
        receiver = self._known_comprehension_value(node.func.value, environment)
        prefix = self._known_comprehension_value(node.args[0], environment)
        if isinstance(receiver, str) and isinstance(prefix, str):
            return receiver.startswith(prefix)
        return None
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name | ast.Attribute)
        and len(node.args) == 2
        and not node.keywords
    ):
        predicate = self._expression_binding(
            node.func,
            dict(environment),
            [],
            {},
        )
        if (
            predicate.kind == "callable"
            and predicate.name == "builtins.isinstance"
            and isinstance(node.args[1], ast.Name)
        ):
            tested_type = self._lookup(node.args[1].id, environment)
            candidate = self._known_comprehension_binding(node.args[0], environment)
            if tested_type.kind == "type" and tested_type.name == "builtins.type":
                if candidate.kind in {
                    "callable",
                    "iterable",
                    "mapping",
                    "module",
                    "namespace",
                    "sequence",
                    "string",
                }:
                    return False
                if candidate.kind == "type":
                    return True
        return None
    return None


def _known_comprehension_value(
    self: _DynamicImportSourceScanner,
    node: ast.expr,
    environment: Mapping[str, preflight._DynamicImportBinding],
) -> str | bool | None:
    binding = self._known_comprehension_binding(node, environment)
    if binding.kind == "string":
        return binding.name
    if binding.kind == "boolean":
        return binding.boolean
    return None


def _known_comprehension_binding(
    self: _DynamicImportSourceScanner,
    node: ast.expr,
    environment: Mapping[str, preflight._DynamicImportBinding],
) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return preflight._dynamic_string_binding(node.value)
        if isinstance(node.value, bool):
            return preflight._DynamicImportBinding("boolean", boolean=node.value)
        return preflight._DYNAMIC_OTHER
    if isinstance(node, ast.Name):
        return environment.get(node.id, self._lookup(node.id, {}))
    return preflight._DYNAMIC_UNKNOWN


def _known_string_members(binding: preflight._DynamicImportBinding) -> frozenset[str] | None:
    if binding.kind in {"mapping", "sequence", "iterable"}:
        items = binding.items
    else:
        return None
    if items is None or any(item.kind != "string" or item.name is None for item in items):
        return None
    return frozenset(str(item.name) for item in items)


def _iterable_element_binding(
    binding: preflight._DynamicImportBinding,
) -> preflight._DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    if binding.element is not None:
        return preflight._dynamic_join_with_guarded_origin((binding,), binding.element)
    if binding.kind in {"sequence", "iterable", "mapping"}:
        if binding.items is not None:
            result = preflight._join_dynamic_bindings(binding.items)
            return preflight._dynamic_join_with_guarded_origin(
                (binding,),
                result,
                trusted_result=binding.kind == "mapping",
            )
        return preflight._dynamic_join_with_guarded_origin((binding,), preflight._DYNAMIC_UNKNOWN)
    return preflight._dynamic_join_with_guarded_origin((binding,), preflight._DYNAMIC_UNKNOWN)


def _refinement_expression_binding(
    node: ast.AST,
    environment: Mapping[str, preflight._DynamicImportBinding],
) -> preflight._DynamicImportBinding | None:
    """Evaluate only side-effect-free expressions used by finite-map guards."""
    from tools.quality.validation import decomposition_preflight as preflight

    if isinstance(node, ast.Name):
        return environment.get(node.id, preflight._DYNAMIC_UNKNOWN)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return preflight._dynamic_string_binding(node.value)
    if isinstance(node, ast.Tuple):
        items = tuple(
            preflight._DynamicImportSourceScanner._refinement_expression_binding(item, environment)
            for item in node.elts
        )
        if any(item is None for item in items):
            return None
        return preflight._dynamic_sequence_binding(
            tuple(item for item in items if item is not None),
            component_names=tuple(
                item.id if isinstance(item, ast.Name) else None for item in node.elts
            ),
        )
    return None


def _refine_none_check_branch(
    self: _DynamicImportSourceScanner,
    test: ast.expr,
    environment: Mapping[str, preflight._DynamicImportBinding],
    *,
    truthy: bool,
) -> dict[str, preflight._DynamicImportBinding]:
    from tools.quality.validation import decomposition_preflight as preflight

    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return self._refine_none_check_branch(test.operand, environment, truthy=not truthy)
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == len(test.comparators) == 1
        and isinstance(test.ops[0], (ast.Is, ast.IsNot, ast.Eq, ast.NotEq))
    ):
        return dict(environment)
    left, right = test.left, test.comparators[0]
    if isinstance(left, ast.Constant) and left.value is None and isinstance(right, ast.Name):
        name = right.id
    elif isinstance(right, ast.Constant) and right.value is None and isinstance(left, ast.Name):
        name = left.id
    else:
        return dict(environment)
    is_none_branch = truthy if isinstance(test.ops[0], (ast.Is, ast.Eq)) else not truthy
    alternatives = preflight._dynamic_binding_alternatives(
        environment.get(name, preflight._DYNAMIC_UNKNOWN)
    )
    if alternatives is None:
        return dict(environment)
    selected = tuple(item for item in alternatives if (item.kind == "none") is is_none_branch)
    if not selected:
        return dict(environment)
    refined = dict(environment)
    refined[name] = preflight._dynamic_union_binding(selected)
    return refined


def _refine_passive_code_branch(
    self: _DynamicImportSourceScanner,
    test: ast.expr,
    environment: dict[str, preflight._DynamicImportBinding],
    local_names: set[str],
    scope_info: Mapping[str, set[str]],
    *,
    truthy: bool,
) -> dict[str, preflight._DynamicImportBinding]:
    """Retain exact native function and compiler text facts on reached local branches."""
    from tools.quality.validation import decomposition_preflight as preflight

    if not self._is_deferred_passive_scope():
        return environment
    match test:
        case ast.Compare(
            left=ast.Call(func=ast.Name(id=type_name), args=[ast.Name(id=name)], keywords=[]),
            ops=[(ast.Is() | ast.IsNot()) as relation],
            comparators=[ast.Name(id=expected_name)],
        ):
            candidate = self._lookup(name, environment)
            expected = self._lookup(expected_name, environment)
            if (
                truthy == isinstance(relation, ast.Is)
                and name in local_names
                and not preflight._is_guarded_importer_binding(candidate)
                and not preflight._dynamic_has_guarded_payload(candidate)
                and self._lookup(type_name, environment)
                == preflight._dynamic_builtin_binding("type")
                and self._passive_native_names_unchanged("builtins", "type")
                and self.module_name is not None
                and self._passive_native_names_unchanged(self.module_name, type_name, expected_name)
            ):
                passive_locals = scope_info.get("_passive_code_locals")
                if passive_locals is None:
                    return environment
                if (
                    expected == preflight._dynamic_builtin_binding("str")
                    and name in passive_locals
                    and self._passive_native_names_unchanged("builtins", "str")
                ):
                    environment[name] = replace(candidate, passive_native_type="text")
                elif (
                    expected.kind == "callable"
                    and expected.name == "types.FunctionType"
                    and not expected.guarded
                    and candidate.kind in {"unknown", "other"}
                    and self._passive_native_names_unchanged("types", "FunctionType")
                ):
                    identity = next(iter(scope_info.get("_source_definition", ())), "")
                    summary = self._module_function_summaries.get(identity)
                    definition = self._summary_node(summary)
                    if (
                        not isinstance(definition, ast.FunctionDef)
                        or summary is None
                        or summary.node_locator is None
                    ):
                        return environment
                    _, nonlocal_writes = preflight._dynamic_scope_cross_writes(definition)
                    if name not in nonlocal_writes:
                        passive_locals.update(local_names - nonlocal_writes)
                        environment[name] = replace(candidate, passive_native_type="function")
    return environment


def _is_passive_function_code(
    self: _DynamicImportSourceScanner,
    node: ast.expr,
    environment: Mapping[str, preflight._DynamicImportBinding],
    scope_info: Mapping[str, set[str]],
) -> bool:
    """Identify a native descriptor read without creating a code binding."""
    from tools.quality.validation import decomposition_preflight as preflight

    match node:
        case ast.Attribute(value=ast.Name(id=name), attr="__code__", ctx=ast.Load()):
            function = self._lookup(name, environment)
            return (
                self._is_deferred_passive_scope()
                and name in scope_info.get("_passive_code_locals", ())
                and function.passive_native_type == "function"
                and not preflight._is_guarded_importer_binding(function)
                and not preflight._dynamic_has_guarded_payload(function)
            )
    return False


def _is_deferred_passive_scope(self: _DynamicImportSourceScanner) -> bool:
    return (
        self._active_tree_is_selected
        and not self._source_code_depth
        and not self._module_execution_active
        and not self._active_module_function_stack
    )


def _passive_native_names_unchanged(
    self: _DynamicImportSourceScanner, module: str, *names: str
) -> bool:
    """Consult the selected source scan's namespace effects for native proofs."""
    if (
        self.source_context is None
        or not self._module_namespace_complete
        or "__builtins__" in self._module_environment
    ):
        return False
    if module == self.module_name and not self._module_possible_rebindings.isdisjoint(
        (*names, "__builtins__")
    ):
        return False
    for owner, changed in self.source_context.module_namespace_effects or ():
        if owner == module:
            if changed is None or set(names).intersection(changed):
                return False
        if owner == self.module_name and (changed is None or "__builtins__" in changed):
            return False
    return True


def _is_passive_compile_call(
    self: _DynamicImportSourceScanner,
    node: ast.expr,
    environment: Mapping[str, preflight._DynamicImportBinding],
    scope_info: Mapping[str, set[str]],
) -> bool:
    """Guard native compiler output only for checked passive source observation."""
    match node:
        case ast.Call(
            func=ast.Name(id="compile"),
            args=[ast.Name(id=source), ast.Name(id=filename), ast.Constant(value="exec")],
            keywords=[ast.keyword(arg="dont_inherit", value=ast.Constant(value=True))],
        ):
            passive_locals = scope_info.get("_passive_code_locals", ())
            return (
                self._is_deferred_passive_scope()
                and source in passive_locals
                and filename in passive_locals
                and self._lookup(source, environment).passive_native_type == "text"
                and self._lookup(filename, environment).passive_native_type == "text"
                and "compile" not in environment
                and self.module_name is not None
                and self._passive_native_names_unchanged(self.module_name, "compile")
                and self._passive_native_names_unchanged("builtins", "compile")
            )
    return False


def _refine_mapping_membership_branch(
    self: _DynamicImportSourceScanner,
    test: ast.expr,
    environment: Mapping[str, preflight._DynamicImportBinding],
    *,
    truthy: bool,
) -> dict[str, preflight._DynamicImportBinding]:
    """Refine a branch only when an immutable finite map proves its key domain."""
    from tools.quality.validation import decomposition_preflight as preflight

    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return self._refine_mapping_membership_branch(
            test.operand,
            environment,
            truthy=not truthy,
        )
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == len(test.comparators) == 1
        and isinstance(test.ops[0], (ast.In, ast.NotIn))
        and isinstance(test.comparators[0], ast.Name)
    ):
        return dict(environment)

    registry = environment.get(test.comparators[0].id, preflight._DYNAMIC_UNKNOWN)
    if (
        registry.kind != "mapping"
        or not registry.immutable
        or registry.items is None
        or not all(preflight._dynamic_key_is_exact(key) for key in registry.items)
    ):
        return dict(environment)
    key = self._refinement_expression_binding(test.left, environment)
    if key is None:
        return dict(environment)

    matching_keys = [
        registered_key
        for registered_key in registry.items
        if preflight._dynamic_bindings_may_equal(key, registered_key)
    ]
    is_membership_branch = truthy if isinstance(test.ops[0], ast.In) else not truthy
    if is_membership_branch:
        selected_keys = matching_keys
    else:
        candidates = key.items if key.kind == "union" else (key,)
        if candidates is None or not all(
            preflight._dynamic_key_is_exact(item) for item in candidates
        ):
            return dict(environment)
        selected_keys = [
            candidate
            for candidate in candidates
            if not any(
                preflight._dynamic_keys_equal_exact(candidate, registered_key)
                for registered_key in registry.items
            )
        ]

    refined_environment = dict(environment)
    if isinstance(test.left, ast.Name):
        refined_environment[test.left.id] = preflight._dynamic_union_binding(
            selected_keys,
            component_names=key.component_names,
        )
    for index, component_name in enumerate(key.component_names or ()):
        if component_name is None:
            continue
        component_values = [
            selected.items[index]
            for selected in selected_keys
            if selected.kind == "sequence"
            and selected.items is not None
            and len(selected.items) == len(key.component_names or ())
        ]
        if len(component_values) == len(selected_keys):
            refined_environment[component_name] = preflight._dynamic_union_binding(component_values)
    return refined_environment


def _scan_function(
    self: _DynamicImportSourceScanner,
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
    parent_env: Mapping[str, preflight._DynamicImportBinding],
    module_env: Mapping[str, preflight._DynamicImportBinding],
    *,
    type_parameter_environment: Mapping[str, preflight._DynamicImportBinding] | None = None,
    return_bindings: list[preflight._DynamicImportBinding] | None = None,
    parameter_bindings: Mapping[str, preflight._DynamicImportBinding] | None = None,
    final_environments: list[dict[str, preflight._DynamicImportBinding]] | None = None,
    importer_member_lookups: dict[ast.Attribute, bool] | None = None,
) -> None:
    from tools.quality.validation import decomposition_preflight as preflight

    declaration_only = not self._active_module_function_stack
    previous_opaque_effect = self._source_code_opaque_effect
    body_nodes = [] if isinstance(node, ast.Lambda) else node.body
    local_names, global_names, nonlocal_names = preflight._scope_local_bindings(body_nodes)
    inherited = dict(module_env)
    inherited.update(parent_env)
    pending: list[preflight._PendingDynamicImportScope] = []
    if not isinstance(node, ast.Lambda):
        self._scan_type_parameter_fields(
            node,
            inherited if type_parameter_environment is None else type_parameter_environment,
            pending,
        )
    environment = inherited
    scope_info: dict[str, set[str]] = {
        "globals": global_names,
        "nonlocals": nonlocal_names,
        "_effectful": set(),
        "_source_definition": {f"{self.relative_path}:{node.lineno}:{node.col_offset}"},
        "_passive_code_locals": set(),
    }
    if self._source_code_depth:
        parameter_names = {
            argument.arg
            for argument in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
                *((node.args.vararg,) if node.args.vararg else ()),
                *((node.args.kwarg,) if node.args.kwarg else ()),
            )
        }
        scope_info["_source_lexical"] = local_names | parameter_names | set(parent_env)
        scope_info["_source_stable_cells"] = (parameter_names - local_names) | set(parent_env)
        if nonlocal_names:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: reconstructed nonlocal cells are unsupported"
            )
    for name in global_names:
        environment[name] = self._lookup(name, module_env)
    for name in nonlocal_names:
        environment[name] = parent_env.get(name, self._unknown_binding(name))
    for name in local_names:
        environment[name] = self._unknown_binding(name)
    for argument in (
        *node.args.posonlyargs,
        *node.args.args,
        *node.args.kwonlyargs,
        *((node.args.vararg,) if node.args.vararg else ()),
        *((node.args.kwarg,) if node.args.kwarg else ()),
    ):
        if parameter_bindings is not None and argument.arg in parameter_bindings:
            environment[argument.arg] = parameter_bindings[argument.arg]
        else:
            environment[argument.arg] = self._unknown_binding(argument.arg)
    if self._source_instance_summary and not isinstance(node, ast.Lambda):
        positional = (*node.args.posonlyargs, *node.args.args)
        default_offset = len(positional) - len(node.args.defaults)
        for index, default in enumerate(node.args.defaults):
            argument = positional[default_offset + index]
            if parameter_bindings is None or argument.arg not in parameter_bindings:
                environment[argument.arg] = self._expression_binding(
                    default,
                    dict(module_env),
                    pending,
                    scope_info,
                )
        for argument, default in zip(
            node.args.kwonlyargs,
            node.args.kw_defaults,
            strict=True,
        ):
            if default is not None and (
                parameter_bindings is None or argument.arg not in parameter_bindings
            ):
                environment[argument.arg] = self._expression_binding(
                    default,
                    dict(module_env),
                    pending,
                    scope_info,
                )
    if return_bindings is not None:
        self._active_function_returns.append(return_bindings)
    if importer_member_lookups is not None:
        self._ordinary_importer_member_lookups[id(scope_info)] = importer_member_lookups
    try:
        if isinstance(node, ast.Lambda):
            returned = self._expression_binding(
                node.body,
                environment,
                pending,
                {"globals": global_names, "nonlocals": nonlocal_names},
            )
            self._reject_guarded_escape(returned, node.body, "a lambda implicit return")
            if return_bindings is not None:
                return_bindings.append(returned)
            final_env = environment
        else:
            final_env = self._scan_statements(
                body_nodes,
                environment,
                local_names,
                scope_info,
                pending,
                parent_env,
            )
            if return_bindings is not None and not self._block_terminates(body_nodes):
                return_bindings.append(preflight._DYNAMIC_NONE)
    finally:
        if importer_member_lookups is not None:
            del self._ordinary_importer_member_lookups[id(scope_info)]
        if return_bindings is not None:
            self._active_function_returns.pop()
    if final_environments is not None:
        final_environments.append(final_env)
    for deferred in pending:
        scope = deferred.node
        child_parent = self._join_environments(
            (deferred.environment_at_definition, final_env), local_names
        )
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._scan_function(scope, child_parent, module_env)
        elif isinstance(scope, ast.ClassDef):
            self._scan_class(scope, child_parent, module_env)
        elif isinstance(scope, ast.Lambda):
            self._scan_function(scope, child_parent, module_env)
        elif isinstance(scope, ast.TypeAlias):
            child_parent = self._join_environments(
                (deferred.environment_at_definition, final_env), local_names
            )
            self._scan_type_parameter_fields(scope, child_parent, pending)
    if declaration_only:
        # An uninvoked declaration's unknown effects do not mutate the module.
        # Its own later reconstructed call still sees effects earlier in that body.
        self._source_code_opaque_effect = previous_opaque_effect


def _scan_class(
    self: _DynamicImportSourceScanner,
    node: ast.ClassDef,
    closure_env: Mapping[str, preflight._DynamicImportBinding],
    module_env: Mapping[str, preflight._DynamicImportBinding],
    *,
    definition_namespace_only: bool = False,
) -> None:
    from tools.quality.validation import decomposition_preflight as preflight

    local_names, global_names, nonlocal_names = preflight._scope_local_bindings(node.body)
    if definition_namespace_only and (
        global_names
        or nonlocal_names
        or node.keywords
        or local_names.intersection(
            preflight._DYNAMIC_SOURCE_CLASS_HOOKS
            | {"__mro_entries__", "__prepare__", "__set_name__"}
        )
    ):
        raise preflight.DynamicImportCollectionError(
            f"{self.relative_path}:{node.lineno}: class definition has unresolved eager effects"
        )
    environment = dict(module_env)
    if definition_namespace_only:
        environment.update(
            (name, value) for name, value in closure_env.items() if name not in local_names
        )
    else:
        environment.update(closure_env)
    for name in global_names:
        environment[name] = self._lookup(name, module_env)
    for name in nonlocal_names:
        environment[name] = closure_env.get(name, self._unknown_binding(name))
    pending: list[preflight._PendingDynamicImportScope] = []
    self._scan_type_parameter_fields(node, environment, pending)
    if not definition_namespace_only:
        for name in local_names:
            environment[name] = self._unknown_binding(name)
    class_scope_info: dict[str, set[str]] = {
        "globals": global_names,
        "nonlocals": nonlocal_names,
        "_effectful": set(),
        "_class": set(),
    }
    if definition_namespace_only:
        class_scope_info["_eager_class_definition"] = set()
    class_environment = self._scan_statements(
        node.body,
        environment,
        local_names,
        class_scope_info,
        pending,
        closure_env,
    )
    for name in local_names:
        binding = class_environment.get(name, self._unknown_binding(name))
        if (
            definition_namespace_only
            and binding.kind == "source_function"
            and binding.origin_name in class_scope_info["_eager_class_definition"]
        ):
            # Ordinary method storage does not execute the class-local
            # function. Applications and other escapes still invalidate it.
            continue
        self._reject_guarded_escape(
            binding,
            node,
            "the class namespace",
        )
    for deferred in pending:
        scope = deferred.node
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if definition_namespace_only and not (scope.decorator_list or node.decorator_list):
                continue
            # Methods do not close over class attributes.
            type_parameter_environment = self._join_environments(
                (deferred.environment_at_definition, class_environment), local_names
            )
            self._scan_function(
                scope,
                closure_env,
                module_env,
                type_parameter_environment=type_parameter_environment,
            )
        elif isinstance(scope, ast.ClassDef):
            child_parent = self._join_environments(
                (deferred.environment_at_definition, closure_env), local_names
            )
            self._scan_class(scope, child_parent, module_env)
        elif isinstance(scope, ast.Lambda):
            self._scan_function(scope, closure_env, module_env)
        elif isinstance(scope, ast.TypeAlias):
            child_parent = self._join_environments(
                (deferred.environment_at_definition, class_environment), local_names
            )
            self._scan_type_parameter_fields(scope, child_parent, pending)
