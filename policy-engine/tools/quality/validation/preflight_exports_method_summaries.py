"""Selected-source helpers for the decomposition preflight: provide source method summaries."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from tools.quality.validation.decomposition_preflight_scope_bindings import (
    _future_annotations_enabled,
)

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight


class _DynamicImportMethodSummaries:
    """Provide source method summaries."""

    def source_method_definition(
        self,
        source_name: str,
        method_name: str,
        *,
        allow_property: bool = False,
        allow_root_model: bool = False,
    ) -> (
        tuple[
            str,
            ast.ClassDef,
            ast.FunctionDef | ast.AsyncFunctionDef,
            Mapping[str, preflight._DynamicImportBinding],
        ]
        | None
    ):
        """Find one ordinary method on the still-bound source class identity."""
        source_module = source_name.rpartition(".")[0]
        source_environment = self._module_environment(source_module, ())
        if source_environment is None:
            return None
        definition = self._source_class_definition(
            source_name,
            current_module=source_module,
            current_environment=source_environment,
            stack=(),
        )
        if definition is None:
            return None
        module, class_node, environment = definition
        if (
            class_node.decorator_list
            or class_node.keywords
            or (
                not allow_root_model
                and any(
                    not (isinstance(base, ast.Name) and base.id == "object")
                    for base in class_node.bases
                )
            )
        ):
            return None
        if any(
            isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
            and statement.name in {"__getattr__", "__getattribute__", "__new__", "__call__"}
            for statement in class_node.body
        ):
            return None
        methods = [
            statement
            for statement in class_node.body
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
            and statement.name == method_name
        ]
        if len(methods) != 1:
            return None
        method = methods[0]
        property_decorator = (
            allow_property
            and len(method.decorator_list) == 1
            and isinstance(method.decorator_list[0], ast.Name)
            and method.decorator_list[0].id == "property"
            and "property" not in environment
        )
        if (method.decorator_list and not property_decorator) or isinstance(
            method, ast.AsyncFunctionDef
        ):
            return None
        return module, class_node, method, environment

    @staticmethod
    def _source_method_arguments(
        method: ast.FunctionDef | ast.AsyncFunctionDef,
        receiver: preflight._DynamicImportBinding,
        call_node: ast.Call | None,
        argument_bindings: Sequence[preflight._DynamicImportBinding],
    ) -> dict[str, preflight._DynamicImportBinding] | None:
        """Bind one statically spelled call to a source method's declared parameters."""
        parameters = (*method.args.posonlyargs, *method.args.args)
        if not parameters or parameters[0].arg != "self":
            return None
        if method.args.vararg is not None or method.args.kwarg is not None:
            return None
        result = {parameters[0].arg: receiver}
        if call_node is None:
            if argument_bindings:
                return None
            return result
        if any(keyword.arg is None for keyword in call_node.keywords):
            return None
        positional = argument_bindings[: len(call_node.args)]
        keyword_values = argument_bindings[len(call_node.args) :]
        if len(positional) != len(call_node.args) or len(keyword_values) != len(call_node.keywords):
            return None
        method_positional = parameters[1:]
        if len(positional) > len(method_positional):
            return None
        result.update(
            (parameter.arg, binding)
            for parameter, binding in zip(method_positional, positional, strict=False)
        )
        keyword_only = {argument.arg for argument in method.args.kwonlyargs}
        allowed = {argument.arg for argument in method_positional} | keyword_only
        for keyword, binding in zip(call_node.keywords, keyword_values, strict=True):
            if keyword.arg not in allowed or keyword.arg in result:
                return None
            result[keyword.arg] = binding
        return result

    def _source_method_summary(
        self,
        source_name: str,
        method_name: str,
        receiver: preflight._DynamicImportBinding,
        *,
        call_node: ast.Call | None = None,
        argument_bindings: Sequence[preflight._DynamicImportBinding] = (),
        required_fields: frozenset[str] | None = None,
        summary_stack: tuple[tuple[str, str], ...] = (),
        allow_property: bool = False,
        allow_root_model: bool = False,
    ) -> tuple[preflight._DynamicImportBinding, preflight._DynamicImportBinding] | None:
        """Interpret one bounded source method with its actual receiver and arguments."""
        from tools.quality.validation import decomposition_preflight as preflight

        key = (source_name, method_name)
        if key in summary_stack or len(summary_stack) >= 24:
            return None
        definition = self.source_method_definition(
            source_name,
            method_name,
            allow_property=allow_property,
            allow_root_model=allow_root_model,
        )
        if definition is None:
            return None
        module, _, method, environment = definition
        source_path = self.module_paths.get(module)
        if source_path is None:
            return None
        parameter_bindings = self._source_method_arguments(
            method,
            receiver,
            call_node,
            argument_bindings,
        )
        if parameter_bindings is None:
            return None
        body_scanner = preflight._DynamicImportSourceScanner(source_path, source_bindings=self)
        body_scanner._module_environment = dict(environment)
        tree = self._module_tree(module)
        if tree is not None:
            body_scanner.future_annotations = _future_annotations_enabled(tree)
        body_scanner._source_instance_summary = True
        body_scanner._source_summary_fields = required_fields
        body_scanner._source_summary_locals = self._summary_required_locals(
            method,
            required_fields or frozenset(),
        )
        body_scanner._source_summary_stack = (*summary_stack, key)
        returned: list[preflight._DynamicImportBinding] = []
        final_environments: list[dict[str, preflight._DynamicImportBinding]] = []
        body_scanner._scan_function(
            method,
            {},
            environment,
            return_bindings=returned,
            parameter_bindings=parameter_bindings,
            final_environments=final_environments,
        )
        actual_result = preflight._join_dynamic_bindings(returned or (preflight._DYNAMIC_NONE,))
        updated_receiver = (
            final_environments[0].get("self", receiver) if final_environments else receiver
        )
        return actual_result, updated_receiver

    def source_property_return_binding(
        self,
        source_name: str,
        property_name: str,
        receiver: preflight._DynamicImportBinding,
    ) -> preflight._DynamicImportBinding | None:
        """Resolve a source ``@property`` body over an exact Pydantic ``RootModel[str]``."""
        from tools.quality.validation import decomposition_preflight as preflight

        if self._source_pydantic_root_model_string(source_name) is None:
            return None
        definition = self.source_method_definition(
            source_name,
            property_name,
            allow_property=True,
            allow_root_model=True,
        )
        if definition is None or receiver.origin_name != source_name:
            return None
        _, _, method, _ = definition
        required_fields = frozenset(
            child.attr
            for child in ast.walk(method)
            if isinstance(child, ast.Attribute)
            and isinstance(child.value, ast.Name)
            and child.value.id == "self"
            and isinstance(child.ctx, ast.Load)
        )
        summary = self._source_method_summary(
            source_name,
            property_name,
            receiver,
            required_fields=required_fields,
            allow_property=True,
            allow_root_model=True,
        )
        if summary is None:
            return preflight._DYNAMIC_AMBIGUOUS
        result, _ = summary
        if result.kind != "builtin_str" or not preflight._dynamic_binding_is_proven_nonimporter(
            result
        ):
            return preflight._DYNAMIC_AMBIGUOUS
        return result

    @staticmethod
    def _summary_target_names(target: ast.AST) -> tuple[set[str], set[str]]:
        """Return simple local names and direct ``self.field`` targets."""
        from tools.quality.validation import decomposition_preflight as preflight

        names: set[str] = set()
        fields: set[str] = set()
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
            if target.value.id == "self":
                fields.add(target.attr)
        elif isinstance(target, ast.Tuple | ast.List):
            for item in target.elts:
                child_names, child_fields = (
                    preflight._DynamicImportSourceBindings._summary_target_names(item)
                )
                names.update(child_names)
                fields.update(child_fields)
        return names, fields

    @classmethod
    def _summary_required_locals(
        cls,
        method: ast.FunctionDef | ast.AsyncFunctionDef,
        required_fields: frozenset[str],
    ) -> frozenset[str]:
        """Close local-name dependencies for requested constructor fields."""
        relevant: set[str] = set()
        assignments = [
            node
            for node in ast.walk(method)
            if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign | ast.NamedExpr)
        ]
        for _ in range(min(len(assignments) + 1, 65)):
            changed = False
            for assignment in assignments:
                targets = (
                    assignment.targets
                    if isinstance(assignment, ast.Assign)
                    else (assignment.target,)
                )
                target_names: set[str] = set()
                target_fields: set[str] = set()
                for target in targets:
                    names, fields = cls._summary_target_names(target)
                    target_names.update(names)
                    target_fields.update(fields)
                if not target_fields.intersection(
                    required_fields
                ) and not target_names.intersection(relevant):
                    continue
                value = assignment.value
                if value is None:
                    continue
                for child in ast.walk(value):
                    if (
                        isinstance(child, ast.Name)
                        and isinstance(child.ctx, ast.Load)
                        and child.id != "self"
                        and child.id not in relevant
                    ):
                        relevant.add(child.id)
                        changed = True
            if not changed:
                break
        return frozenset(relevant)

    @classmethod
    def _summary_block_writes_relevant(
        cls,
        block: Sequence[ast.stmt],
        required_fields: frozenset[str],
        required_locals: frozenset[str],
    ) -> bool:
        """Check whether a control-flow branch can change a requested field input."""
        for statement in block:
            for node in ast.walk(statement):
                if isinstance(node, ast.Assign):
                    targets = node.targets
                elif isinstance(
                    node,
                    ast.AnnAssign | ast.AugAssign | ast.NamedExpr | ast.For | ast.AsyncFor,
                ):
                    targets = (node.target,)
                else:
                    continue
                names: set[str] = set()
                fields: set[str] = set()
                for target in targets:
                    child_names, child_fields = cls._summary_target_names(target)
                    names.update(child_names)
                    fields.update(child_fields)
                if fields.intersection(required_fields) or names.intersection(required_locals):
                    return True
        return False

    def _source_constructor_required_fields(
        self,
        source_name: str,
        requested_fields: frozenset[str],
    ) -> frozenset[str] | None:
        """Close field requirements through source-owned initializer calls and stores."""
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
        methods = {
            statement.name: statement
            for statement in class_node.body
            if isinstance(statement, ast.FunctionDef)
        }
        if len(methods) > 128:
            return None
        required = set(requested_fields)
        pending_methods = ["__init__"]
        seen_methods: set[str] = set()
        while pending_methods:
            method_name = pending_methods.pop()
            if method_name in seen_methods:
                continue
            seen_methods.add(method_name)
            method = methods.get(method_name)
            if method is None:
                continue
            if any(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
                and node is not method
                for statement in method.body
                for node in ast.walk(statement)
            ):
                return None
            for node in ast.walk(method):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "self"
                    and node.func.attr in methods
                ):
                    pending_methods.append(node.func.attr)
                if not isinstance(node, ast.Assign | ast.AnnAssign):
                    continue
                targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
                assigned_fields = {
                    target.attr
                    for target in targets
                    if isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                }
                if not assigned_fields.intersection(required):
                    continue
                value = node.value
                if value is None:
                    continue
                required.update(
                    child.attr
                    for child in ast.walk(value)
                    if isinstance(child, ast.Attribute)
                    and isinstance(child.value, ast.Name)
                    and child.value.id == "self"
                    and isinstance(child.ctx, ast.Load)
                )
                if len(required) > 64:
                    return None
            if len(seen_methods) > 32:
                return None
        return frozenset(required)

    def _source_constructor_field_summary(
        self,
        source_name: str,
        receiver: preflight._DynamicImportBinding,
        *,
        required_fields: frozenset[str],
        summary_stack: tuple[tuple[str, str], ...],
    ) -> preflight._DynamicImportBinding | None:
        """Derive only requested fields through the exact source initializer chain."""
        if (
            receiver.kind != "object"
            or receiver.origin_name != source_name
            or receiver.source_arguments is None
            or receiver.source_keyword_names is None
            or len(receiver.source_arguments) != len(receiver.source_keyword_names)
        ):
            return None
        module = source_name.rpartition(".")[0]
        environment = self._module_environment(module, ())
        if environment is None or self._source_class_has_effect(
            source_name,
            current_module=module,
            current_environment=environment,
            stack=(),
        ):
            return None
        fields = self._source_constructor_required_fields(source_name, required_fields)
        if fields is None:
            return None
        init_definition = self.source_method_definition(source_name, "__init__")
        if init_definition is None:
            return receiver
        positional = [
            binding
            for binding, name in zip(
                receiver.source_arguments,
                receiver.source_keyword_names,
                strict=True,
            )
            if name is None
        ]
        keywords = [
            (binding, name)
            for binding, name in zip(
                receiver.source_arguments,
                receiver.source_keyword_names,
                strict=True,
            )
            if name is not None
        ]
        dummy_call = ast.Call(
            func=ast.Name(id="__init__", ctx=ast.Load()),
            args=[ast.Constant(value=None) for _ in positional],
            keywords=[
                ast.keyword(arg=name, value=ast.Constant(value=None)) for _, name in keywords
            ],
        )
        ordered_bindings = [*positional, *(binding for binding, _ in keywords)]
        summary = self._source_method_summary(
            source_name,
            "__init__",
            replace(receiver, items=(), values=()),
            call_node=dummy_call,
            argument_bindings=ordered_bindings,
            required_fields=fields,
            summary_stack=summary_stack,
        )
        if summary is None:
            return None
        result, updated = summary
        if result.kind != "none" or updated.kind != "object":
            return None
        return updated

    def source_method_return_binding(
        self,
        source_name: str,
        method_name: str,
        *,
        receiver: preflight._DynamicImportBinding | None = None,
        call_node: ast.Call | None = None,
        argument_bindings: Sequence[preflight._DynamicImportBinding] = (),
        required_fields: frozenset[str] | None = None,
        summary_stack: tuple[tuple[str, str], ...] = (),
    ) -> tuple[preflight._DynamicImportBinding, preflight._DynamicImportBinding] | None:
        """Resolve a source method result and its body-derived receiver state."""
        from tools.quality.validation import decomposition_preflight as preflight

        definition = self.source_method_definition(source_name, method_name)
        if definition is None:
            return None
        module, _, method, environment = definition
        annotation = method.returns
        declared_result: preflight._DynamicImportBinding | None = None
        if isinstance(annotation, ast.Name):
            if (
                annotation.id == "Path"
                and self._source_import_identity(module, "Path") == "pathlib.Path"
            ):
                declared_result = preflight._DYNAMIC_PATH
            elif annotation.id == "int" and annotation.id not in environment:
                declared_result = preflight._DYNAMIC_BUILTIN_INT
            elif annotation.id == "float" and annotation.id not in environment:
                declared_result = preflight._DYNAMIC_BUILTIN_FLOAT
            elif annotation.id == "bytes" and annotation.id not in environment:
                declared_result = preflight._DYNAMIC_BUILTIN_BYTES
            elif annotation.id == "str" and annotation.id not in environment:
                declared_result = preflight._DYNAMIC_BUILTIN_STR
            elif annotation.id == "None" and annotation.id not in environment:
                declared_result = preflight._DYNAMIC_NONE
        if isinstance(annotation, ast.Attribute) and isinstance(annotation.value, ast.Name):
            if (
                annotation.value.id == "os"
                and annotation.attr == "stat_result"
                and self._source_import_identity(module, "os") == "os"
            ):
                declared_result = preflight._DYNAMIC_STAT_RESULT
            elif (
                annotation.value.id == "argparse"
                and annotation.attr == "Namespace"
                and self._source_import_identity(module, "argparse") == "argparse"
            ):
                declared_result = preflight._DynamicImportBinding("object", "argparse.Namespace")
        if isinstance(annotation, ast.Constant) and annotation.value is None:
            declared_result = preflight._DYNAMIC_NONE
        if receiver is None:
            receiver = preflight._DynamicImportBinding(
                "object", source_name, origin_name=source_name
            )
        if required_fields is None:
            required_fields = frozenset(
                child.attr
                for child in ast.walk(method)
                if isinstance(child, ast.Attribute)
                and isinstance(child.value, ast.Name)
                and child.value.id == "self"
                and isinstance(child.ctx, ast.Load)
            )
        if (
            receiver.source_arguments is not None
            and not receiver.items
            and not any(owner == source_name for owner, _ in summary_stack)
        ):
            materialized = self._source_constructor_field_summary(
                source_name,
                receiver,
                required_fields=required_fields,
                summary_stack=summary_stack,
            )
            if materialized is None:
                return preflight._DYNAMIC_AMBIGUOUS
            receiver = materialized
        summary = self._source_method_summary(
            source_name,
            method_name,
            receiver,
            call_node=call_node,
            argument_bindings=argument_bindings,
            required_fields=required_fields,
            summary_stack=summary_stack,
        )
        if summary is None:
            return preflight._DYNAMIC_AMBIGUOUS
        actual_result, updated_receiver = summary
        if (
            declared_result == preflight._DYNAMIC_BUILTIN_STR
            and actual_result == preflight._DYNAMIC_OTHER
        ):
            return preflight._dynamic_unproven_text_method_result()
        if not preflight._dynamic_binding_is_proven_nonimporter(actual_result):
            if declared_result is not None and not preflight._is_guarded_importer_binding(
                actual_result
            ):
                return preflight._dynamic_unresolved_importer_binding(
                    tuple(sorted(preflight.DYNAMIC_CALL_NAMES))
                )
            return preflight._DYNAMIC_AMBIGUOUS
        if declared_result is not None and (
            actual_result.kind != declared_result.kind
            or (actual_result.kind == "object" and actual_result.name != declared_result.name)
        ):
            # A declaration describes a promised type, not the value returned by an
            # external or otherwise unmodeled factory. Keep the result as a possible
            # dynamic importer so a later call cannot treat that promise as source proof.
            if preflight._is_guarded_importer_binding(actual_result):
                return preflight._DYNAMIC_AMBIGUOUS
            return preflight._dynamic_unresolved_importer_binding(
                tuple(sorted(preflight.DYNAMIC_CALL_NAMES))
            )
        # A resolved annotation constrains the body result. An unresolved runtime
        # annotation is not needed when the bounded body itself proves the transfer.
        return actual_result, updated_receiver
