"""Resolve namespace members, literal keys and attribute projections."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Literal

from tools.quality.validation.preflight_import_provenance import (
    _dynamic_call_name,
    _dynamic_has_guarded_payload,
    _dynamic_import_namespace_origins,
    _dynamic_is_importer_namespace_name,
    _dynamic_type_checking_module_binding,
    _dynamic_type_checking_value_binding,
    _dynamic_unresolved_importer_binding,
    _dynamic_unresolved_importer_origins,
)
from tools.quality.validation.preflight_import_values import (
    _DYNAMIC_AMBIGUOUS,
    _DYNAMIC_BUILTIN_INT,
    _DYNAMIC_CAPABILITY_PREDICATES,
    _DYNAMIC_COMPREHENSION_VALUE_LIMIT,
    _DYNAMIC_IMPORT_GUARDED_ROOTS,
    _DYNAMIC_IMPORT_MODULE_PREFIXES,
    _DYNAMIC_IMPORT_TEMPORAL_CALLABLES,
    _DYNAMIC_ITERABLE_CONSTRUCTORS,
    _DYNAMIC_LRU_CACHE_FACTORY,
    _DYNAMIC_LRU_CACHE_MODULES,
    _DYNAMIC_OTHER,
    _DYNAMIC_PATH,
    _DYNAMIC_PATH_METHOD_RESULTS,
    _DYNAMIC_TYPE_CHECKING_MODULES,
    _DYNAMIC_UNKNOWN,
    DYNAMIC_CALL_NAMES,
    _DynamicImportBinding,
)


def _dynamic_binding_for_import(module: str, name: str | None = None) -> _DynamicImportBinding:
    imported = module if name is None else f"{module}.{name}"
    if module in _DYNAMIC_LRU_CACHE_MODULES and name is None:
        return _DynamicImportBinding("module", module)
    if imported == _DYNAMIC_LRU_CACHE_FACTORY:
        return _DynamicImportBinding("callable", _DYNAMIC_LRU_CACHE_FACTORY)
    if module == "pathlib":
        if name is None:
            return _DynamicImportBinding("module", "pathlib")
        if name == "Path":
            return _DynamicImportBinding("callable", "pathlib.Path")
    if module == "argparse":
        if name is None:
            return _DynamicImportBinding("module", "argparse")
        if name == "ArgumentParser":
            return _DynamicImportBinding("callable", "argparse.ArgumentParser")
    if module == "tempfile":
        if name is None:
            return _DynamicImportBinding("module", "tempfile")
        if name == "mkdtemp":
            return _DynamicImportBinding("callable", "tempfile.mkdtemp")
    if module == "os":
        if name is None:
            return _DynamicImportBinding("module", "os")
        if name == "stat_result":
            return _DynamicImportBinding("type", "os.stat_result")
    if module in _DYNAMIC_TYPE_CHECKING_MODULES:
        if name is None:
            return _dynamic_type_checking_module_binding(module)
        if name == "TYPE_CHECKING":
            return _dynamic_type_checking_value_binding(module)
    canonical = _dynamic_call_name(imported)
    if module == "builtins" and name is not None:
        return _dynamic_builtin_binding(name)
    if module == "sys" and name == "modules":
        return _dynamic_sys_modules_binding()
    if module == "types" and name == "FunctionType":
        return _DynamicImportBinding(
            "callable", "types.FunctionType", temporal_callable_origins=("types.FunctionType",)
        )
    if module == "types" and name == "CodeType":
        return _DynamicImportBinding("type", "types.CodeType")
    if module == "types" and name == "MappingProxyType":
        return _DynamicImportBinding("callable", "types.MappingProxyType")
    if module == "types" and name is None:
        return _DynamicImportBinding("module", "types")
    if canonical == "metadata":
        return _DYNAMIC_OTHER
    if canonical in DYNAMIC_CALL_NAMES:
        return _DynamicImportBinding("callable", canonical, guarded=True)
    if module.startswith("polisyos.") and name == "list_entry_points":
        return _DynamicImportBinding("callable", "list_entry_points", guarded=True)
    if canonical in {"importlib.metadata", "importlib.resources", "builtins", "sys"} or any(
        call_name.startswith(canonical + ".") for call_name in DYNAMIC_CALL_NAMES
    ):
        # An unchanged module must have the same identity before and after a branch join.
        return _DynamicImportBinding(
            "module",
            canonical,
            guarded=True,
            namespace_origins=(canonical,)
            if _dynamic_is_importer_namespace_name(canonical)
            else (),
        )
    return _DYNAMIC_OTHER


def _dynamic_builtin_binding(name: str) -> _DynamicImportBinding:
    """Resolve the bounded built-in capability names used by source reflection."""
    canonical = _dynamic_call_name(f"builtins.{name}")
    if canonical in DYNAMIC_CALL_NAMES:
        return _DynamicImportBinding("callable", canonical, guarded=True)
    if name in _DYNAMIC_ITERABLE_CONSTRUCTORS:
        return _DynamicImportBinding("callable", f"builtins.{name}")
    if name in _DYNAMIC_CAPABILITY_PREDICATES:
        return _DynamicImportBinding("callable", f"builtins.{name}")
    if name in {"setattr", "delattr"}:
        return _DynamicImportBinding("callable", f"builtins.{name}")
    if name in {"type", "int", "float", "str", "bytes", "bool", "dict", "object"}:
        return _DynamicImportBinding("type", f"builtins.{name}")
    if name in {"getattr", "globals", "locals", "vars"}:
        return _DynamicImportBinding("callable", f"builtins.{name}", guarded=True)
    if name in {"eval", "exec"}:
        return _DynamicImportBinding("callable", f"builtins.{name}", guarded=True)
    return _DYNAMIC_OTHER


def _dynamic_string_binding(value: str) -> _DynamicImportBinding:
    return _DynamicImportBinding(
        "string",
        value,
        literal_key=value,
        literal_key_known=True,
    )


def _dynamic_builtin_namespace_binding() -> _DynamicImportBinding:
    names = {
        "__import__",
        "delattr",
        "eval",
        "exec",
        "getattr",
        "globals",
        "locals",
        "setattr",
        "type",
        "vars",
    }
    names.update(_DYNAMIC_ITERABLE_CONSTRUCTORS)
    names.update(_DYNAMIC_CAPABILITY_PREDICATES)
    keys = tuple(_dynamic_string_binding(name) for name in sorted(names))
    values = tuple(_dynamic_builtin_binding(name) for name in sorted(names))
    return replace(
        _dynamic_mapping_binding(keys, values),
        namespace_origins=("builtins",),
    )


def _dynamic_builtin_dual_namespace_binding() -> _DynamicImportBinding:
    mapping = _dynamic_builtin_namespace_binding()
    return _DynamicImportBinding(
        "namespace",
        "builtins",
        guarded=True,
        items=mapping.items,
        values=mapping.values,
        namespace_origins=("builtins",),
    )


def _dynamic_module_namespace_binding(module: str) -> _DynamicImportBinding:
    if module == "builtins":
        return _dynamic_builtin_namespace_binding()
    if module == "sys":
        return _dynamic_mapping_binding(
            (_dynamic_string_binding("modules"),),
            (_dynamic_sys_modules_binding(),),
        )
    module_binding = _dynamic_binding_for_import(module)
    attributes = {
        call_name[len(module) + 1 :].split(".", 1)[0]
        for call_name in DYNAMIC_CALL_NAMES
        if call_name.startswith(module + ".")
    }
    keys = tuple(_dynamic_string_binding(name) for name in sorted(attributes))
    values = tuple(_dynamic_attribute_binding(module_binding, name) for name in sorted(attributes))
    return replace(
        _dynamic_mapping_binding(keys, values, guarded=module_binding.guarded),
        origin_name=f"module_namespace:{module}",
        namespace_origins=((module,) if _dynamic_is_importer_namespace_name(module) else ()),
    )


def _dynamic_sys_modules_binding() -> _DynamicImportBinding:
    module_names = {"builtins", "sys"}
    for call_name in DYNAMIC_CALL_NAMES:
        for module_path in {call_name, _dynamic_call_name(call_name)}:
            parts = module_path.split(".")
            if len(parts) > 1 and parts[0] != "__import__":
                module_names.update(".".join(parts[:index]) for index in range(1, len(parts)))
    keys = tuple(_dynamic_string_binding(name) for name in sorted(module_names))
    values = tuple(_dynamic_binding_for_import(name) for name in sorted(module_names))
    return replace(
        _dynamic_mapping_binding(keys, values),
        origin_name="sys.modules",
        module_registry_origins=("sys.modules",),
        module_registry_names=(),
    )


def _dynamic_scope_mapping(
    environment: Mapping[str, _DynamicImportBinding],
    *,
    scope_name: Literal["globals", "locals"] = "locals",
) -> _DynamicImportBinding:
    values = {name: value for name, value in environment.items() if value.kind != "unbound"}
    values.setdefault("__builtins__", _dynamic_builtin_dual_namespace_binding())
    keys = tuple(_dynamic_string_binding(name) for name in sorted(values))
    bindings = tuple(values[name] for name in sorted(values))
    return replace(_dynamic_mapping_binding(keys, bindings), origin_name=f"scope:{scope_name}")


def _dynamic_mapping_lookup(
    mapping: _DynamicImportBinding,
    key: _DynamicImportBinding,
    *,
    default: _DynamicImportBinding = _DYNAMIC_OTHER,
) -> _DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    if mapping.kind == "unknown":
        # A declaration-only parameter may implement __getitem__ with arbitrary
        # behavior. Keep the result unknown until a source-backed call summary
        # can re-evaluate the access with the actual receiver and key. In
        # particular, this is not proof that the result is a non-importer.
        return preflight._dynamic_join_with_guarded_origin((mapping, key), _DYNAMIC_UNKNOWN)
    if mapping.kind not in {"mapping", "namespace", "object"}:
        return preflight._dynamic_join_with_guarded_origin(
            (mapping, key),
            _DYNAMIC_OTHER,
        )
    if mapping.grouped_string_map is not None:
        if mapping.guarded or key.kind != "string" or key.name is None or key.guarded:
            return preflight._dynamic_join_with_guarded_origin((mapping, key), _DYNAMIC_UNKNOWN)
        target = mapping.grouped_string_map.lookup(key.name)
        return _dynamic_string_binding(target) if target is not None else default
    if mapping.items is None or mapping.values is None:
        return preflight._dynamic_join_with_guarded_origin(
            (mapping, key),
            _DYNAMIC_UNKNOWN,
        )
    candidates = _dynamic_binding_alternatives(key)
    if candidates is None:
        if not mapping.immutable or mapping.values is None:
            return preflight._dynamic_join_with_guarded_origin(
                (mapping, key),
                _DYNAMIC_UNKNOWN,
            )
        possible_values = list(mapping.values)
        if default.kind != "other":
            possible_values.append(default)
        result = _dynamic_union_binding(possible_values)
        return preflight._dynamic_join_with_guarded_origin((mapping, key, default), result)
    possible_values: list[_DynamicImportBinding] = []
    has_unmatched_candidate = False
    for candidate_key in candidates:
        matched = False
        for index, registered_key in enumerate(mapping.items):
            if _dynamic_mapping_keys_may_match(candidate_key, registered_key):
                possible_values.append(mapping.values[index])
                matched = True
                if not _dynamic_key_is_exact(registered_key):
                    has_unmatched_candidate = True
        if not matched or not _dynamic_key_is_exact(candidate_key):
            has_unmatched_candidate = True
    if has_unmatched_candidate:
        possible_values.append(default)
    result = _join_dynamic_bindings(possible_values)
    exact_key_selection = all(_dynamic_key_is_exact(candidate) for candidate in candidates) and all(
        _dynamic_key_is_exact(registered_key) for registered_key in mapping.items
    )
    return preflight._dynamic_join_with_guarded_origin(
        (mapping, key, default),
        result,
        trusted_result=exact_key_selection,
    )


def _dynamic_namespace_member_candidate(
    binding: _DynamicImportBinding,
    attribute: str,
) -> _DynamicImportBinding | None:
    """Derive typed unresolved call candidates from supported namespace provenance."""
    possible_origins = set(_dynamic_import_namespace_origins(binding))
    possible_origins.update(_dynamic_unresolved_importer_origins(binding))
    if binding.module_registry_origins and binding.module_registry_names is None:
        possible_origins.update(_DYNAMIC_IMPORT_MODULE_PREFIXES)
        possible_origins.add("builtins")
    importer_candidates: set[str] = set()
    temporal_candidates: set[str] = set()
    temporal_callables = _DYNAMIC_IMPORT_TEMPORAL_CALLABLES - DYNAMIC_CALL_NAMES
    for origin in possible_origins:
        candidate = _dynamic_call_name(f"{origin}.{attribute}")
        if (
            candidate in DYNAMIC_CALL_NAMES
            or candidate in _DYNAMIC_IMPORT_MODULE_PREFIXES
            or any(call_name.startswith(candidate + ".") for call_name in DYNAMIC_CALL_NAMES)
        ):
            importer_candidates.add(candidate)
        if candidate in temporal_callables:
            temporal_candidates.add(candidate)
    if not importer_candidates and not temporal_candidates:
        return None
    return _DynamicImportBinding(
        "ambiguous",
        name=next(iter(importer_candidates)) if len(importer_candidates) == 1 else None,
        guarded=True,
        unresolved_importer_origins=tuple(sorted(importer_candidates)),
        temporal_callable_origins=tuple(sorted(temporal_candidates)),
    )


def _dynamic_unproven_text_method_result() -> _DynamicImportBinding:
    """Keep the result unresolved while permitting a native text storage check."""
    return replace(
        _dynamic_unresolved_importer_binding(tuple(sorted(DYNAMIC_CALL_NAMES))),
        origin_name="unproven-source-method-text-result",
    )


def _dynamic_attribute_binding(
    binding: _DynamicImportBinding,
    attribute: str,
) -> _DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    if binding.module_registry_origins and binding.module_registry_names is None:
        candidate = _dynamic_namespace_member_candidate(binding, attribute)
        if candidate is not None:
            return replace(
                candidate,
                module_registry_origins=binding.module_registry_origins,
                module_registry_names=None,
                module_registry_complete=binding.module_registry_complete,
            )
    if (
        binding.kind == "type"
        and binding.name == "builtins.type"
        and attribute == "__subclasscheck__"
    ):
        return _DynamicImportBinding("callable", "builtins.type.__subclasscheck__")
    if binding.kind in {
        "source_function",
        "source_method",
        "source_code",
        "reconstructed_function",
        "source_closure",
    }:
        return _dynamic_unresolved_importer_binding(("source-executable-introspection",))
    if attribute == "__dict__" and binding.module_registry_origins:
        return _DynamicImportBinding(
            "namespace",
            guarded=binding.guarded,
            module_registry_origins=binding.module_registry_origins,
            module_registry_names=binding.module_registry_names,
        )
    if binding.kind == "unknown":
        candidate = _dynamic_namespace_member_candidate(binding, attribute)
        if candidate is not None:
            return candidate
        # An unknown receiver can define arbitrary attribute behavior. Preserve
        # that uncertainty until a source-backed call summary has the actual
        # receiver; do not turn an unobserved attribute into a safe value.
        return preflight._dynamic_join_with_guarded_origin((binding,), _DYNAMIC_UNKNOWN)
    if binding.kind == "pathlib_path":
        if attribute == "parent":
            return _DYNAMIC_PATH
        if attribute == "parents":
            return _DynamicImportBinding(
                "sequence",
                "pathlib.Path.parents",
                element=_DYNAMIC_PATH,
            )
        if attribute in _DYNAMIC_PATH_METHOD_RESULTS:
            return _DynamicImportBinding("callable", f"pathlib.Path.{attribute}", receiver=binding)
        return _DYNAMIC_OTHER
    if binding.kind == "os_stat_result":
        if attribute == "st_mode":
            return _DYNAMIC_BUILTIN_INT
        return _DYNAMIC_OTHER
    if attribute == "encode" and binding == _dynamic_builtin_binding("str"):
        return _DynamicImportBinding("callable", "builtins.str.encode", receiver=binding)
    if binding.kind in {"string", "builtin_str"} and attribute == "split":
        return _DynamicImportBinding("callable", "builtins.str.split", receiver=binding)
    if binding.kind == "argument_parser":
        if attribute in {"add_argument", "parse_args"}:
            return _DynamicImportBinding(
                "callable", f"argparse.ArgumentParser.{attribute}", receiver=binding
            )
        return _DYNAMIC_OTHER
    if binding.kind == "module" and binding.name == "os" and attribute == "environ":
        return replace(_dynamic_mapping_binding((), ()), origin_name="os.environ")
    if binding.kind == "module" and binding.name is not None:
        if attribute == "__dict__":
            return _dynamic_module_namespace_binding(binding.name)
        if binding.name == "sys" and attribute == "modules":
            return _dynamic_sys_modules_binding()
        if binding.name == "builtins":
            return preflight._dynamic_join_with_guarded_origin(
                (binding,),
                _dynamic_builtin_binding(attribute),
                trusted_result=True,
            )
        return preflight._dynamic_join_with_guarded_origin(
            (binding,),
            _dynamic_binding_for_import(binding.name, attribute),
        )
    if binding.kind == "namespace":
        return _dynamic_mapping_lookup(binding, _dynamic_string_binding(attribute))
    if binding.kind == "object":
        return _dynamic_mapping_lookup(
            binding,
            _dynamic_string_binding(attribute),
            default=_DYNAMIC_AMBIGUOUS,
        )
    if binding.kind == "mapping":
        if attribute in {
            "get",
            "__getitem__",
            "keys",
            "items",
            "pop",
            "setdefault",
            "values",
            "update",
            "clear",
            "popitem",
        }:
            return _DynamicImportBinding(
                "callable",
                "mapping.get" if attribute in {"get", "__getitem__"} else f"mapping.{attribute}",
                guarded=binding.guarded,
                receiver=binding,
            )
        return preflight._dynamic_join_with_guarded_origin(
            (binding,), _DYNAMIC_AMBIGUOUS if binding.guarded else _DYNAMIC_OTHER
        )
    if binding.kind == "ambiguous":
        candidate = _dynamic_namespace_member_candidate(binding, attribute)
        if candidate is not None:
            return candidate
    if binding.kind == "ambiguous" and binding.name is not None:
        candidate = _dynamic_call_name(f"{binding.name}.{attribute}")
        if candidate in DYNAMIC_CALL_NAMES or candidate in _DYNAMIC_IMPORT_MODULE_PREFIXES:
            return _dynamic_unresolved_importer_binding((candidate,), name=candidate)
        if any(call_name.startswith(candidate + ".") for call_name in DYNAMIC_CALL_NAMES):
            return _dynamic_unresolved_importer_binding((candidate,), name=candidate)
        return preflight._dynamic_join_with_guarded_origin((binding,), _DYNAMIC_OTHER)
    return preflight._dynamic_join_with_guarded_origin((binding,), _DYNAMIC_OTHER)


def _dynamic_source_object_field(
    binding: _DynamicImportBinding,
    attribute: str,
    value: _DynamicImportBinding,
) -> _DynamicImportBinding:
    """Return a source instance with one exact constructor-derived field."""
    if binding.kind != "object" or binding.origin_name is None:
        return _DYNAMIC_AMBIGUOUS
    if binding.items is None or binding.values is None:
        fields: dict[str, _DynamicImportBinding] = {}
    else:
        if len(binding.items) != len(binding.values):
            return _DYNAMIC_AMBIGUOUS
        fields = {}
        for key, field_value in zip(binding.items, binding.values, strict=True):
            if key.kind != "string" or key.name is None:
                return _DYNAMIC_AMBIGUOUS
            fields[key.name] = field_value
    fields[attribute] = value
    if len(fields) > _DYNAMIC_COMPREHENSION_VALUE_LIMIT:
        return _DYNAMIC_AMBIGUOUS
    names = tuple(fields)
    values = tuple(fields[name] for name in names)
    return replace(
        binding,
        guarded=binding.guarded or value.guarded,
        items=tuple(_dynamic_string_binding(name) for name in names),
        values=values,
    )


def _join_dynamic_bindings(
    bindings: Sequence[_DynamicImportBinding],
) -> _DynamicImportBinding:
    from tools.quality.validation import decomposition_preflight as preflight

    if not bindings:
        return _DYNAMIC_UNKNOWN
    source_bindings = tuple(bindings)
    expanded = tuple(
        item
        for binding in source_bindings
        for item in (
            binding.items if binding.kind == "union" and binding.items is not None else (binding,)
        )
    )
    if expanded != source_bindings:
        bindings = expanded
    first = bindings[0]
    if all(binding == first for binding in bindings[1:]):
        return preflight._dynamic_join_with_guarded_origin(source_bindings, first)
    if all(binding.kind == first.kind for binding in bindings[1:]) and first.kind in {
        "sequence",
        "iterable",
        "mapping",
    }:
        item_lists = [binding.items for binding in bindings]
        if all(items is not None for items in item_lists):
            concrete_item_lists = [items for items in item_lists if items is not None]
            if all(len(items) == len(concrete_item_lists[0]) for items in concrete_item_lists):
                items = tuple(
                    _join_dynamic_bindings(tuple(values))
                    for values in zip(*concrete_item_lists, strict=True)
                )
                if first.kind in {"sequence", "iterable"}:
                    sequence_types = {binding.sequence_type for binding in bindings}
                    result = _dynamic_sequence_binding(
                        items,
                        kind=first.kind,
                        sequence_type=(
                            next(iter(sequence_types)) if len(sequence_types) == 1 else None
                        ),
                    )
                    return preflight._dynamic_join_with_guarded_origin(source_bindings, result)
                value_lists = [binding.values for binding in bindings]
                if all(values is not None for values in value_lists):
                    concrete_value_lists = [values for values in value_lists if values is not None]
                    if all(
                        len(values) == len(concrete_value_lists[0])
                        for values in concrete_value_lists
                    ):
                        values = tuple(
                            _join_dynamic_bindings(tuple(joined_values))
                            for joined_values in zip(*concrete_value_lists, strict=True)
                        )
                        result = _dynamic_mapping_binding(items, values)
                        return preflight._dynamic_join_with_guarded_origin(source_bindings, result)
    if all(
        (binding.kind == "source_function" and binding.origin_name is not None)
        or (
            binding.kind
            in {"source_method", "source_code", "reconstructed_function", "source_closure"}
            and binding.code_origin is not None
        )
        for binding in bindings
    ):
        return preflight._dynamic_join_with_guarded_origin(
            source_bindings, _dynamic_union_binding(bindings)
        )
    guarded_names = {
        binding.name
        for binding in bindings
        if binding.name is not None
        and (
            binding.guarded
            or (binding.kind != "string" and binding.name in _DYNAMIC_IMPORT_GUARDED_ROOTS)
            or binding.kind == "ambiguous"
        )
    }
    if len(guarded_names) == 1:
        result = _DynamicImportBinding("ambiguous", next(iter(guarded_names)), guarded=True)
        return preflight._dynamic_join_with_guarded_origin(source_bindings, result)
    if any(binding.guarded or binding.kind == "ambiguous" for binding in bindings):
        return preflight._dynamic_join_with_guarded_origin(source_bindings, _DYNAMIC_AMBIGUOUS)
    return preflight._dynamic_join_with_guarded_origin(
        source_bindings, _dynamic_union_binding(bindings)
    )


def _dynamic_sequence_binding(
    items: Sequence[_DynamicImportBinding] | None,
    *,
    kind: Literal["sequence", "iterable"] = "sequence",
    guarded: bool = False,
    component_names: tuple[str | None, ...] | None = None,
    sequence_type: Literal["list", "tuple"] | None = None,
    erased_members: Sequence[_DynamicImportBinding] = (),
) -> _DynamicImportBinding:
    """Retain actual member origins when finite sequence shape is unavailable."""
    from tools.quality.validation import decomposition_preflight as preflight

    materialized = tuple(items) if items is not None else None
    has_guarded_item = any(item.guarded or item.kind == "ambiguous" for item in materialized or ())
    result = _DynamicImportBinding(
        kind,
        guarded=guarded or has_guarded_item,
        items=materialized,
        component_names=component_names,
        immutable=sequence_type == "tuple",
        sequence_type=sequence_type,
    )
    return (
        preflight._dynamic_join_with_guarded_origin(erased_members, result)
        if erased_members
        else result
    )


def _dynamic_union_binding(
    bindings: Sequence[_DynamicImportBinding],
    *,
    component_names: tuple[str | None, ...] | None = None,
    origin_name: str | None = None,
) -> _DynamicImportBinding:
    """Represent a bounded finite set of possible abstract values."""
    from tools.quality.validation import decomposition_preflight as preflight

    source_bindings = tuple(bindings)
    flattened: list[_DynamicImportBinding] = []
    for binding in source_bindings:
        candidates = (
            binding.items if binding.kind == "union" and binding.items is not None else (binding,)
        )
        for candidate in candidates:
            if candidate not in flattened:
                flattened.append(candidate)

    registry_members = [item for item in flattened if item.module_registry_origins]

    def retain_registry_projection(value: _DynamicImportBinding) -> _DynamicImportBinding:
        if not registry_members:
            return value
        registry_origins = {
            origin for item in registry_members for origin in item.module_registry_origins
        }
        registry_complete = len(registry_members) == len(flattened) and all(
            item.module_registry_complete for item in registry_members
        )
        registry_names = (
            None
            if not registry_complete
            or any(item.module_registry_names is None for item in registry_members)
            else tuple(
                sorted(
                    {name for item in registry_members for name in item.module_registry_names or ()}
                )
            )
        )
        return replace(
            value,
            module_registry_origins=tuple(sorted(registry_origins)),
            module_registry_names=registry_names,
            module_registry_complete=registry_complete,
        )

    if not flattened:
        return preflight._dynamic_join_with_guarded_origin(source_bindings, _DYNAMIC_UNKNOWN)
    if len(flattened) == 1:
        result = replace(
            flattened[0],
            component_names=component_names or flattened[0].component_names,
            origin_name=origin_name or flattened[0].origin_name,
        )
        return preflight._dynamic_join_with_guarded_origin(
            source_bindings,
            retain_registry_projection(result),
        )
    if len(flattened) > _DYNAMIC_COMPREHENSION_VALUE_LIMIT:
        result = (
            _DYNAMIC_AMBIGUOUS
            if any(item.guarded or item.kind == "ambiguous" for item in flattened)
            else _DYNAMIC_UNKNOWN
        )
        return preflight._dynamic_join_with_guarded_origin(
            source_bindings,
            retain_registry_projection(result),
        )
    if any(item.kind in {"unknown", "ambiguous"} for item in flattened):
        result = (
            _DYNAMIC_AMBIGUOUS
            if any(item.guarded or item.kind == "ambiguous" for item in flattened)
            else _DYNAMIC_UNKNOWN
        )
        return preflight._dynamic_join_with_guarded_origin(
            source_bindings,
            retain_registry_projection(result),
        )
    result = _DynamicImportBinding(
        "union",
        guarded=any(item.guarded for item in flattened),
        items=tuple(flattened),
        component_names=component_names,
        origin_name=origin_name,
    )
    return preflight._dynamic_join_with_guarded_origin(
        source_bindings,
        retain_registry_projection(result),
    )


def _dynamic_binding_alternatives(
    binding: _DynamicImportBinding,
) -> tuple[_DynamicImportBinding, ...] | None:
    if _dynamic_key_is_exact(binding):
        return (replace(binding, component_names=None, origin_name=None),)
    if binding.kind == "source_function":
        return (binding,) if binding.origin_name is not None else None
    if binding.kind == "union":
        return binding.items
    if binding.kind in {"unknown", "ambiguous"}:
        return None
    if binding.kind == "sequence" and binding.items is not None:
        if all(_dynamic_binding_is_exact(item) for item in binding.items):
            return (replace(binding, component_names=None, origin_name=None),)
    if binding.kind == "string" and binding.name is not None:
        return (replace(binding, component_names=None, origin_name=None),)
    if binding.kind in {
        "other",
        "boolean",
        "type",
        "module",
        "callable",
        "namespace",
    }:
        return (replace(binding, component_names=None, origin_name=None),)
    return None


def _dynamic_binding_is_exact(binding: _DynamicImportBinding) -> bool:
    if binding.kind in {"unknown", "ambiguous"}:
        return False
    if _dynamic_key_is_exact(binding):
        return True
    if binding.kind == "union":
        return binding.items is not None and all(
            _dynamic_binding_is_exact(item) for item in binding.items
        )
    if binding.kind == "sequence":
        return binding.items is not None and all(
            _dynamic_binding_is_exact(item) for item in binding.items
        )
    if binding.kind == "mapping":
        return (
            binding.items is not None
            and binding.values is not None
            and all(_dynamic_binding_is_exact(item) for item in (*binding.items, *binding.values))
        )
    if binding.kind == "string":
        return binding.name is not None
    if binding.kind == "source_function":
        return binding.origin_name is not None
    return binding.kind in {"other", "boolean", "type", "module", "callable", "namespace"}


def _dynamic_bindings_may_equal(
    left: _DynamicImportBinding,
    right: _DynamicImportBinding,
) -> bool:
    """Return whether two bounded values can denote the same mapping key."""
    if left.kind == "union":
        return left.items is None or any(
            _dynamic_bindings_may_equal(item, right) for item in left.items
        )
    if right.kind == "union":
        return right.items is None or any(
            _dynamic_bindings_may_equal(left, item) for item in right.items
        )
    if left.kind in {"unknown", "ambiguous"} or right.kind in {"unknown", "ambiguous"}:
        return True
    if left.kind != right.kind:
        return False
    if left.kind == "sequence":
        if left.items is None or right.items is None:
            return True
        return len(left.items) == len(right.items) and all(
            _dynamic_bindings_may_equal(left_item, right_item)
            for left_item, right_item in zip(left.items, right.items, strict=True)
        )
    if left.kind == "string":
        return left.name == right.name
    if left.kind in {"module", "callable", "type"}:
        return left.name == right.name
    if left.kind == "source_function":
        return left.origin_name == right.origin_name
    if left.kind == "boolean":
        return left.boolean == right.boolean
    return left.kind == "other"


def _dynamic_value_is_safe_hashable_literal(value: object) -> bool:
    """Return whether value is a closed builtin hashable literal, without user code."""
    scalar_types = (str, bytes, int, float, complex, bool, type(None))
    if type(value) is tuple:
        if not all(_dynamic_value_is_safe_hashable_literal(item) for item in value):
            return False
    elif type(value) not in scalar_types and value is not Ellipsis:
        return False
    try:
        hash(value)
    except TypeError:
        return False
    return True


def _dynamic_ast_literal_key_value(node: ast.AST) -> tuple[bool, object | None]:
    """Read one exact builtin hashable literal from AST without evaluating source."""
    try:
        value: object = ast.literal_eval(node)
    except (MemoryError, RecursionError, SyntaxError, TypeError, ValueError):
        return False, None
    if not _dynamic_value_is_safe_hashable_literal(value):
        return False, None
    return True, value


def _dynamic_binding_literal_key_value(
    binding: _DynamicImportBinding,
) -> tuple[bool, object | None]:
    """Return an exact literal key carried by an abstract source binding."""
    if binding.literal_key_known:
        if _dynamic_value_is_safe_hashable_literal(binding.literal_key):
            return True, binding.literal_key
        return False, None
    if binding.kind == "string" and binding.name is not None:
        return True, binding.name
    if (
        binding.kind == "sequence"
        and binding.sequence_type == "tuple"
        and binding.immutable
        and binding.items is not None
    ):
        values: list[object] = []
        for item in binding.items:
            item_known, item_value = _dynamic_binding_literal_key_value(item)
            if not item_known:
                return False, None
            values.append(item_value)
        literal = tuple(values)
        if _dynamic_value_is_safe_hashable_literal(literal):
            return True, literal
    return False, None


def _dynamic_binding_is_same_module_namespace_refinement(
    before: _DynamicImportBinding,
    after: _DynamicImportBinding,
) -> bool:
    """Recognize namespace provenance added while resolving the same module value."""
    if before.kind != "module" or before.name is None or after.kind != "module":
        return False
    if before.name != after.name:
        return False
    refined_origins = tuple(sorted(set(before.namespace_origins) | {before.name}))
    return after == replace(before, namespace_origins=refined_origins)


def _dynamic_binding_is_proven_nonimporter(binding: _DynamicImportBinding) -> bool:
    """Prove a bounded builtin value cannot carry a dynamic importer."""
    if binding.guarded or binding.kind == "ambiguous" or _dynamic_has_guarded_payload(binding):
        return False
    if binding.kind in {
        "string",
        "boolean",
        "none",
        "builtin_int",
        "builtin_float",
        "builtin_bytes",
        "builtin_str",
        "pathlib_path",
        "os_stat_result",
        "argument_parser",
        "type",
    }:
        return True
    if (
        binding.kind == "other"
        and binding.origin_name is not None
        and binding.origin_name.startswith("polisyos.")
    ):
        return True
    literal_known, _ = _dynamic_binding_literal_key_value(binding)
    if literal_known:
        return True
    if binding.kind in {"sequence", "iterable"} and binding.items is not None:
        return all(_dynamic_binding_is_proven_nonimporter(item) for item in binding.items)
    if binding.kind in {"sequence", "iterable"} and binding.element is not None:
        return _dynamic_binding_is_proven_nonimporter(binding.element)
    if binding.kind == "mapping" and binding.items is not None and binding.values is not None:
        return all(
            _dynamic_binding_is_proven_nonimporter(item)
            for item in (*binding.items, *binding.values)
        )
    if binding.kind == "union" and binding.items is not None:
        return all(_dynamic_binding_is_proven_nonimporter(item) for item in binding.items)
    if (
        binding.kind == "object"
        and binding.name == "argparse.Namespace"
        and binding.items is not None
        and binding.values is not None
    ):
        return all(
            _dynamic_binding_is_proven_nonimporter(item)
            for item in (*binding.items, *binding.values)
        )
    return False


def _dynamic_key_is_exact(binding: _DynamicImportBinding) -> bool:
    """Return whether a finite registry key has a fully known hashable value."""
    return _dynamic_binding_literal_key_value(binding)[0]


def _dynamic_keys_equal_exact(
    left: _DynamicImportBinding,
    right: _DynamicImportBinding,
) -> bool:
    """Compare exact finite keys using Python's builtin value equality semantics."""
    left_known, left_value = _dynamic_binding_literal_key_value(left)
    right_known, right_value = _dynamic_binding_literal_key_value(right)
    return left_known and right_known and left_value == right_value


