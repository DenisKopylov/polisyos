"""Resolve import origins, implicit dispatch and guarded provenance joins."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import replace

from tools.quality.validation.preflight_import_values import (
    _DYNAMIC_AMBIGUOUS,
    _DYNAMIC_IMPORT_MODULE_PREFIXES,
    _DYNAMIC_IMPORT_TEMPORAL_CALLABLES,
    _DYNAMIC_TYPE_CHECKING_MODULE_ORIGIN,
    _DYNAMIC_TYPE_CHECKING_MODULES,
    _DYNAMIC_TYPE_CHECKING_VALUE_ORIGIN,
    _DYNAMIC_UNKNOWN,
    DYNAMIC_CALL_NAMES,
    _DynamicImportBinding,
)


def _dynamic_join_with_guarded_origin(
    bindings: Sequence[_DynamicImportBinding],
    result: _DynamicImportBinding,
    *,
    trusted_result: bool = False,
) -> _DynamicImportBinding:
    """Keep distinct importer, namespace, candidate, and temporal provenance."""
    if trusted_result:
        return result
    execution_origins = {
        origin for binding in bindings for origin in binding.source_execution_origins
    }
    execution_origins.update(
        f"{binding.code_origin.context_identity}:{binding.code_origin.identity}"
        if binding.code_origin is not None
        else binding.kind
        for binding in bindings
        if binding.kind
        in {"source_method", "source_code", "reconstructed_function", "source_closure"}
    )
    importer_origins = {
        origin for binding in bindings for origin in _dynamic_importer_origins(binding)
    }
    namespace_origins = {
        origin for binding in bindings for origin in _dynamic_import_namespace_origins(binding)
    }
    unresolved_origins = {
        origin for binding in bindings for origin in _dynamic_unresolved_importer_origins(binding)
    }
    temporal_origins = {
        origin for binding in bindings for origin in _dynamic_temporal_callable_origins(binding)
    }
    module_registry_origins = {
        origin for binding in bindings for origin in binding.module_registry_origins
    }
    module_registry_names: set[str] = set()
    module_registry_unknown = any(
        binding.module_registry_origins and binding.module_registry_names is None
        for binding in bindings
    )
    for binding in bindings:
        if binding.module_registry_origins:
            module_registry_names.update(binding.module_registry_names or ())

    opaque_origins = {origin for binding in bindings for origin in binding.opaque_payload_origins}

    def retain_provenance(value: _DynamicImportBinding) -> _DynamicImportBinding:
        if opaque_origins:
            value = replace(
                value,
                opaque_payload_origins=tuple(
                    sorted(set(value.opaque_payload_origins) | opaque_origins)
                ),
            )
        if execution_origins:
            value = replace(
                value,
                source_execution_origins=tuple(
                    sorted(set(value.source_execution_origins) | execution_origins)
                ),
            )
        registry_origins = set(value.module_registry_origins) | module_registry_origins
        registry_names = set(value.module_registry_names or ()) | module_registry_names
        registry_selection = (
            None
            if module_registry_unknown or value.module_registry_names is None
            else tuple(sorted(registry_names))
        )
        registry_complete = value.module_registry_complete and all(
            binding.module_registry_complete
            for binding in bindings
            if binding.module_registry_origins
        )
        if value.kind not in {
            "ambiguous",
            "iterable",
            "mapping",
            "module",
            "namespace",
            "object",
            "sequence",
            "unknown",
            "union",
        }:
            if not registry_origins:
                return value
            return replace(
                value,
                module_registry_origins=tuple(sorted(registry_origins)),
                module_registry_names=registry_selection,
                module_registry_complete=registry_complete,
            )
        return replace(
            value,
            importer_origins=tuple(sorted(set(value.importer_origins) | importer_origins)),
            namespace_origins=tuple(sorted(set(value.namespace_origins) | namespace_origins)),
            unresolved_importer_origins=tuple(
                sorted(set(value.unresolved_importer_origins) | unresolved_origins)
            ),
            temporal_callable_origins=tuple(
                sorted(set(value.temporal_callable_origins) | temporal_origins)
            ),
            module_registry_origins=tuple(sorted(registry_origins)),
            module_registry_names=registry_selection,
            module_registry_complete=registry_complete,
        )

    result = retain_provenance(result)
    if result.kind in {"unknown", "ambiguous", "union"} and any(
        item.callable_result_unresolved
        for binding in bindings
        for item in _dynamic_binding_nodes(binding)
    ):
        result = replace(result, callable_result_unresolved=True)
    if result.guarded or result.kind == "ambiguous":
        return result
    if not any(binding.guarded or binding.kind == "ambiguous" for binding in bindings):
        return result
    if result.kind == "other" and not (
        importer_origins
        or unresolved_origins
        or temporal_origins
        or execution_origins
        or opaque_origins
    ):
        return result
    if result.kind in {"sequence", "iterable", "mapping", "object", "union"}:
        return retain_provenance(replace(result, guarded=True))
    return retain_provenance(_DYNAMIC_AMBIGUOUS)


def _dynamic_unknown_projection(binding: _DynamicImportBinding) -> _DynamicImportBinding:
    """Lose shape without losing actual importer or executable payload provenance."""
    from tools.quality.validation import decomposition_preflight as preflight

    result = _DYNAMIC_AMBIGUOUS if binding.guarded else _DYNAMIC_UNKNOWN
    return preflight._dynamic_join_with_guarded_origin((binding,), result)


def _dynamic_type_checking_module_binding(module: str) -> _DynamicImportBinding:
    return _DynamicImportBinding("module", module, origin_name=_DYNAMIC_TYPE_CHECKING_MODULE_ORIGIN)


def _dynamic_type_checking_value_binding(module: str) -> _DynamicImportBinding:
    return _DynamicImportBinding(
        "boolean",
        boolean=False,
        origin_name=f"{_DYNAMIC_TYPE_CHECKING_VALUE_ORIGIN}:{module}",
    )


def _dynamic_type_checking_kind(binding: _DynamicImportBinding) -> str | None:
    if (
        binding.kind == "boolean"
        and binding.boolean is False
        and binding.origin_name is not None
        and binding.origin_name.startswith(f"{_DYNAMIC_TYPE_CHECKING_VALUE_ORIGIN}:")
    ):
        return "type_checking"
    if (
        binding.kind == "module"
        and binding.name in _DYNAMIC_TYPE_CHECKING_MODULES
        and binding.origin_name == _DYNAMIC_TYPE_CHECKING_MODULE_ORIGIN
    ):
        return "typing_module"
    return None


def _dynamic_type_checking_module_owner(binding: _DynamicImportBinding) -> str | None:
    return binding.name if _dynamic_type_checking_kind(binding) == "typing_module" else None


def _dynamic_call_name(name: str) -> str:
    if name == "builtins.__import__":
        return "__import__"
    if name == "importlib.metadata.entry_points":
        return "metadata.entry_points"
    return name


def _dynamic_binding_nodes(
    binding: _DynamicImportBinding,
) -> tuple[_DynamicImportBinding, ...]:
    """Return the bounded values reachable from one abstract binding."""
    nodes: list[_DynamicImportBinding] = []
    pending = [binding]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        identity = id(current)
        if identity in seen:
            continue
        seen.add(identity)
        nodes.append(current)
        pending.extend(current.items or ())
        pending.extend(current.values or ())
        pending.extend(current.source_arguments or ())
        if current.receiver is not None:
            pending.append(current.receiver)
        if current.element is not None:
            pending.append(current.element)
    return tuple(nodes)


def _dynamic_is_importer_namespace_name(name: str) -> bool:
    """Return whether a module name identifies a supported importer namespace."""
    return name == "builtins" or any(
        name == prefix or name.startswith(f"{prefix}.")
        for prefix in _DYNAMIC_IMPORT_MODULE_PREFIXES
    )


def _dynamic_importer_origins(binding: _DynamicImportBinding) -> frozenset[str]:
    """Return exact dynamic-import callable identities carried by a value."""
    origins: set[str] = set()
    for current in _dynamic_binding_nodes(binding):
        origins.update(current.importer_origins)
        if current.kind == "callable" and current.guarded and current.name in DYNAMIC_CALL_NAMES:
            origins.add(str(current.name))
    return frozenset(origins)


def _dynamic_import_namespace_origins(
    binding: _DynamicImportBinding,
) -> frozenset[str]:
    """Return importer module namespaces without treating general taint as identity."""
    origins: set[str] = set()
    for current in _dynamic_binding_nodes(binding):
        origins.update(current.namespace_origins)
        if (
            current.guarded
            and current.kind in {"module", "namespace"}
            and current.name is not None
            and _dynamic_is_importer_namespace_name(current.name)
        ):
            origins.add(current.name)
    return frozenset(origins)


def _dynamic_unresolved_importer_origins(
    binding: _DynamicImportBinding,
) -> frozenset[str]:
    """Return importer-candidate identities whose members are not yet resolved."""
    return frozenset(
        origin
        for current in _dynamic_binding_nodes(binding)
        for origin in current.unresolved_importer_origins
    )


def _dynamic_temporal_callable_origins(
    binding: _DynamicImportBinding,
) -> frozenset[str]:
    """Return guarded reflection or code-execution callables used by this analysis."""
    temporal_callables = _DYNAMIC_IMPORT_TEMPORAL_CALLABLES - DYNAMIC_CALL_NAMES
    origins: set[str] = set()
    for current in _dynamic_binding_nodes(binding):
        origins.update(current.temporal_callable_origins)
        if current.kind == "callable" and current.guarded and current.name in temporal_callables:
            origins.add(str(current.name))
    return frozenset(origins)


def _is_guarded_importer_binding(binding: _DynamicImportBinding) -> bool:
    """Return whether a value carries an importer, unresolved candidate, or temporal callable."""
    return bool(
        _dynamic_importer_origins(binding)
        or _dynamic_unresolved_importer_origins(binding)
        or _dynamic_temporal_callable_origins(binding)
    )


def _dynamic_has_guarded_payload(binding: _DynamicImportBinding) -> bool:
    """Keep executable source values fail-closed at unsupported escape boundaries."""
    return bool(
        binding.source_execution_origins
        or binding.opaque_payload_origins
        or binding.kind
        in {"source_method", "source_code", "reconstructed_function", "source_closure"}
    )


def _is_unresolved_importer_binding(binding: _DynamicImportBinding) -> bool:
    """Return whether an unknown value may be an importer or a guarded temporal callable."""
    if (
        binding.kind == "union"
        and binding.items
        and all(
            item.kind in {"source_function", "reconstructed_function", "source_closure"}
            for item in binding.items
        )
    ):
        return False
    return binding.kind in {"ambiguous", "unknown", "union"} and (
        _is_guarded_importer_binding(binding) or _dynamic_has_guarded_payload(binding)
    )


def _dynamic_has_no_import_or_execution_provenance(
    bindings: Sequence[_DynamicImportBinding],
) -> bool:
    """Allow uncertain data shape without discarding executable provenance."""
    return all(
        not _is_guarded_importer_binding(binding)
        and not _dynamic_import_namespace_origins(binding)
        and all(
            not _dynamic_has_guarded_payload(item)
            and item.kind != "source_function"
            and not item.module_registry_origins
            and not item.callable_result_unresolved
            for item in _dynamic_binding_nodes(binding)
        )
        for binding in bindings
    )


def _dynamic_unresolved_importer_binding(
    origins: Sequence[str],
    *,
    name: str | None = None,
) -> _DynamicImportBinding:
    """Build a fail-closed value for a computed importer candidate."""
    return _DynamicImportBinding(
        "ambiguous",
        name=name,
        guarded=True,
        unresolved_importer_origins=tuple(sorted(set(origins))),
    )


def _dynamic_immutable_literal(node: ast.AST | None) -> bool:
    """Recognize syntax whose value and protocols are immutable builtins."""
    if isinstance(node, ast.Constant):
        return type(node.value) in {
            type(None),
            bool,
            int,
            float,
            complex,
            str,
            bytes,
            type(Ellipsis),
        }
    if isinstance(node, ast.Tuple) and isinstance(node.ctx, ast.Load):
        return all(_dynamic_immutable_literal(item) for item in node.elts)
    return False


def _dynamic_function_has_unmodeled_implicit_dispatch(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    importer_member_lookups: Mapping[ast.Attribute, bool] | None,
) -> bool:
    """Fail closed on any AST form without an admitted implicit-effect rule.

    Explicit calls remain the source scanner's responsibility. Implicit operations
    require an immutable literal or an exact lookup proved during ordinary transfer.
    Unknown future expression, statement, and operator classes are refused.
    """
    allowed_ops = (
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.MatMult,
        ast.Div,
        ast.Mod,
        ast.Pow,
        ast.LShift,
        ast.RShift,
        ast.BitOr,
        ast.BitXor,
        ast.BitAnd,
        ast.FloorDiv,
        ast.Invert,
        ast.Not,
        ast.UAdd,
        ast.USub,
        ast.And,
        ast.Or,
        ast.Eq,
        ast.NotEq,
        ast.Lt,
        ast.LtE,
        ast.Gt,
        ast.GtE,
        ast.Is,
        ast.IsNot,
        ast.In,
        ast.NotIn,
    )
    for node in ast.walk(function):
        if isinstance(node, (ast.operator, ast.unaryop, ast.boolop, ast.cmpop)):
            if not isinstance(node, allowed_ops):
                return True
        elif isinstance(node, ast.stmt):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node is not function and (
                    node.decorator_list
                    or any(not _dynamic_immutable_literal(v) for v in node.args.defaults)
                    or any(
                        v is not None and not _dynamic_immutable_literal(v)
                        for v in node.args.kw_defaults
                    )
                ):
                    return True
            elif isinstance(node, ast.Assign):
                if any(not isinstance(target, ast.Name) for target in node.targets):
                    return True
            elif isinstance(node, ast.AnnAssign):
                if not isinstance(node.target, ast.Name):
                    return True
            elif isinstance(node, (ast.If, ast.Assert)):
                if not _dynamic_immutable_literal(node.test):
                    return True
            elif not isinstance(node, (ast.Return, ast.Expr, ast.Pass, ast.Global, ast.Nonlocal)):
                return True
        elif isinstance(node, ast.expr):
            if isinstance(node, (ast.Name, ast.Constant, ast.JoinedStr)):
                continue
            if isinstance(node, ast.Call):
                if any(keyword.arg is None for keyword in node.keywords):
                    return True
            elif isinstance(node, (ast.List, ast.Tuple)):
                pass
            elif isinstance(node, ast.Set):
                if not all(_dynamic_immutable_literal(v) for v in node.elts):
                    return True
            elif isinstance(node, ast.Dict):
                if any(key is None or not _dynamic_immutable_literal(key) for key in node.keys):
                    return True
            elif isinstance(node, ast.Starred):
                if not _dynamic_immutable_literal(node.value):
                    return True
            elif isinstance(node, ast.BoolOp):
                if not all(_dynamic_immutable_literal(v) for v in node.values[:-1]):
                    return True
            elif isinstance(node, ast.IfExp):
                if not _dynamic_immutable_literal(node.test):
                    return True
            elif isinstance(node, ast.UnaryOp):
                if not _dynamic_immutable_literal(node.operand):
                    return True
            elif isinstance(node, ast.BinOp):
                if not (
                    _dynamic_immutable_literal(node.left) and _dynamic_immutable_literal(node.right)
                ):
                    return True
            elif isinstance(node, ast.Compare):
                if not all(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops) and not all(
                    _dynamic_immutable_literal(v) for v in (node.left, *node.comparators)
                ):
                    return True
            elif isinstance(node, ast.Attribute):
                if not _dynamic_immutable_literal(node.value) and not (
                    importer_member_lookups is not None and importer_member_lookups.get(node, False)
                ):
                    return True
            elif isinstance(node, ast.Subscript):
                if not (
                    _dynamic_immutable_literal(node.value)
                    and _dynamic_immutable_literal(node.slice)
                ):
                    return True
            elif isinstance(node, ast.FormattedValue):
                if not _dynamic_immutable_literal(node.value):
                    return True
            elif isinstance(node, ast.NamedExpr):
                if not isinstance(node.target, ast.Name):
                    return True
            else:
                return True
    return False
