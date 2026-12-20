"""Assemble the runtime import collector from focused responsibility mixins."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from tools.quality.validation.preflight_runtime_builtins import _RuntimeBuiltinObservationMixin
from tools.quality.validation.preflight_runtime_call_binding import _RuntimeCallBindingMixin
from tools.quality.validation.preflight_runtime_effects import _RuntimeCallEffectMixin
from tools.quality.validation.preflight_runtime_state import _RuntimeBindingStateMixin
from tools.quality.validation.preflight_runtime_targets import _RuntimeTargetResolutionMixin
from tools.quality.validation.preflight_runtime_visitors import _RuntimeAstVisitorMixin

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight


class _RuntimeImportCollector(
    _RuntimeBindingStateMixin,
    _RuntimeTargetResolutionMixin,
    _RuntimeAstVisitorMixin,
    _RuntimeBuiltinObservationMixin,
    _RuntimeCallBindingMixin,
    _RuntimeCallEffectMixin,
    ast.NodeVisitor,
):
    """Collect eager edges with scope-aware, monotone call-target states."""

    def __init__(
        self: _RuntimeImportCollector,
        module: str,
        module_names: set[str],
        callable_index: set[tuple[str, str]],
        functions: Mapping[tuple[str, str, int, int], ast.FunctionDef | ast.AsyncFunctionDef],
        source_functions: Mapping[
            tuple[str, str, int, int], ast.FunctionDef | ast.AsyncFunctionDef
        ],
        classes: set[str],
        class_index: set[tuple[str, str]],
        source_class_bases: dict[tuple[str, str], set[tuple[str, str]]],
        source_class_base_unknown: set[tuple[str, str]],
        source_class_metaclasses: dict[tuple[str, str], preflight._BindingKnowledge],
        *,
        is_package: bool,
        source_path: str,
        source_value_observation_sites: set[tuple[int, int]] | None = None,
        source_value_target_names: frozenset[str] | None = None,
        resolve_import_name_guards: bool = False,
    ) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        self.module = module
        self.source_path = source_path
        self.source_value_observation_sites = source_value_observation_sites or set()
        self.source_value_target_names = source_value_target_names
        self.source_value_call_observations: dict[tuple[int, int], dict[str, Any]] = {}
        self.module_names = module_names
        self.callable_index = callable_index
        self.functions = functions
        self.source_functions = source_functions
        self.classes = classes
        self.class_index = class_index
        self.source_class_bases = source_class_bases
        self.source_class_base_unknown = source_class_base_unknown
        self.source_class_metaclasses = source_class_metaclasses
        self.is_package = is_package
        self.edges: set[str] = set()
        self.called: set[tuple[str, str, int, int]] = set()
        self.called_with_bindings: set[
            tuple[
                tuple[str, str, int, int],
                tuple[tuple[str, preflight._BindingKnowledge], ...],
            ]
        ] = set()
        # One call's possible local callees are a single alternative group. Their
        # effects must start from one snapshot and be joined, not replayed in order.
        self.pending_local_call_contexts: list[tuple[preflight._SourceCallContext, ...]] = []
        self.global_effect_frames: list[dict[str, preflight._GlobalEffect]] = []
        self.function_local_names_stack: list[set[str]] = []
        self.dispatch_observations: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.pending_class_constructor_calls: list[tuple[ast.Call, set[tuple[str, str]]]] = []
        self.visited_functions: set[tuple[tuple[str, str, int, int], tuple[Any, ...]]] = set()
        self.import_bindings: dict[str, set[tuple[str, str | None]]] = {}
        self.callable_aliases: dict[str, set[tuple[str, str, int, int]]] = {}
        self.class_aliases: dict[str, set[tuple[str, str]]] = {}
        self.instance_aliases: dict[str, set[tuple[str, str, int, int]]] = {}
        self.function_default_bindings: dict[
            tuple[str, str, int, int], dict[str, preflight._BindingKnowledge]
        ] = {}
        self.external_function_default_bindings: Mapping[
            tuple[str, str, int, int], Mapping[str, preflight._BindingKnowledge]
        ] = {}
        self.class_member_bindings: dict[str, dict[str, preflight._BindingKnowledge]] = {}
        # Object/member state is keyed by source-identified class or allocation-site
        # identity, not by the spelling of the variable currently holding it.
        self.owner_member_bindings: dict[
            preflight._BindingTarget, dict[str, preflight._BindingKnowledge]
        ] = {}
        self.owner_member_wildcard_overrides: dict[preflight._BindingTarget, set[str]] = {}
        self.external_owner_member_exports: Mapping[
            preflight._BindingTarget, Mapping[str, Mapping[str, preflight._BindingKnowledge]]
        ] = {}
        self.external_module_exports: Mapping[str, Mapping[str, preflight._BindingKnowledge]] = {}
        self.external_class_exports: Mapping[
            str, Mapping[str, Mapping[str, preflight._BindingKnowledge]]
        ] = {}
        self.type_checking_bindings: dict[str, str] = {}
        self.unknown_bindings: set[str] = set()
        self.source_call_result_bindings: dict[str, set[tuple[str, str, int, int]]] = {}
        self.source_value_bindings: dict[str, preflight._DynamicImportBinding] = {}
        self.source_value_origin_bindings: dict[str, set[preflight._BindingTarget]] = {}
        self.builtin_value_kind_bindings: dict[str, set[str]] = {}
        self.future_annotations = False
        self.scope_kind = "module"
        self.scope_prefix = ""
        self.class_context: str | None = None
        self.resolve_import_name_guards = resolve_import_name_guards
        if resolve_import_name_guards:
            self._write_binding_knowledge(
                "__name__",
                preflight._BindingKnowledge(source_value=preflight._dynamic_string_binding(module)),
            )