def _dynamic_mapping_keys_may_match(
    left: _DynamicImportBinding,
    right: _DynamicImportBinding,
) -> bool:
    """Match exact mapping keys precisely and retain conservative abstract matching."""
    if _dynamic_key_is_exact(left) and _dynamic_key_is_exact(right):
        return _dynamic_keys_equal_exact(left, right)
    return _dynamic_bindings_may_equal(left, right)


def _dynamic_mapping_binding(
    keys: Sequence[_DynamicImportBinding] | None,
    values: Sequence[_DynamicImportBinding] | None,
    *,
    guarded: bool = False,
    immutable: bool = False,
    erased_members: Sequence[_DynamicImportBinding] = (),
) -> _DynamicImportBinding:
    """Retain actual member origins when finite mapping shape is unavailable."""
    from tools.quality.validation import decomposition_preflight as preflight

    materialized_keys = tuple(keys) if keys is not None else None
    materialized_values = tuple(values) if values is not None else None
    members = tuple(materialized_keys or ()) + tuple(materialized_values or ())
    if (
        materialized_keys is not None
        and materialized_values is not None
        and max(len(materialized_keys), len(materialized_values))
        > _DYNAMIC_COMPREHENSION_VALUE_LIMIT
    ):
        materialized_keys = None
        materialized_values = None
        erased_members = (*erased_members, *members)
    result = _DynamicImportBinding(
        "mapping",
        guarded=guarded or any(item.guarded or item.kind == "ambiguous" for item in members),
        items=materialized_keys,
        values=materialized_values,
        immutable=immutable,
    )
    return (
        preflight._dynamic_join_with_guarded_origin(erased_members, result)
        if erased_members
        else result
    )


