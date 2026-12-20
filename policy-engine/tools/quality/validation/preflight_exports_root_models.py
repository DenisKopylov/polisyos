"""Selected-source helpers for the decomposition preflight: provide bounded root-model summaries."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from typing import TYPE_CHECKING

from tools.quality.validation.decomposition_preflight_scope_bindings import (
    _scope_local_bindings,
)

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight


class _DynamicImportRootModels:
    """Provide bounded root-model summaries."""

    def _source_static_json_schema_value(
        self,
        module: str,
        node: ast.AST,
        environment: Mapping[str, preflight._DynamicImportBinding],
    ) -> tuple[bool, object | None]:
        """Resolve bounded JSON literals and exact source constants without execution."""
        from tools.quality.validation import decomposition_preflight as preflight

        if sum(1 for _ in ast.walk(node)) > 4096:
            return False, None
        remaining = [4096]

        def resolve(current: ast.AST, depth: int) -> tuple[bool, object | None]:
            remaining[0] -= 1
            if remaining[0] < 0 or depth > 32:
                return False, None
            if isinstance(current, ast.Constant):
                value = current.value
                if value is None or type(value) in {bool, int, float, str}:
                    return True, value
                return False, None
            if isinstance(current, ast.Name):
                binding = environment.get(current.id)
                if binding is None:
                    return False, None
                known, value = preflight._dynamic_binding_literal_key_value(binding)
                if known and (value is None or type(value) in {bool, int, float, str}):
                    return True, value
                return False, None
            if isinstance(current, ast.Dict):
                resolved: dict[str, object] = {}
                for key_node, value_node in zip(current.keys, current.values, strict=True):
                    if key_node is None:
                        return False, None
                    key_known, key = resolve(key_node, depth + 1)
                    value_known, value = resolve(value_node, depth + 1)
                    if not key_known or type(key) is not str or not value_known:
                        return False, None
                    resolved[key] = value
                return True, resolved
            if isinstance(current, ast.List | ast.Tuple):
                items: list[object] = []
                for child in current.elts:
                    known, value = resolve(child, depth + 1)
                    if not known:
                        return False, None
                    items.append(value)
                return True, items
            return False, None

        return resolve(node, 0)

    def _source_pydantic_json_schema_metadata(
        self,
        module: str,
        class_node: ast.ClassDef,
        environment: Mapping[str, preflight._DynamicImportBinding],
        metadata: ast.AST,
    ) -> bool:
        """Prove one annotation metadata item changes JSON Schema only."""
        if (
            not isinstance(metadata, ast.Call)
            or not isinstance(metadata.func, ast.Name)
            or metadata.func.id != "WithJsonSchema"
            or self._source_import_identity(
                module,
                "WithJsonSchema",
                before_statement=class_node,
            )
            != "pydantic.WithJsonSchema"
            or len(metadata.args) != 1
            or not isinstance(metadata.args[0], ast.Dict)
        ):
            return False
        schema_known, schema = self._source_static_json_schema_value(
            module,
            metadata.args[0],
            environment,
        )
        if not schema_known or type(schema) is not dict:
            return False
        modes: list[str | None] = []
        for keyword in metadata.keywords:
            if keyword.arg != "mode" or not isinstance(keyword.value, ast.Constant):
                return False
            if keyword.value.value not in {"validation", "serialization", None}:
                return False
            modes.append(keyword.value.value)
        return len(modes) <= 1

    def _source_pydantic_schema_callback(
        self,
        module: str,
        class_node: ast.ClassDef,
        statement: ast.stmt,
    ) -> ast.FunctionDef | None:
        """Resolve the definition registered by an exact schema-only ConfigDict call."""
        if (
            not isinstance(statement, ast.Assign)
            or len(statement.targets) != 1
            or not isinstance(statement.targets[0], ast.Name)
            or statement.targets[0].id != "model_config"
            or not isinstance(statement.value, ast.Call)
            or not isinstance(statement.value.func, ast.Name)
            or statement.value.func.id != "ConfigDict"
            or not self._source_class_import_identity(
                module,
                class_node,
                "ConfigDict",
                statement,
                "pydantic.ConfigDict",
            )
            or statement.value.args
            or len(statement.value.keywords) != 1
            or statement.value.keywords[0].arg != "json_schema_extra"
            or not isinstance(statement.value.keywords[0].value, ast.Name)
        ):
            return None
        callback = statement.value.keywords[0].value.id
        callback_environment = self._module_environment(
            module,
            (),
            before_statement=class_node,
        )
        binding = callback_environment.get(callback) if callback_environment is not None else None
        tree = self._module_tree(module)
        if (
            binding is None
            or binding.kind != "other"
            or binding.origin_name != f"{module}.{callback}"
            or tree is None
            or not self._source_class_name_is_unshadowed(
                module,
                class_node,
                callback,
                before_statement=statement,
            )
        ):
            return None
        callback_functions = [
            (index, node)
            for index, node in enumerate(tree.body)
            if isinstance(node, ast.FunctionDef) and node.name == callback
        ]
        class_index = next(
            (index for index, node in enumerate(tree.body) if node is class_node),
            None,
        )
        if len(callback_functions) != 1 or class_index is None:
            return None
        callback_index, callback_definition = callback_functions[0]
        if callback_index >= class_index or callback_definition.decorator_list:
            return None
        return callback_definition

    def _source_pydantic_root_model_str_argument(
        self,
        module: str,
        class_node: ast.ClassDef,
        argument: ast.AST,
        environment: Mapping[str, preflight._DynamicImportBinding],
    ) -> bool:
        """Prove a RootModel argument is builtin str or JSON-Schema-only Annotated[str]."""
        if isinstance(argument, ast.Name):
            return argument.id == "str" and argument.id not in environment
        if (
            not isinstance(argument, ast.Subscript)
            or not isinstance(argument.value, ast.Name)
            or argument.value.id != "Annotated"
            or self._source_import_identity(
                module,
                "Annotated",
                before_statement=class_node,
            )
            != "typing.Annotated"
        ):
            return False
        items = argument.slice.elts if isinstance(argument.slice, ast.Tuple) else (argument.slice,)
        return (
            len(items) >= 2
            and isinstance(items[0], ast.Name)
            and items[0].id == "str"
            and items[0].id not in environment
            and all(
                self._source_pydantic_json_schema_metadata(
                    module,
                    class_node,
                    environment,
                    metadata,
                )
                for metadata in items[1:]
            )
        )

    def _source_pydantic_classvar_string(
        self,
        module: str,
        class_node: ast.ClassDef,
        module_environment: Mapping[str, preflight._DynamicImportBinding],
        statement: ast.AnnAssign,
    ) -> bool:
        """Recognize the actual string ClassVar declaration without local shadowing."""
        annotation = statement.annotation
        return (
            isinstance(statement.target, ast.Name)
            and statement.target.id == "prefix"
            and isinstance(annotation, ast.Subscript)
            and isinstance(annotation.value, ast.Name)
            and annotation.value.id == "ClassVar"
            and isinstance(annotation.slice, ast.Name)
            and annotation.slice.id == "str"
            and "str" not in module_environment
            and self._source_class_import_identity(
                module,
                class_node,
                "ClassVar",
                statement,
                "typing.ClassVar",
            )
            and self._source_class_name_is_unshadowed(
                module,
                class_node,
                "str",
                before_statement=statement,
            )
            and (
                statement.value is None
                or (
                    isinstance(statement.value, ast.Constant)
                    and isinstance(statement.value.value, str)
                )
            )
        )

    def _source_class_constant_string_attribute(
        self,
        source_name: str,
        attribute: str,
    ) -> preflight._DynamicImportBinding | None:
        """Resolve only a stable literal string ClassVar on its owning source class."""
        from tools.quality.validation import decomposition_preflight as preflight

        if attribute != "prefix" or source_name in self.invalidated_source_classes:
            return None
        module, separator, _ = source_name.rpartition(".")
        if not separator or not self._has_module(module):
            return None
        module_environment = self._module_environment(module, ())
        if module_environment is None:
            return None
        definition = self._source_class_definition(
            source_name,
            current_module=module,
            current_environment=module_environment,
            stack=(),
        )
        if definition is None:
            return None
        _, class_node, _ = definition
        class_environment = self._module_environment(
            module,
            (),
            before_statement=class_node,
        )
        if class_environment is None:
            return None
        declarations = [
            (index, statement)
            for index, statement in enumerate(class_node.body)
            if isinstance(statement, ast.AnnAssign)
            and isinstance(statement.target, ast.Name)
            and statement.target.id == attribute
        ]
        if len(declarations) != 1:
            return None
        declaration_index, declaration = declarations[0]
        if (
            not self._source_pydantic_classvar_string(
                module,
                class_node,
                class_environment,
                declaration,
            )
            or not isinstance(declaration.value, ast.Constant)
            or not isinstance(declaration.value.value, str)
        ):
            return None
        for statement in class_node.body[declaration_index + 1 :]:
            bound_names, _, _ = _scope_local_bindings((statement,))
            if attribute in bound_names:
                return None
        return preflight._dynamic_string_binding(declaration.value.value)

    def _source_class_builtin_is_unshadowed(
        self,
        module: str,
        module_environment: Mapping[str, preflight._DynamicImportBinding],
        class_node: ast.ClassDef,
        name: str,
        statement: ast.stmt,
    ) -> bool:
        """Require a builtin decorator name to be unbound in both active namespaces."""
        return name not in module_environment and self._source_class_name_is_unshadowed(
            module,
            class_node,
            name,
            before_statement=statement,
        )

    def _source_pydantic_root_model_candidate(self, source_name: str) -> bool:
        """Identify source classes whose unproved RootModel value must stay unresolved."""
        source_module, separator, class_name = source_name.rpartition(".")
        if not separator or not self._has_module(source_module):
            return False
        tree = self._module_tree(source_module)
        if tree is None:
            return False
        definitions = [
            node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name
        ]
        if len(definitions) != 1:
            return False
        return any(
            isinstance(base, ast.Subscript)
            and isinstance(base.value, ast.Name)
            and base.value.id == "RootModel"
            for base in definitions[0].bases
        )

    def _source_pydantic_root_model_class_effects_are_safe(
        self,
        source_name: str,
    ) -> bool:
        """Require source callbacks and methods to preserve their protected model identity."""
        from tools.quality.validation import decomposition_preflight as preflight

        if source_name in self.invalidated_source_classes:
            return False
        cached = self._source_root_model_effects.get(source_name)
        if cached is not None:
            return cached
        if source_name in self._source_root_model_effects_in_progress:
            return False
        self._source_root_model_effects_in_progress.add(source_name)
        try:
            safe = self._source_pydantic_root_model_class_effects_are_safe_uncached(source_name)
        except preflight.DynamicImportCollectionError:
            safe = False
        finally:
            self._source_root_model_effects_in_progress.discard(source_name)
        self._source_root_model_effects[source_name] = safe
        return safe

    def _source_pydantic_root_model_class_effects_are_safe_uncached(
        self,
        source_name: str,
    ) -> bool:
        """Run accepted callbacks with the actual source class as a protected argument."""
        from tools.quality.validation import decomposition_preflight as preflight

        module, separator, class_name = source_name.rpartition(".")
        if not separator or not self._has_module(module):
            return False
        source_path = self.module_paths.get(module)
        tree = self._module_tree(module)
        if source_path is None or tree is None:
            return False
        class_definitions = [
            statement
            for statement in tree.body
            if isinstance(statement, ast.ClassDef) and statement.name == class_name
        ]
        if len(class_definitions) != 1:
            return False
        class_node = class_definitions[0]
        schema_callbacks: dict[ast.Call, ast.FunctionDef] = {}
        for statement in class_node.body:
            if not isinstance(statement, ast.Assign) or not isinstance(statement.value, ast.Call):
                continue
            callback = self._source_pydantic_schema_callback(module, class_node, statement)
            if callback is None:
                continue
            positional = (*callback.args.posonlyargs, *callback.args.args)
            if (
                len(positional) != 2
                or callback.args.vararg is not None
                or callback.args.kwarg is not None
                or callback.args.kwonlyargs
                or callback.args.defaults
                or callback.args.kw_defaults
            ):
                return False
            schema_callbacks[statement.value] = callback

        # An ordinary function can validate this model without becoming part of
        # its definition. Establish the eager namespace and registered callbacks
        # first. The inventory scanner still visits every deferred function body.
        scanner = preflight._DynamicImportSourceScanner(
            source_path,
            relative_path=preflight._dynamic_source_label(source_path, repo_root=self.repo_root),
            source_bindings=self,
            source_context=self.source_context,
            root_model_schema_callbacks=schema_callbacks,
        )
        scanner.scan(tree)
        if not scanner._module_namespace_complete or source_name in self.invalidated_source_classes:
            return False
        scanner._source_root_model_string_classes.add(source_name)
        module_environment = scanner._module_environment
        class_binding = module_environment.get(class_name)
        if (
            class_binding is None
            or class_binding.kind != "other"
            or class_binding.origin_name != source_name
        ):
            return False

        for callback in schema_callbacks.values():
            schema, model = (*callback.args.posonlyargs, *callback.args.args)
            scanner._scan_function(
                callback,
                {},
                module_environment,
                return_bindings=[],
                parameter_bindings={
                    schema.arg: preflight._dynamic_mapping_binding((), ()),
                    model.arg: class_binding,
                },
            )
            if source_name in self.invalidated_source_classes:
                return False

        for statement in class_node.body:
            if not isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if isinstance(statement, ast.AsyncFunctionDef):
                return False
            positional = (*statement.args.posonlyargs, *statement.args.args)
            staticmethod = any(
                isinstance(decorator, ast.Name)
                and decorator.id == "staticmethod"
                and self._source_class_builtin_is_unshadowed(
                    module,
                    module_environment,
                    class_node,
                    "staticmethod",
                    statement,
                )
                for decorator in statement.decorator_list
            )
            parameters = {
                argument.arg: (
                    class_binding if index == 0 and not staticmethod else preflight._DYNAMIC_UNKNOWN
                )
                for index, argument in enumerate(positional)
            }
            for argument in (
                *statement.args.kwonlyargs,
                *((statement.args.vararg,) if statement.args.vararg else ()),
                *((statement.args.kwarg,) if statement.args.kwarg else ()),
            ):
                parameters[argument.arg] = preflight._DYNAMIC_UNKNOWN
            scanner._scan_function(
                statement,
                {},
                module_environment,
                return_bindings=[],
                parameter_bindings=parameters,
            )
            if source_name in self.invalidated_source_classes:
                return False
        return True

    def _source_pydantic_root_model_string(
        self,
        source_name: str,
    ) -> tuple[str, ast.ClassDef, Mapping[str, preflight._DynamicImportBinding]] | None:
        """Recognize an exact source class whose Pydantic root schema is builtin ``str``."""
        module = source_name.rpartition(".")[0]
        environment = self._module_environment(module, ())
        if environment is None:
            return None
        definition = self._source_class_definition(
            source_name,
            current_module=module,
            current_environment=environment,
            stack=(),
        )
        if definition is None:
            return None
        _, class_node, _ = definition
        class_environment = self._module_environment(
            module,
            (),
            before_statement=class_node,
        )
        if class_environment is None or class_node.decorator_list or class_node.keywords:
            return None
        if (
            self._source_import_identity(
                module,
                "RootModel",
                before_statement=class_node,
            )
            != "pydantic.RootModel"
        ):
            return None
        if "str" in class_environment:
            return None
        bases = [
            base
            for base in class_node.bases
            if isinstance(base, ast.Subscript)
            and isinstance(base.value, ast.Name)
            and base.value.id == "RootModel"
        ]
        if (
            len(class_node.bases) != 1
            or len(bases) != 1
            or not self._source_pydantic_root_model_str_argument(
                module,
                class_node,
                bases[0].slice,
                class_environment,
            )
        ):
            return None
        unsafe_overrides = {
            "__get_pydantic_core_schema__",
            "__get_pydantic_json_schema__",
            "__get_validators__",
            "__getattribute__",
            "__getattr__",
            "__init__",
            "__new__",
            "__setattr__",
            "model_construct",
            "model_post_init",
            "model_validate",
            "root",
        }
        for statement in class_node.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if statement.name in unsafe_overrides:
                    return None
                for decorator in statement.decorator_list:
                    decorated = decorator.func if isinstance(decorator, ast.Call) else decorator
                    if (
                        isinstance(decorated, ast.Name)
                        and decorated.id in {"classmethod", "staticmethod", "property"}
                        and self._source_class_builtin_is_unshadowed(
                            module,
                            class_environment,
                            class_node,
                            decorated.id,
                            statement,
                        )
                    ):
                        continue
                    if (
                        isinstance(decorator, ast.Call)
                        and isinstance(decorator.func, ast.Name)
                        and self._source_class_import_identity(
                            module,
                            class_node,
                            decorator.func.id,
                            statement,
                            "pydantic.field_validator",
                        )
                        and len(decorator.args) == 1
                        and isinstance(decorator.args[0], ast.Constant)
                        and decorator.args[0].value == "root"
                        and len(decorator.keywords) == 1
                        and decorator.keywords[0].arg == "mode"
                        and isinstance(decorator.keywords[0].value, ast.Constant)
                        and decorator.keywords[0].value.value == "before"
                    ):
                        # A before-validator still passes through the declared
                        # RootModel[str] core schema; after/wrap/plain validators
                        # can replace the value after that type check.
                        continue
                    return None
            if isinstance(statement, ast.AnnAssign):
                if isinstance(statement.target, ast.Name):
                    if statement.target.id == "root":
                        return None
                    if (
                        statement.target.id == "model_config"
                        and self._source_pydantic_schema_callback(module, class_node, statement)
                        is None
                    ):
                        return None
                    if statement.target.id == "prefix" and not (
                        self._source_pydantic_classvar_string(
                            module,
                            class_node,
                            class_environment,
                            statement,
                        )
                    ):
                        return None
            if isinstance(statement, ast.Assign):
                assigned_names = {
                    name
                    for target in statement.targets
                    for name in self._simple_target_names(target)
                }
                if assigned_names.intersection(unsafe_overrides):
                    return None
                if (
                    "model_config" in assigned_names
                    and self._source_pydantic_schema_callback(module, class_node, statement) is None
                ):
                    return None
        if self._source_class_has_effect(
            source_name,
            current_module=module,
            current_environment=environment,
            stack=(),
        ):
            return None
        if not self._source_pydantic_root_model_class_effects_are_safe(source_name):
            return None
        return module, class_node, environment

    def _source_pydantic_root_model_instance(
        self,
        source_name: str,
    ) -> preflight._DynamicImportBinding | None:
        """Bind Pydantic ``model_validate`` to the exact source root-model identity."""
        from tools.quality.validation import decomposition_preflight as preflight

        if self._source_pydantic_root_model_string(source_name) is None:
            return None
        base = preflight._DynamicImportBinding(
            "object", source_name, origin_name=source_name, items=(), values=()
        )
        return preflight._dynamic_source_object_field(base, "root", preflight._DYNAMIC_BUILTIN_STR)
