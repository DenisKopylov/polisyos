"""Resolve proven native protocols, reflection, and collection operations."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import replace
from types import NotImplementedType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight
    from tools.quality.validation.preflight_scan_source import _DynamicImportSourceScanner


def _native_call_binding(
    self: _DynamicImportSourceScanner,
    node: ast.Call,
    callee: preflight._DynamicImportBinding,
    argument_bindings: Sequence[preflight._DynamicImportBinding],
    environment: dict[str, preflight._DynamicImportBinding],
    scope_info: Mapping[str, set[str]],
) -> preflight._DynamicImportBinding | NotImplementedType:
    """Resolve native calls whose argument and receiver bindings establish their behavior."""
    from tools.quality.validation import decomposition_preflight as preflight

    if (
        callee.kind == "callable"
        and callee.name == "builtins.str.split"
        and callee.receiver is not None
    ):
        if (
            callee.receiver.kind not in {"string", "builtin_str"}
            or callee.receiver.guarded
            or callee.receiver.kind == "ambiguous"
            or len(node.args) > 2
            or any(isinstance(argument, ast.Starred) for argument in node.args)
            or any(keyword.arg is None for keyword in node.keywords)
        ):
            return preflight._DYNAMIC_AMBIGUOUS
        keyword_names = [keyword.arg for keyword in node.keywords]
        if len(keyword_names) != len(set(keyword_names)) or any(
            name not in {"sep", "maxsplit"} for name in keyword_names
        ):
            return preflight._DYNAMIC_AMBIGUOUS
        positional = argument_bindings[: len(node.args)]
        keyword_values = argument_bindings[len(node.args) :]
        if len(positional) != len(node.args) or len(keyword_values) != len(node.keywords):
            return preflight._DYNAMIC_AMBIGUOUS
        supplied: dict[str, preflight._DynamicImportBinding] = {}
        if positional:
            supplied["sep"] = positional[0]
        if len(positional) > 1:
            supplied["maxsplit"] = positional[1]
        for keyword, value in zip(node.keywords, keyword_values, strict=True):
            if keyword.arg in supplied:
                return preflight._DYNAMIC_AMBIGUOUS
            supplied[str(keyword.arg)] = value
        separator = supplied.get("sep")
        maxsplit = supplied.get("maxsplit")
        if separator is not None and separator.kind not in {
            "string",
            "builtin_str",
            "none",
        }:
            return preflight._DYNAMIC_AMBIGUOUS
        if maxsplit is not None and maxsplit.kind != "builtin_int":
            return preflight._DYNAMIC_AMBIGUOUS
        if any(value.guarded or value.kind == "ambiguous" for value in supplied.values()):
            return preflight._DYNAMIC_AMBIGUOUS
        return preflight._DynamicImportBinding(
            "sequence",
            "builtins.str.split",
            element=preflight._DYNAMIC_BUILTIN_STR,
        )
    if callee.kind == "callable" and callee.name == "pathlib.Path":
        if any(keyword.arg is None for keyword in node.keywords):
            return preflight._DYNAMIC_AMBIGUOUS
        for binding in argument_bindings:
            self._reject_guarded_escape(binding, node, "a pathlib.Path argument")
        if any(
            binding.kind not in {"pathlib_path", "string", "builtin_str"}
            for binding in argument_bindings
        ):
            return preflight._DYNAMIC_AMBIGUOUS
        return preflight._DYNAMIC_PATH
    if callee.kind == "callable" and callee.name == "tempfile.mkdtemp":
        if any(keyword.arg is None for keyword in node.keywords):
            return preflight._DYNAMIC_AMBIGUOUS
        allowed_keywords = {"suffix", "prefix", "dir"}
        if any(keyword.arg not in allowed_keywords for keyword in node.keywords):
            return preflight._DYNAMIC_AMBIGUOUS
        for binding in argument_bindings:
            self._reject_guarded_escape(binding, node, "a tempfile.mkdtemp argument")
        if any(
            binding.kind not in {"pathlib_path", "string", "builtin_str"}
            for binding in argument_bindings
        ):
            return preflight._DYNAMIC_AMBIGUOUS
        return preflight._DYNAMIC_BUILTIN_STR
    if callee.kind == "callable" and callee.name == "argparse.ArgumentParser":
        if any(keyword.arg is None for keyword in node.keywords):
            return preflight._DYNAMIC_AMBIGUOUS
        for binding in argument_bindings:
            self._reject_guarded_escape(binding, node, "an ArgumentParser argument")
        return preflight._DynamicImportBinding(
            "argument_parser",
            "argparse.ArgumentParser",
            origin_name=f"argparse:{self.relative_path}:{node.lineno}",
            items=(),
            values=(),
        )
    if (
        callee.kind == "callable"
        and callee.name == "argparse.ArgumentParser.add_argument"
        and callee.receiver is not None
    ):
        parser = callee.receiver
        for binding in argument_bindings:
            self._reject_guarded_escape(binding, node, "an argparse argument definition")
        keyword_bindings = {
            keyword.arg: argument_bindings[len(node.args) + index]
            for index, keyword in enumerate(node.keywords)
            if keyword.arg is not None
        }
        option_names = [
            binding.name
            for binding in argument_bindings[: len(node.args)]
            if binding.kind == "string" and binding.name is not None
        ]
        if len(option_names) != len(node.args) or not option_names:
            return replace(parser, guarded=True)
        dest_binding = keyword_bindings.get("dest")
        if dest_binding is not None:
            if dest_binding.kind != "string" or dest_binding.name is None:
                return replace(parser, guarded=True)
            destination = dest_binding.name
        else:
            option = next(
                (name for name in option_names if name.startswith("--")),
                option_names[0],
            )
            destination = option.lstrip("-").replace("-", "_")
        converter = keyword_bindings.get("type")
        action = keyword_bindings.get("action")
        default = keyword_bindings.get("default")
        if action is not None:
            if action.kind != "string" or action.name is None:
                field_binding = preflight._DYNAMIC_AMBIGUOUS
            elif action.name in {"store_true", "store_false"}:
                field_binding = preflight._DynamicImportBinding("boolean")
            elif action.name == "count":
                field_binding = preflight._DYNAMIC_BUILTIN_INT
            elif action.name != "store":
                field_binding = preflight._DYNAMIC_AMBIGUOUS
            elif converter is not None:
                field_binding = {
                    "pathlib.Path": preflight._DYNAMIC_PATH,
                    "builtins.int": preflight._DYNAMIC_BUILTIN_INT,
                    "builtins.float": preflight._DYNAMIC_BUILTIN_FLOAT,
                    "builtins.str": preflight._DYNAMIC_BUILTIN_STR,
                    "builtins.bytes": preflight._DYNAMIC_BUILTIN_BYTES,
                }.get(converter.name or "", preflight._DYNAMIC_AMBIGUOUS)
            elif default is not None:
                field_binding = default
            else:
                field_binding = preflight._DYNAMIC_BUILTIN_STR
        elif converter is not None:
            field_binding = {
                "pathlib.Path": preflight._DYNAMIC_PATH,
                "builtins.int": preflight._DYNAMIC_BUILTIN_INT,
                "builtins.float": preflight._DYNAMIC_BUILTIN_FLOAT,
                "builtins.str": preflight._DYNAMIC_BUILTIN_STR,
                "builtins.bytes": preflight._DYNAMIC_BUILTIN_BYTES,
            }.get(converter.name or "", preflight._DYNAMIC_AMBIGUOUS)
        elif default is not None:
            field_binding = default
        else:
            field_binding = preflight._DYNAMIC_BUILTIN_STR
        fields = {
            key.name: value
            for key, value in zip(parser.items or (), parser.values or (), strict=True)
            if key.kind == "string" and key.name is not None
        }
        fields[destination] = (
            preflight._join_dynamic_bindings((fields[destination], field_binding))
            if destination in fields
            else field_binding
        )
        updated_parser = replace(
            parser,
            items=tuple(preflight._dynamic_string_binding(name) for name in sorted(fields)),
            values=tuple(fields[name] for name in sorted(fields)),
        )
        if parser.origin_name is not None:
            for name, value in tuple(environment.items()):
                if value.kind == "argument_parser" and value.origin_name == parser.origin_name:
                    environment[name] = updated_parser
        return preflight._DYNAMIC_OTHER
    if (
        callee.kind == "callable"
        and callee.name == "argparse.ArgumentParser.parse_args"
        and callee.receiver is not None
    ):
        parser = callee.receiver
        if node.args or node.keywords:
            return preflight._DYNAMIC_AMBIGUOUS
        return preflight._DynamicImportBinding(
            "object",
            "argparse.Namespace",
            guarded=parser.guarded,
            items=parser.items,
            values=parser.values,
        )
    if callee.kind in {"callable", "type"} and callee.name in {
        "builtins.int",
        "builtins.float",
        "builtins.str",
        "builtins.bytes",
        "builtins.bool",
    }:
        if len(argument_bindings) != 1 or node.keywords:
            return preflight._DYNAMIC_AMBIGUOUS
        argument = argument_bindings[0]
        for binding in argument_bindings:
            self._reject_guarded_escape(binding, node, "a builtin conversion argument")
        result = {
            "builtins.int": preflight._DYNAMIC_BUILTIN_INT,
            "builtins.float": preflight._DYNAMIC_BUILTIN_FLOAT,
            "builtins.str": preflight._DYNAMIC_BUILTIN_STR,
            "builtins.bytes": preflight._DYNAMIC_BUILTIN_BYTES,
            "builtins.bool": preflight._DynamicImportBinding("boolean"),
        }[callee.name]
        if argument.kind not in {
            "string",
            "builtin_str",
            "builtin_int",
            "builtin_float",
            "builtin_bytes",
            "pathlib_path",
            "boolean",
            "other",
        }:
            return preflight._DYNAMIC_AMBIGUOUS
        return preflight._dynamic_join_with_guarded_origin((argument,), result)
    if (
        callee.kind == "callable"
        and callee.name is not None
        and callee.name.startswith("pathlib.Path.")
    ):
        method = callee.name.removeprefix("pathlib.Path.")
        expected = preflight._DYNAMIC_PATH_METHOD_ARGUMENTS.get(method)
        if (
            expected is None
            or callee.receiver is None
            or len(node.args) != len(expected)
            or any(keyword.arg is None for keyword in node.keywords)
        ):
            return preflight._DYNAMIC_AMBIGUOUS
        allowed_keywords = preflight._DYNAMIC_PATH_METHOD_KEYWORDS.get(method, {})
        keyword_bindings = {
            keyword.arg: argument_bindings[len(node.args) + index]
            for index, keyword in enumerate(node.keywords)
            if keyword.arg is not None
        }
        if any(keyword not in allowed_keywords for keyword in keyword_bindings):
            return preflight._DYNAMIC_AMBIGUOUS
        for binding in argument_bindings:
            self._reject_guarded_escape(binding, node, "a pathlib.Path method argument")
        if any(
            binding.kind not in allowed
            for binding, allowed in zip(argument_bindings[: len(node.args)], expected, strict=True)
        ) or any(
            binding.kind not in allowed_keywords[keyword]
            for keyword, binding in keyword_bindings.items()
        ):
            return preflight._DYNAMIC_AMBIGUOUS
        return preflight._dynamic_join_with_guarded_origin(
            (callee.receiver, *argument_bindings),
            preflight._DYNAMIC_PATH_METHOD_RESULTS[method],
        )
    if callee.kind == "callable" and callee.name == "types.MappingProxyType":
        if len(argument_bindings) != 1 or node.keywords:
            if any(
                preflight._is_guarded_importer_binding(binding) for binding in argument_bindings
            ):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: MappingProxyType() receives "
                    "an unsupported importer-bearing mapping"
                )
            return preflight._DYNAMIC_UNKNOWN
        mapping = argument_bindings[0]
        if mapping.kind != "mapping":
            return preflight._DYNAMIC_AMBIGUOUS
        if not isinstance(node.args[0], ast.Dict) and not mapping.immutable:
            return preflight._dynamic_unknown_projection(mapping)
        return preflight._dynamic_immutable_literal_mapping_binding(mapping)
    if callee.kind == "callable" and callee.name == "builtins.getattr":
        if len(argument_bindings) < 2:
            return preflight._DYNAMIC_AMBIGUOUS
        module_binding = argument_bindings[0]
        if module_binding.kind in {"unknown", "ambiguous", "object", "other"}:
            self._source_code_opaque_effect = True
        attribute_binding = argument_bindings[1]
        if attribute_binding.kind == "string" and attribute_binding.name is not None:
            reflected = preflight._dynamic_attribute_binding(module_binding, attribute_binding.name)
            if self.source_bindings is not None:
                for module_name in {
                    binding.name
                    for binding in preflight._dynamic_binding_nodes(module_binding)
                    if binding.kind == "module" and binding.name is not None
                }:
                    reflected = self.source_bindings._module_namespace_effect_binding(
                        module_name,
                        attribute_binding.name,
                        reflected,
                    )
        else:
            candidate_origins = (
                set(preflight._dynamic_import_namespace_origins(module_binding))
                | set(preflight._dynamic_importer_origins(module_binding))
                | set(preflight._dynamic_unresolved_importer_origins(module_binding))
            )
            temporal_origins = preflight._dynamic_temporal_callable_origins(module_binding)
            if candidate_origins:
                reflected = preflight._dynamic_unresolved_importer_binding(tuple(candidate_origins))
            elif temporal_origins:
                reflected = replace(
                    preflight._DYNAMIC_AMBIGUOUS,
                    temporal_callable_origins=tuple(sorted(temporal_origins)),
                )
            else:
                reflected = preflight._DYNAMIC_OTHER
        if len(argument_bindings) > 2 and not reflected.guarded:
            reflected = preflight._join_dynamic_bindings((reflected, argument_bindings[2]))
        reflected = preflight._dynamic_join_with_guarded_origin(
            argument_bindings[:2],
            reflected,
            trusted_result=(
                attribute_binding.kind == "string"
                and attribute_binding.name is not None
                and not attribute_binding.guarded
            ),
        )
        if preflight._is_unresolved_importer_binding(reflected):
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: computed reflection has "
                "unresolved importer provenance"
            )
        return reflected
    if callee.kind == "callable" and callee.name in {
        "builtins.globals",
        "builtins.locals",
    }:
        if argument_bindings:
            return preflight._DYNAMIC_AMBIGUOUS
        if callee.name == "builtins.globals":
            return replace(
                preflight._dynamic_scope_mapping(
                    self._active_module_environment or self._module_environment,
                    scope_name="globals",
                ),
                globals_owner=self.module_name,
            )
        return preflight._dynamic_scope_mapping(environment, scope_name="locals")
    if callee.kind == "callable" and callee.name in {
        f"builtins.{name}" for name in preflight._DYNAMIC_ITERABLE_CONSTRUCTORS
    }:
        constructor = callee.name.removeprefix("builtins.")
        if len(argument_bindings) > 1 or node.keywords:
            if any(
                preflight._is_guarded_importer_binding(binding) for binding in argument_bindings
            ):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: {constructor}() receives an "
                    "unsupported importer-bearing argument shape"
                )
            return preflight._DYNAMIC_UNKNOWN
        if not argument_bindings:
            if constructor == "sorted":
                return preflight._DYNAMIC_UNKNOWN
            return preflight._dynamic_sequence_binding(
                (),
                kind="iterable" if constructor in {"set", "frozenset"} else "sequence",
                sequence_type=(
                    constructor
                    if constructor in {"list", "tuple"}
                    else "list"
                    if constructor == "sorted"
                    else None
                ),
            )
        iterable = argument_bindings[0]
        if iterable.kind in {"mapping", "namespace"}:
            # Iterating a mapping yields keys, not its importer-bearing values.
            items = iterable.items
        elif iterable.kind in {"sequence", "iterable"}:
            items = iterable.items
        elif iterable.kind == "string" and iterable.name is not None:
            items = tuple(
                preflight._dynamic_string_binding(character) for character in iterable.name
            )
        else:
            items = None
        if items is not None:
            result = preflight._dynamic_sequence_binding(
                items,
                kind="iterable" if constructor in {"set", "frozenset"} else "sequence",
                sequence_type=(
                    constructor
                    if constructor in {"list", "tuple"}
                    else "list"
                    if constructor == "sorted"
                    else None
                ),
            )
            return preflight._dynamic_join_with_guarded_origin(
                (iterable,),
                result,
                trusted_result=iterable.kind in {"mapping", "namespace"},
            )
        if preflight._is_guarded_importer_binding(iterable):
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: {constructor}() receives an "
                "unsupported importer-bearing iterable"
            )
        return preflight._dynamic_unknown_projection(iterable)
    if callee.kind == "callable" and callee.name in {
        f"builtins.{name}" for name in preflight._DYNAMIC_CAPABILITY_PREDICATES
    }:
        return preflight._DynamicImportBinding("boolean")
    if callee.kind == "type" and callee.name == "builtins.type":
        if len(argument_bindings) > 1 or node.keywords:
            if any(
                preflight._is_guarded_importer_binding(binding) for binding in argument_bindings
            ):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: type() receives an "
                    "unsupported importer-bearing argument shape"
                )
        return preflight._DYNAMIC_OTHER
    if callee.kind == "callable" and callee.name == "builtins.vars":
        if not node.args:
            return preflight._dynamic_scope_mapping(environment, scope_name="locals")
        namespace = argument_bindings[0]
        if any(
            self._has_current_stdlib_cache_wrapper(item)
            for item in preflight._dynamic_binding_nodes(namespace)
        ):
            # The native wrapper exposes a mutable instance namespace.
            self._invalidate_source_function_code((namespace,))
        if namespace.module_registry_origins:
            return preflight._DynamicImportBinding(
                "namespace",
                guarded=namespace.guarded,
                module_registry_origins=namespace.module_registry_origins,
                module_registry_names=namespace.module_registry_names,
            )
        if namespace.kind == "module" and namespace.name is not None:
            if namespace.name == "builtins":
                return preflight._dynamic_builtin_namespace_binding()
            if namespace.name == "sys":
                return preflight._dynamic_module_namespace_binding("sys")
            return preflight._dynamic_module_namespace_binding(namespace.name)
        if namespace.kind == "mapping":
            return namespace
        return preflight._dynamic_join_with_guarded_origin((namespace,), preflight._DYNAMIC_OTHER)
    if callee.kind == "callable" and callee.name == "mapping.get":
        receiver = callee.receiver
        if receiver is None or not argument_bindings:
            return preflight._DYNAMIC_AMBIGUOUS
        default = argument_bindings[1] if len(argument_bindings) > 1 else preflight._DYNAMIC_NONE
        reflected = preflight._dynamic_mapping_lookup(
            receiver, argument_bindings[0], default=default
        )
        reflected = self._module_registry_lookup_result(
            receiver,
            argument_bindings[0],
            reflected,
        )
        if preflight._is_unresolved_importer_binding(reflected):
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: reflective mapping lookup "
                "has unresolved importer provenance"
            )
        return reflected
    if callee.kind == "callable" and callee.name == "mapping.setdefault":
        receiver = callee.receiver
        if receiver is None or not argument_bindings:
            return preflight._DYNAMIC_AMBIGUOUS
        owner = self._module_namespace_owner(receiver, scope_info)
        if receiver.origin_name not in {"scope:globals", "scope:locals"} and owner is None:
            if preflight._is_guarded_importer_binding(receiver) or any(
                preflight._is_guarded_importer_binding(binding) for binding in argument_bindings
            ):
                raise preflight.DynamicImportCollectionError(
                    f"{self.relative_path}:{node.lineno}: reflective mapping setdefault "
                    "has unresolved importer provenance"
                )
            return preflight._DYNAMIC_OTHER
        key = argument_bindings[0]
        if key.kind != "string" or key.name is None or len(argument_bindings) > 2:
            raise preflight.DynamicImportCollectionError(
                f"{self.relative_path}:{node.lineno}: scope setdefault has an "
                "unresolved key or argument shape"
            )
        target_environment = (
            self._active_module_environment or self._module_environment
            if receiver.origin_name == "scope:globals"
            else environment
        )
        if owner is not None:
            if owner == self.module_name and key.name in target_environment:
                return target_environment[key.name]
            default = (
                argument_bindings[1] if len(argument_bindings) == 2 else preflight._DYNAMIC_OTHER
            )
            self._module_namespace_write(owner, key.name, default)
            return default
        if key.name in target_environment:
            return target_environment[key.name]
        default = argument_bindings[1] if len(argument_bindings) == 2 else preflight._DYNAMIC_OTHER
        target_environment[key.name] = default
        return default
    if callee.kind == "callable" and callee.name == "mapping.pop":
        receiver = callee.receiver
        if receiver is None or not argument_bindings:
            return preflight._DYNAMIC_AMBIGUOUS
        default = argument_bindings[1] if len(argument_bindings) > 1 else preflight._DYNAMIC_OTHER
        reflected = preflight._dynamic_mapping_lookup(
            receiver, argument_bindings[0], default=default
        )
        owner = self._module_namespace_owner(receiver, scope_info)
        if owner is not None:
            key = argument_bindings[0]
            key_known, key_value = preflight._dynamic_binding_literal_key_value(key)
            self._module_namespace_write(
                owner,
                key_value if key_known and isinstance(key_value, str) else None,
                None,
            )
        return reflected
    if callee.kind == "callable" and callee.name in {
        "mapping.values",
        "mapping.keys",
        "mapping.items",
    }:
        receiver = callee.receiver
        if receiver is None:
            return preflight._DYNAMIC_AMBIGUOUS
        if callee.name == "mapping.values":
            result = preflight._dynamic_sequence_binding(
                receiver.values,
                kind="iterable",
                guarded=receiver.guarded,
            )
            return preflight._dynamic_join_with_guarded_origin((receiver,), result)
        if callee.name == "mapping.keys":
            result = preflight._dynamic_sequence_binding(
                receiver.items,
                kind="iterable",
            )
            return preflight._dynamic_join_with_guarded_origin(
                (receiver,), result, trusted_result=True
            )
        keys = receiver.items
        values = receiver.values
        if keys is None or values is None:
            return preflight._dynamic_join_with_guarded_origin(
                (receiver,), preflight._DYNAMIC_UNKNOWN
            )
        pairs = tuple(
            preflight._dynamic_sequence_binding((key, value))
            for key, value in zip(keys, values, strict=True)
        )
        result = preflight._dynamic_sequence_binding(
            pairs,
            kind="iterable",
            guarded=receiver.guarded,
        )
        return preflight._dynamic_join_with_guarded_origin((receiver,), result)
    return NotImplemented