def _dynamic_normalize_literal_mapping_binding(
    mapping: _DynamicImportBinding,
    *,
    immutable: bool = False,
) -> _DynamicImportBinding:
    """Collapse source-known literal keys with Python dict insertion semantics."""
    from tools.quality.validation import decomposition_preflight as preflight

    def unresolved_shape() -> _DynamicImportBinding:
        if immutable:
            unresolved = _dynamic_unresolved_importer_binding(("unproven-immutable-mapping-keys",))
            return preflight._dynamic_join_with_guarded_origin((mapping,), unresolved)
        return preflight._dynamic_unknown_projection(mapping)

    if mapping.kind != "mapping" or mapping.items is None or mapping.values is None:
        return unresolved_shape()
    if len(mapping.items) != len(mapping.values):
        return unresolved_shape()

    effective_keys: list[_DynamicImportBinding] = []
    effective_values: list[_DynamicImportBinding] = []
    key_indexes: dict[object, int] = {}
    for key, value in zip(mapping.items, mapping.values, strict=True):
        key_known, key_value = _dynamic_binding_literal_key_value(key)
        if not key_known:
            return unresolved_shape()
        if key_value in key_indexes:
            # Python dict equality lets True/1 and equal tuple components collide.
            # Updating a key replaces its value while retaining the first key's
            # object and insertion position.
            effective_values[key_indexes[key_value]] = value
        else:
            key_indexes[key_value] = len(effective_keys)
            effective_keys.append(key)
            effective_values.append(value)
    return _dynamic_mapping_binding(
        effective_keys,
        effective_values,
        guarded=mapping.guarded,
        immutable=immutable,
    )


def _dynamic_immutable_literal_mapping_binding(
    mapping: _DynamicImportBinding,
) -> _DynamicImportBinding:
    """Normalize a source-exact immutable mapping with Python literal-key semantics."""
    return _dynamic_normalize_literal_mapping_binding(mapping, immutable=True)
