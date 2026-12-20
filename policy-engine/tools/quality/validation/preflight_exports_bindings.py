"""Facade export for source-backed dynamic import bindings."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from tools.quality.validation.preflight_exports_class_effects import _DynamicImportClassEffects
from tools.quality.validation.preflight_exports_lazy_bindings import _DynamicImportLazyBindings
from tools.quality.validation.preflight_exports_method_summaries import (
    _DynamicImportMethodSummaries,
)
from tools.quality.validation.preflight_exports_module_execution import (
    _DynamicImportModuleExecution,
)
from tools.quality.validation.preflight_exports_namespace import _DynamicImportModuleNamespace
from tools.quality.validation.preflight_exports_root_models import _DynamicImportRootModels
from tools.quality.validation.preflight_exports_source_identity import _DynamicImportSourceIdentity

if TYPE_CHECKING:
    from tools.quality.validation import decomposition_preflight as preflight

__all__ = ["_DynamicImportSourceBindings"]


class _DynamicImportSourceBindings(
    _DynamicImportLazyBindings,
    _DynamicImportSourceIdentity,
    _DynamicImportRootModels,
    _DynamicImportMethodSummaries,
    _DynamicImportClassEffects,
    _DynamicImportModuleExecution,
    _DynamicImportModuleNamespace,
):
    """Resolve bounded source-owned exports without importing or executing source."""

    def __init__(
        self,
        source_paths: Sequence[Path],
        *,
        source_context: preflight._DynamicImportSourceContext | None = None,
    ) -> None:
        from tools.quality.validation import decomposition_preflight as preflight

        self.source_paths = tuple(source_paths)
        self.source_context = source_context
        self.repo_root = source_context.repo_root if source_context is not None else None
        self._module_execution_snapshots: dict[
            str, preflight._DynamicImportModuleExecutionSnapshot | None
        ] = {}
        self._module_execution_scans_in_progress: set[str] = set()
        self._cross_module_namespace_writes: dict[str, set[str] | None] = {}
        self._source_mapping_effects = set(
            source_context.source_mapping_effects or () if source_context is not None else ()
        )
        self.module_paths: dict[str, Path] = {}
        self.ambiguous_modules: set[str] = set()
        self.trees: dict[str, ast.Module | None] = {}
        self.environments: dict[str, dict[str, preflight._DynamicImportBinding] | None] = {}
        self.invalidated_source_classes: set[str] = set(
            source_context.source_class_effects or () if source_context is not None else ()
        )
        self._source_root_model_effects: dict[str, bool] = {}
        self._source_root_model_effects_in_progress: set[str] = set()
        self.selected_source_paths = (
            {member.path for member in source_context.members}
            if source_context is not None
            else None
        )
        source_root = preflight._selected_source_root(self.repo_root).resolve()
        for path in self.source_paths:
            try:
                path.resolve().relative_to(source_root)
                module = preflight.module_fqn_from_path(path, repo_root=self.repo_root)
            except OSError, RuntimeError, ValueError:
                continue
            if module in self.module_paths:
                self.ambiguous_modules.add(module)
            else:
                self.module_paths[module] = path

        # Selection is fixed for this bindings owner, independently of namespace replay.
        self._selected_source_modules = frozenset(
            module
            for module, path in self.module_paths.items()
            if module not in self.ambiguous_modules
            and (self.selected_source_paths is None or path in self.selected_source_paths)
        )
