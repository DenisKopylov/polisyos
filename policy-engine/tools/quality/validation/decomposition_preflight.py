#!/usr/bin/env python3
"""Phase 3A decomposition preflight inventory and gates."""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib as importlib
import json
import os as os
import subprocess as subprocess
import time as time
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.lib.fs import atomic_write_json
from tools.lib.imports import repo_root_from
from tools.quality.validation import (
    preflight_dynamic_registry as _dynamic_registry,
)
from tools.quality.validation import (
    preflight_exports_bindings as _exports_bindings,
)
from tools.quality.validation import (
    preflight_import_provenance as _import_provenance,
)
from tools.quality.validation import (
    preflight_import_values as _import_values,
)
from tools.quality.validation import (
    preflight_inventories as _inventories,
)
from tools.quality.validation import (
    preflight_namespace_values as _namespace_values,
)
from tools.quality.validation import (
    preflight_reports as _reports,
)
from tools.quality.validation import (
    preflight_runtime_bindings as _runtime_bindings,
)
from tools.quality.validation import (
    preflight_runtime_collector as _runtime_collector,
)
from tools.quality.validation import (
    preflight_runtime_edges as _runtime_edges,
)
from tools.quality.validation import (
    preflight_scan_source as _scan_source,
)
from tools.quality.validation import (
    preflight_scope_effects as _scope_effects,
)
from tools.quality.validation import (
    preflight_source_context as _source_context,
)
from tools.quality.validation.decomposition_preflight_import_graph_inputs import (
    _ImportSourceSnapshot,
    build_import_graph_input_receipt,
    collect_import_graph_source_snapshot,
    import_graph_source_errors,
)
from tools.quality.validation.decomposition_preflight_public_surface import (
    build_public_surface_snapshot as build_public_surface_snapshot,
)
from tools.quality.validation.decomposition_preflight_scope_bindings import (
    _dynamic_scope_cross_writes as _dynamic_scope_cross_writes,
)
from tools.quality.validation.decomposition_preflight_scope_bindings import (
    _dynamic_scope_read_dependencies as _dynamic_scope_read_dependencies,
)
from tools.quality.validation.decomposition_preflight_scope_bindings import (
    _future_annotations_enabled as _future_annotations_enabled,
)
from tools.quality.validation.decomposition_preflight_scope_bindings import (
    _scope_local_bindings as _scope_local_bindings,
)

# Keep one set of public entry points, replaceable collectors and binding identities.
DYNAMIC_IMPORT_REVIEW_FIELDS = _dynamic_registry.DYNAMIC_IMPORT_REVIEW_FIELDS
_dynamic_notes = _dynamic_registry._dynamic_notes
_read_dynamic_import_review_metadata = _dynamic_registry._read_dynamic_import_review_metadata
_render_dynamic_import_registry = _dynamic_registry._render_dynamic_import_registry
_selected_dynamic_target_resolves = _dynamic_registry._selected_dynamic_target_resolves
_toml_array = _dynamic_registry._toml_array
_toml_quote = _dynamic_registry._toml_quote
_valid_dynamic_import_review_field = _dynamic_registry._valid_dynamic_import_review_field
_validated_dynamic_import_review_metadata = (
    _dynamic_registry._validated_dynamic_import_review_metadata
)
collect_dynamic_imports = _dynamic_registry.collect_dynamic_imports
render_dynamic_imports_toml = _dynamic_registry.render_dynamic_imports_toml
_DynamicImportSourceBindings = _exports_bindings._DynamicImportSourceBindings
_dynamic_binding_nodes = _import_provenance._dynamic_binding_nodes
_dynamic_call_name = _import_provenance._dynamic_call_name
_dynamic_function_has_unmodeled_implicit_dispatch = (
    _import_provenance._dynamic_function_has_unmodeled_implicit_dispatch
)
_dynamic_has_guarded_payload = _import_provenance._dynamic_has_guarded_payload
_dynamic_has_no_import_or_execution_provenance = (
    _import_provenance._dynamic_has_no_import_or_execution_provenance
)
_dynamic_immutable_literal = _import_provenance._dynamic_immutable_literal
_dynamic_import_namespace_origins = _import_provenance._dynamic_import_namespace_origins
_dynamic_importer_origins = _import_provenance._dynamic_importer_origins
_dynamic_is_importer_namespace_name = _import_provenance._dynamic_is_importer_namespace_name
_dynamic_join_with_guarded_origin = _import_provenance._dynamic_join_with_guarded_origin
_dynamic_temporal_callable_origins = _import_provenance._dynamic_temporal_callable_origins
_dynamic_type_checking_kind = _import_provenance._dynamic_type_checking_kind
_dynamic_type_checking_module_binding = _import_provenance._dynamic_type_checking_module_binding
_dynamic_type_checking_module_owner = _import_provenance._dynamic_type_checking_module_owner
_dynamic_type_checking_value_binding = _import_provenance._dynamic_type_checking_value_binding
_dynamic_unknown_projection = _import_provenance._dynamic_unknown_projection
_dynamic_unresolved_importer_binding = _import_provenance._dynamic_unresolved_importer_binding
_dynamic_unresolved_importer_origins = _import_provenance._dynamic_unresolved_importer_origins
_is_guarded_importer_binding = _import_provenance._is_guarded_importer_binding
_is_unresolved_importer_binding = _import_provenance._is_unresolved_importer_binding
DYNAMIC_CALL_NAMES = _import_values.DYNAMIC_CALL_NAMES
_DYNAMIC_AMBIGUOUS = _import_values._DYNAMIC_AMBIGUOUS
_DYNAMIC_BUILTIN_BYTES = _import_values._DYNAMIC_BUILTIN_BYTES
_DYNAMIC_BUILTIN_FLOAT = _import_values._DYNAMIC_BUILTIN_FLOAT
_DYNAMIC_BUILTIN_INT = _import_values._DYNAMIC_BUILTIN_INT
_DYNAMIC_BUILTIN_STR = _import_values._DYNAMIC_BUILTIN_STR
_DYNAMIC_CAPABILITY_PREDICATES = _import_values._DYNAMIC_CAPABILITY_PREDICATES
_DYNAMIC_COMPREHENSION_VALUE_LIMIT = _import_values._DYNAMIC_COMPREHENSION_VALUE_LIMIT
_DYNAMIC_DEFERRED = _import_values._DYNAMIC_DEFERRED
_DYNAMIC_IMPORT_CALLABLE_NAMES = _import_values._DYNAMIC_IMPORT_CALLABLE_NAMES
_DYNAMIC_IMPORT_GUARDED_ROOTS = _import_values._DYNAMIC_IMPORT_GUARDED_ROOTS
_DYNAMIC_IMPORT_MODULE_PREFIXES = _import_values._DYNAMIC_IMPORT_MODULE_PREFIXES
_DYNAMIC_IMPORT_TEMPORAL_CALLABLES = _import_values._DYNAMIC_IMPORT_TEMPORAL_CALLABLES
_DYNAMIC_ITERABLE_CONSTRUCTORS = _import_values._DYNAMIC_ITERABLE_CONSTRUCTORS
_DYNAMIC_LRU_CACHE_FACTORY = _import_values._DYNAMIC_LRU_CACHE_FACTORY
_DYNAMIC_LRU_CACHE_METHODS = _import_values._DYNAMIC_LRU_CACHE_METHODS
_DYNAMIC_LRU_CACHE_MODULES = _import_values._DYNAMIC_LRU_CACHE_MODULES
_DYNAMIC_MODULE_NAMESPACE_FACTORIES = _import_values._DYNAMIC_MODULE_NAMESPACE_FACTORIES
_DYNAMIC_NATIVE_UTF8 = _import_values._DYNAMIC_NATIVE_UTF8
_DYNAMIC_NATIVE_UTF8_LENGTH = _import_values._DYNAMIC_NATIVE_UTF8_LENGTH
_DYNAMIC_NONE = _import_values._DYNAMIC_NONE
_DYNAMIC_OTHER = _import_values._DYNAMIC_OTHER
_DYNAMIC_PASSIVE_COMPILED_CODE = _import_values._DYNAMIC_PASSIVE_COMPILED_CODE
_DYNAMIC_PASSIVE_COMPILER_ORIGIN = _import_values._DYNAMIC_PASSIVE_COMPILER_ORIGIN
_DYNAMIC_PATH = _import_values._DYNAMIC_PATH
_DYNAMIC_PATH_METHOD_ARGUMENTS = _import_values._DYNAMIC_PATH_METHOD_ARGUMENTS
_DYNAMIC_PATH_METHOD_KEYWORDS = _import_values._DYNAMIC_PATH_METHOD_KEYWORDS
_DYNAMIC_PATH_METHOD_RESULTS = _import_values._DYNAMIC_PATH_METHOD_RESULTS
_DYNAMIC_STAT_RESULT = _import_values._DYNAMIC_STAT_RESULT
_DYNAMIC_TYPE_CHECKING_MODULES = _import_values._DYNAMIC_TYPE_CHECKING_MODULES
_DYNAMIC_TYPE_CHECKING_MODULE_ORIGIN = _import_values._DYNAMIC_TYPE_CHECKING_MODULE_ORIGIN
_DYNAMIC_TYPE_CHECKING_VALUE_ORIGIN = _import_values._DYNAMIC_TYPE_CHECKING_VALUE_ORIGIN
_DYNAMIC_UNBOUND = _import_values._DYNAMIC_UNBOUND
_DYNAMIC_UNKNOWN = _import_values._DYNAMIC_UNKNOWN
_DefinitionTimeCallVisitor = _import_values._DefinitionTimeCallVisitor
_DynamicGroupedStringMap = _import_values._DynamicGroupedStringMap
_DynamicImportBinding = _import_values._DynamicImportBinding
_DynamicImportFunctionSummary = _import_values._DynamicImportFunctionSummary
_DynamicImportSite = _import_values._DynamicImportSite
_DynamicNamespaceOwnerResolution = _import_values._DynamicNamespaceOwnerResolution
_DynamicSourceCodeOrigin = _import_values._DynamicSourceCodeOrigin
_DynamicSourceNodeLocator = _import_values._DynamicSourceNodeLocator
_PendingDynamicImportScope = _import_values._PendingDynamicImportScope
_dynamic_source_class_origins = _import_values._dynamic_source_class_origins
_dynamic_source_object_origins = _import_values._dynamic_source_object_origins
_base_names = _inventories._base_names
_lookup_field = _inventories._lookup_field
_parse_importtime_cumulative_us = _inventories._parse_importtime_cumulative_us
collect_external_importers = _inventories.collect_external_importers
collect_openapi_model_usage = _inventories.collect_openapi_model_usage
collect_pickle_inventory = _inventories.collect_pickle_inventory
collect_public_surface_snapshot = _inventories.collect_public_surface_snapshot
collect_pydantic_models = _inventories.collect_pydantic_models
collect_registration_audit = _inventories.collect_registration_audit
collect_schema_baseline = _inventories.collect_schema_baseline
create_checkpoint_fixtures = _inventories.create_checkpoint_fixtures
measure_import_time = _inventories.measure_import_time
_dynamic_ast_literal_key_value = _namespace_values._dynamic_ast_literal_key_value
_dynamic_attribute_binding = _namespace_values._dynamic_attribute_binding
_dynamic_binding_alternatives = _namespace_values._dynamic_binding_alternatives
_dynamic_binding_for_import = _namespace_values._dynamic_binding_for_import
_dynamic_binding_is_exact = _namespace_values._dynamic_binding_is_exact
_dynamic_binding_is_proven_nonimporter = _namespace_values._dynamic_binding_is_proven_nonimporter
_dynamic_binding_is_same_module_namespace_refinement = (
    _namespace_values._dynamic_binding_is_same_module_namespace_refinement
)
_dynamic_binding_literal_key_value = _namespace_values._dynamic_binding_literal_key_value
_dynamic_bindings_may_equal = _namespace_values._dynamic_bindings_may_equal
_dynamic_builtin_binding = _namespace_values._dynamic_builtin_binding
_dynamic_builtin_dual_namespace_binding = _namespace_values._dynamic_builtin_dual_namespace_binding
_dynamic_builtin_namespace_binding = _namespace_values._dynamic_builtin_namespace_binding
_dynamic_immutable_literal_mapping_binding = (
    _namespace_values._dynamic_immutable_literal_mapping_binding
)
_dynamic_key_is_exact = _namespace_values._dynamic_key_is_exact
_dynamic_keys_equal_exact = _namespace_values._dynamic_keys_equal_exact
_dynamic_mapping_binding = _namespace_values._dynamic_mapping_binding
_dynamic_mapping_keys_may_match = _namespace_values._dynamic_mapping_keys_may_match
_dynamic_mapping_lookup = _namespace_values._dynamic_mapping_lookup
_dynamic_module_namespace_binding = _namespace_values._dynamic_module_namespace_binding
_dynamic_namespace_member_candidate = _namespace_values._dynamic_namespace_member_candidate
_dynamic_normalize_literal_mapping_binding = (
    _namespace_values._dynamic_normalize_literal_mapping_binding
)
_dynamic_scope_mapping = _namespace_values._dynamic_scope_mapping
_dynamic_sequence_binding = _namespace_values._dynamic_sequence_binding
_dynamic_source_object_field = _namespace_values._dynamic_source_object_field
_dynamic_string_binding = _namespace_values._dynamic_string_binding
_dynamic_sys_modules_binding = _namespace_values._dynamic_sys_modules_binding
_dynamic_union_binding = _namespace_values._dynamic_union_binding
_dynamic_unproven_text_method_result = _namespace_values._dynamic_unproven_text_method_result
_dynamic_value_is_safe_hashable_literal = _namespace_values._dynamic_value_is_safe_hashable_literal
_join_dynamic_bindings = _namespace_values._join_dynamic_bindings
_blueprint_source_and_targets = _reports._blueprint_source_and_targets
_compare_json_snapshot = _reports._compare_json_snapshot
_is_public_surface_object_record = _reports._is_public_surface_object_record
_max_workflow_lifetime_days = _reports._max_workflow_lifetime_days
_normalize_public_surface_snapshot = _reports._normalize_public_surface_snapshot
_normalize_snapshot = _reports._normalize_snapshot
_parse_date = _reports._parse_date
_parse_datetime = _reports._parse_datetime
_public_surface_snapshot_drift_detail = _reports._public_surface_snapshot_drift_detail
render_lazy_toml = _reports.render_lazy_toml
write_phase3a_artifacts = _reports.write_phase3a_artifacts
_BindingKnowledge = _runtime_bindings._BindingKnowledge
_BindingTarget = _runtime_bindings._BindingTarget
_CapturedDefault = _runtime_bindings._CapturedDefault
_EvaluatedCallFrame = _runtime_bindings._EvaluatedCallFrame
_FunctionBindingCollector = _runtime_bindings._FunctionBindingCollector
_GlobalEffect = _runtime_bindings._GlobalEffect
_SourceCallContext = _runtime_bindings._SourceCallContext
_binding_names = _runtime_bindings._binding_names
_binding_target_owner_names = _runtime_bindings._binding_target_owner_names
_callable_definitions = _runtime_bindings._callable_definitions
_expression_owner_names = _runtime_bindings._expression_owner_names
_function_scope_bindings = _runtime_bindings._function_scope_bindings
_global_writes_in_statements = _runtime_bindings._global_writes_in_statements
_instance_class_for_target = _runtime_bindings._instance_class_for_target
_pattern_binding_names = _runtime_bindings._pattern_binding_names
_resolve_relative_import = _runtime_bindings._resolve_relative_import
_runtime_relative_import = _runtime_bindings._runtime_relative_import
_source_string_alternatives = _runtime_bindings._source_string_alternatives
_source_value_add = _runtime_bindings._source_value_add
_source_value_is_closed_string = _runtime_bindings._source_value_is_closed_string
_type_checking_runtime_branch = _runtime_bindings._type_checking_runtime_branch
_RuntimeImportCollector = _runtime_collector._RuntimeImportCollector
_collect_runtime_import_edges = _runtime_edges._collect_runtime_import_edges
_nearest_known_module = _runtime_edges._nearest_known_module
_strongly_connected_components = _runtime_edges._strongly_connected_components
collect_source_value_call_observations = _runtime_edges.collect_source_value_call_observations
collect_source_value_sink_observations = _runtime_edges.collect_source_value_sink_observations
_DynamicImportSourceScanner = _scan_source._DynamicImportSourceScanner
_dynamic_deferred_scope_module_effects = _scope_effects._dynamic_deferred_scope_module_effects
_dynamic_deferred_scope_namespace_reflection = (
    _scope_effects._dynamic_deferred_scope_namespace_reflection
)
_dynamic_module_object_owners = _scope_effects._dynamic_module_object_owners
_dynamic_reflection_callee = _scope_effects._dynamic_reflection_callee
_dynamic_scope_module_environment = _scope_effects._dynamic_scope_module_environment
_dynamic_scope_statement_nodes = _scope_effects._dynamic_scope_statement_nodes
_dynamic_source_label = _scope_effects._dynamic_source_label
_dynamic_source_paths = _scope_effects._dynamic_source_paths
_dynamic_statement_expression_roots = _scope_effects._dynamic_statement_expression_roots
_dynamic_sys_modules_mapping = _scope_effects._dynamic_sys_modules_mapping
_dynamic_sys_modules_write_owners = _scope_effects._dynamic_sys_modules_write_owners
_dynamic_type_checking_module_effects = _scope_effects._dynamic_type_checking_module_effects
_dynamic_type_checking_namespace_reflection = (
    _scope_effects._dynamic_type_checking_namespace_reflection
)
_DYNAMIC_LAZY_DIR_FQN = _source_context._DYNAMIC_LAZY_DIR_FQN
_DYNAMIC_LAZY_EXPORT_RESOLVER_FQN = _source_context._DYNAMIC_LAZY_EXPORT_RESOLVER_FQN
_DYNAMIC_SOURCE_CLASS_HOOKS = _source_context._DYNAMIC_SOURCE_CLASS_HOOKS
_DYNAMIC_SOURCE_CLASS_SAFE_EXTERNAL_BASES = (
    _source_context._DYNAMIC_SOURCE_CLASS_SAFE_EXTERNAL_BASES
)
_DynamicGroupedMapInitializer = _source_context._DynamicGroupedMapInitializer
_DynamicHookRuntimeReadCollector = _source_context._DynamicHookRuntimeReadCollector
_DynamicImportModuleExecutionSnapshot = _source_context._DynamicImportModuleExecutionSnapshot
_DynamicImportSourceContext = _source_context._DynamicImportSourceContext
_DynamicImportSourceMember = _source_context._DynamicImportSourceMember
_dynamic_group_names = _source_context._dynamic_group_names
_dynamic_grouped_map_initializers = _source_context._dynamic_grouped_map_initializers
_dynamic_hook_global_names = _source_context._dynamic_hook_global_names
_dynamic_is_source_lazy_export_map = _source_context._dynamic_is_source_lazy_export_map
_dynamic_is_source_lazy_export_map_binding = (
    _source_context._dynamic_is_source_lazy_export_map_binding
)
_dynamic_lazy_dir_contract_matches = _source_context._dynamic_lazy_dir_contract_matches
_dynamic_lazy_export_resolver_contract_matches = (
    _source_context._dynamic_lazy_export_resolver_contract_matches
)
_dynamic_literal_export_list_extensions = _source_context._dynamic_literal_export_list_extensions
_dynamic_read_source_context = _source_context._dynamic_read_source_context
_dynamic_relative_group = _source_context._dynamic_relative_group
_dynamic_source_lazy_export_map_entries = _source_context._dynamic_source_lazy_export_map_entries
_dynamic_source_node_identity = _source_context._dynamic_source_node_identity
_dynamic_string_items = _source_context._dynamic_string_items

REPO_ROOT = repo_root_from(__file__)
SRC_ROOT = REPO_ROOT / "src"
BASELINE_DIR = REPO_ROOT / "architecture" / "baselines" / "structure_remediation"
BLUEPRINT_PATH = REPO_ROOT / "docs" / "plans" / "active" / "DECOMPOSITION_BLUEPRINT.md"
DYNAMIC_IMPORTS_PATH = REPO_ROOT / "architecture" / "imports" / "dynamic.toml"
LAZY_IMPORTS_PATH = REPO_ROOT / "architecture" / "imports" / "lazy.toml"
SCHEMA_BASELINE_PATH = BASELINE_DIR / "schema_diff_pre_decomp.json"
PUBLIC_SURFACE_BASELINE_PATH = BASELINE_DIR / "public_surface_pre_decomp.json"
IMPORT_GRAPH_BASELINE_PATH = BASELINE_DIR / "import_graph_pre_decomp.json"
IMPORT_TIME_BASELINE_PATH = BASELINE_DIR / "import_time_pre_decomp.json"
PICKLE_INVENTORY_PATH = BASELINE_DIR / "pickle_checkpoint_inventory.json"
TESTS_BASELINE_PATH = BASELINE_DIR / "tests_baseline.txt"
CHECKPOINT_FIXTURE_ROOT = REPO_ROOT / "tests" / "_data" / "checkpoint_compat"

_IMPORT_SOURCE_SNAPSHOTS: ContextVar[dict[Path, _ImportSourceSnapshot] | None] = ContextVar(
    "decomposition_import_source_snapshots", default=None
)

AUDIT_SCOPES = ("src", "tests", "tools", "apps", "packages")
TEXT_SUFFIXES = {
    ".py",
    ".pyi",
    ".md",
    ".rst",
    ".toml",
    ".yaml",
    ".yml",
    ".json",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
}
EXTENSION_ENTRY_POINT_GROUP_NAMES = {
    "polisyos.fabric_connectors",
    "polisyos.scientist_governance_passes",
    "polisyos.foundry_methods",
    "polisyos.scientist_nodes",
    "polisyos.data_forge_domains",
    "polisyos.lex_normpacks",
    "polisyos.runtime_middlewares",
    "polisyos.norm_pack_providers",
}
PICKLE_PATTERNS = (
    "pickle.dump",
    "pickle.load",
    "pickle.dumps",
    "pickle.loads",
    "cloudpickle",
    "joblib.dump",
    "joblib.load",
    "torch.save",
    "torch.load",
    "dill",
)
REGISTRATION_PATTERNS = (
    "jax.tree_util.register_pytree_node",
    "jax.tree_util.register_pytree_node_class",
    "register_pytree_node",
    "register_pytree_node_class",
    "register_dataclass",
    "model_rebuild",
    "update_forward_refs",
    "discriminator",
)
PUBLIC_FACADE_FILES = {"__init__.py", "api.py", "_api.py"}

MOVE_TARGETS: Mapping[str, tuple[str, str]] = {
    "polisyos.scientist.feedback": (
        "polisyos.scientist.feedback.core",
        "Feedback loop logic becomes a package with explicit core/utils modules.",
    ),
}


@dataclass(frozen=True)
class Finding:
    gate: str
    message: str
    detail: str = ""

    def render(self) -> str:
        suffix = f" :: {self.detail}" if self.detail else ""
        return f"[{self.gate}] {self.message}{suffix}"


class ImportGraphInputError(RuntimeError):
    """Raised when a complete import graph cannot be built from selected source."""

    def __init__(self, message: str, *, source_snapshot: _ImportSourceSnapshot) -> None:
        super().__init__(message)
        self.source_snapshot = source_snapshot


class DynamicImportCollectionError(RuntimeError):
    """Raised when selected source cannot be completely inventoried."""


class DynamicImportReviewMetadataError(ValueError):
    """Raised when owner-supplied dynamic import review metadata is invalid."""


class DynamicImportSourcePathError(DynamicImportCollectionError):
    """Raised when a selected source path cannot be safely labeled in-repository."""


def _import_source_path(path: Path, *, repo_root: Path | None = None) -> str:
    """Return a lexical, repository-relative label without resolving symlinks."""
    try:
        return path.relative_to(repo_root if repo_root is not None else REPO_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _read_import_source_bytes(path: Path) -> bytes:
    """Read one selected source file so the same bytes can be hashed and parsed."""
    return path.read_bytes()


def _collect_import_source_snapshot(*, repo_root: Path | None = None) -> _ImportSourceSnapshot:
    """Enumerate and parse every source selected by the import-cycle gate."""
    source_root = _selected_source_root(repo_root)
    roots = (
        source_root / "polisyos" / "scientist",
        source_root / "polisyos" / "foundry",
    )
    return collect_import_graph_source_snapshot(
        repo_root=repo_root,
        roots=roots,
        path_labeler=_import_source_path,
        module_fqn=module_fqn_from_path,
        read_source_bytes=_read_import_source_bytes,
    )


@contextmanager
def _import_source_snapshot_session() -> Iterator[None]:
    """Reuse one immutable import-cycle source snapshot inside a report run."""
    token = _IMPORT_SOURCE_SNAPSHOTS.set({})
    try:
        yield
    finally:
        _IMPORT_SOURCE_SNAPSHOTS.reset(token)


def _shared_import_source_snapshot(*, repo_root: Path | None = None) -> _ImportSourceSnapshot:
    root = REPO_ROOT if repo_root is None else repo_root.resolve()
    cache = _IMPORT_SOURCE_SNAPSHOTS.get()
    if cache is not None and root in cache:
        return cache[root]
    snapshot = _collect_import_source_snapshot(repo_root=root)
    if cache is not None:
        cache[root] = snapshot
    return snapshot


def _import_source_errors(snapshot: _ImportSourceSnapshot) -> list[dict[str, Any]]:
    return import_graph_source_errors(snapshot)


def _import_graph_input_receipt(snapshot: _ImportSourceSnapshot) -> dict[str, Any]:
    """Build the complete, content-bound receipt for a deciding cycle-gate run."""
    source_root = _selected_source_root(snapshot.repo_root)
    roots = (
        source_root / "polisyos" / "scientist",
        source_root / "polisyos" / "foundry",
    )
    return build_import_graph_input_receipt(
        snapshot,
        roots=roots,
        repo_root=snapshot.repo_root,
        path_labeler=_import_source_path,
        graph_builder=collect_import_graph,
    )


def _rel(path: Path, *, repo_root: Path | None = None) -> str:
    return path.resolve().relative_to(repo_root if repo_root is not None else REPO_ROOT).as_posix()


def _diagnostic_path(path: Path, *, repo_root: Path | None = None) -> str:
    """Format a path for diagnostics without weakening repository containment checks.

    Validators may be given temporary paths by tests or callers. Keep `_rel`
    strict for inventory identities, but make an out-of-repository diagnostic
    useful instead of raising while handling the original input error.
    """
    try:
        return _rel(path, repo_root=repo_root)
    except OSError, RuntimeError, ValueError:
        return path.as_posix()


def _sha(value: str, length: int = 12) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="utf-8", errors="replace")


def _iter_text_files(*scopes: str) -> Iterable[Path]:
    ignored_parts = {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
        "_build",
        "_cache",
        ".venv",
        "node_modules",
    }
    for scope in scopes:
        root = REPO_ROOT / scope
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in TEXT_SUFFIXES:
                continue
            if ignored_parts.intersection(path.parts):
                continue
            yield path


def _parse_python(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except OSError, SyntaxError, UnicodeDecodeError:
        return None


def _shim_source_python_path(path: Path) -> Path:
    if path.is_dir():
        return path / "__init__.py"
    return path


def _selected_source_root(repo_root: Path | None) -> Path:
    return SRC_ROOT if repo_root is None else repo_root / "src"


def module_fqn_from_path(path: Path, *, repo_root: Path | None = None) -> str:
    rel = path.resolve().relative_to(_selected_source_root(repo_root).resolve()).with_suffix("")
    parts = rel.parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def path_from_module_fqn(module: str) -> Path:
    parts = module.split(".")
    if parts[0] != "polisyos":
        raise ValueError(f"Only polisyos modules are supported: {module}")
    return SRC_ROOT.joinpath(*parts).with_suffix(".py")


def loose_root_modules(package: str) -> list[dict[str, Any]]:
    root = SRC_ROOT / "polisyos" / package
    modules: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.py")):
        if path.name in PUBLIC_FACADE_FILES:
            continue
        source_fqn = module_fqn_from_path(path)
        target_fqn, reasoning = MOVE_TARGETS.get(
            source_fqn,
            (f"polisyos.{package}._internal.{path.stem.lstrip('_')}", "Default internal bucket."),
        )
        modules.append(
            {
                "package": package,
                "source_fqn": source_fqn,
                "target_fqn": target_fqn,
                "type": "internal" if path.stem.startswith("_") else "public",
                "source_path": _rel(path),
                "target_path": _rel(path_from_module_fqn(target_fqn)),
                "lines": len(path.read_text(encoding="utf-8").splitlines()),
                "reasoning": reasoning,
            }
        )
    return modules


def collect_move_map() -> list[dict[str, Any]]:
    return [*loose_root_modules("scientist"), *loose_root_modules("foundry")]


def _imported_module_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _imported_module_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _literal_string(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _call_pattern(
    node: ast.Call,
    *,
    call_name: str | None = None,
    first_argument_binding: _DynamicImportBinding | None = None,
    repo_root: Path | None = None,
) -> tuple[str, str, list[str]]:
    call_name = call_name or _imported_module_name(node.func)
    first_arg = _literal_string(node.args[0]) if node.args else None
    keyword_group = next(
        (_literal_string(keyword.value) for keyword in node.keywords if keyword.arg == "group"),
        None,
    )
    if first_arg is not None:
        pattern = first_arg
    elif keyword_group is not None:
        pattern = f"group:{keyword_group}"
    else:
        try:
            pattern = ast.unparse(node.args[0]) if node.args else ast.unparse(node)
        except Exception:
            pattern = "<dynamic>"
    allowed_targets = _allowed_targets_for_pattern(call_name, pattern, repo_root=repo_root)
    if not allowed_targets and first_argument_binding is not None:
        alternatives = _dynamic_binding_alternatives(first_argument_binding)
        if alternatives is not None and alternatives:
            values: list[str] = []
            for item in alternatives:
                if (
                    item.kind != "string"
                    or item.name is None
                    or not item.name.startswith("polisyos.")
                ):
                    values = []
                    break
                values.append(item.name.split(":", 1)[0])
            if values:
                allowed_targets = sorted(set(values))
    return call_name, pattern, allowed_targets


def _entry_point_targets(group: str, *, repo_root: Path | None = None) -> list[str]:
    root = repo_root if repo_root is not None else REPO_ROOT
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    groups = pyproject.get("project", {}).get("entry-points", {})
    raw = groups.get(group, {})
    targets: list[str] = []
    if isinstance(raw, dict):
        for value in raw.values():
            if isinstance(value, str):
                module = value.split(":", 1)[0]
                if module.startswith("polisyos."):
                    targets.append(module)
    return sorted(set(targets))


def _allowed_targets_for_pattern(
    call_name: str, pattern: str, *, repo_root: Path | None = None
) -> list[str]:
    if pattern.startswith("group:"):
        return _entry_point_targets(pattern.removeprefix("group:"), repo_root=repo_root)
    if pattern in EXTENSION_ENTRY_POINT_GROUP_NAMES:
        return _entry_point_targets(pattern, repo_root=repo_root)
    if call_name.endswith("entry_points") and pattern.startswith("polisyos."):
        return _entry_point_targets(pattern, repo_root=repo_root)
    if pattern.startswith("polisyos."):
        return [pattern.split(":", 1)[0]]
    return []


def _owner_for_path(path: Path, *, relative_path: str | None = None) -> str:
    rel = relative_path or _rel(path)
    if "/scientist/" in rel or rel.startswith("src/polisyos/scientist"):
        return "team-scientist"
    if "/foundry/" in rel or rel.startswith("src/polisyos/foundry"):
        return "team-foundry"
    if rel.startswith("tools/"):
        return "team-devx"
    if rel.startswith(("apps/", "packages/")):
        return "team-frontend"
    return "team-architecture"


def collect_import_graph(
    *,
    runtime_only: bool = False,
    source_snapshot: _ImportSourceSnapshot | None = None,
    allow_incomplete: bool = False,
) -> dict[str, Any]:
    """Collect the full AST baseline graph or its module-initialization import graph."""
    return _runtime_edges.collect_import_graph(
        runtime_only=runtime_only,
        source_snapshot=source_snapshot,
        allow_incomplete=allow_incomplete,
    )


def validate_pickle_fixtures() -> list[Finding]:
    """Check saved pickle fixtures against the selected source bindings."""
    return _inventories.validate_pickle_fixtures()


def validate_dynamic_imports(*, repo_root: Path | None = None) -> list[Finding]:
    """Reconcile the dynamic registry against the selected repository sources."""
    return _dynamic_registry.validate_dynamic_imports(repo_root=repo_root)


def validate_import_cycles(
    *, source_snapshot: _ImportSourceSnapshot | None = None, repo_root: Path | None = None
) -> list[Finding]:
    """Check the selected source graph against the same repository's cycle registry."""
    return _reports.validate_import_cycles(source_snapshot=source_snapshot, repo_root=repo_root)


def validate_public_surface_snapshot() -> list[Finding]:
    """Check the current public surface against the committed snapshot."""
    return _reports.validate_public_surface_snapshot()


def validate_schema_diff() -> list[Finding]:
    """Compare current schemas with the accepted baseline."""
    return _reports.validate_schema_diff()


def validate_reexport_shim_shapes(*, repo_root: Path | None = None) -> list[Finding]:
    """Validate Python re-export shims selected by the repository's manifest."""
    return _reports.validate_reexport_shim_shapes(repo_root=repo_root)


def validate_import_time_regression(
    threshold: float = 0.15, *, live: bool = False
) -> list[Finding]:
    """Measure live import times when requested and compare with the baseline."""
    return _reports.validate_import_time_regression(threshold, live=live)


def generate_blueprint(*, import_source_snapshot: _ImportSourceSnapshot | None = None) -> str:
    """Render the decomposition blueprint from the selected inventory."""
    return _reports.generate_blueprint(import_source_snapshot=import_source_snapshot)


def _print_import_graph_input_receipt(receipt: Mapping[str, Any]) -> None:
    """Print selector facts and every selected path/hash/outcome for text callers."""
    print("Import graph input receipt:")
    print(
        json.dumps(
            {
                "coverage_status": receipt["coverage_status"],
                "selected_count": receipt["selected_count"],
                "outcome_counts": receipt["outcome_counts"],
                "input_manifest_sha256": receipt["input_manifest_sha256"],
                "selector": receipt["selector"],
                "dispatch_resolution": receipt["observed_graphs"]["module_initialization"][
                    "dispatch_resolution"
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    for item in receipt["input_manifest"]:
        print(json.dumps(item, ensure_ascii=False, sort_keys=True))
    for error in receipt["discovery_errors"]:
        print(json.dumps(error, ensure_ascii=False, sort_keys=True))


def run_all_gates(
    *,
    live_import_time: bool = False,
    import_source_snapshot: _ImportSourceSnapshot | None = None,
) -> list[Finding]:
    findings: list[Finding] = []
    findings.extend(validate_dynamic_imports())
    findings.extend(validate_pickle_fixtures())
    findings.extend(validate_public_surface_snapshot())
    findings.extend(validate_import_cycles(source_snapshot=import_source_snapshot))
    findings.extend(validate_schema_diff())
    findings.extend(validate_reexport_shim_shapes())
    findings.extend(validate_import_time_regression(live=live_import_time))
    return findings


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    generate = subparsers.add_parser("generate", help="Write Phase 3A baselines and docs.")
    generate.add_argument("--import-runs", type=int, default=10)
    generate.add_argument("--skip-import-time", action="store_true")
    gate = subparsers.add_parser("gate", help="Run Phase 3A preflight gates.")
    gate.add_argument("--live-import-time", action="store_true")
    gate.add_argument("--output-json", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "generate":
        try:
            import_receipt = write_phase3a_artifacts(
                import_runs=args.import_runs,
                include_import_time=not args.skip_import_time,
            )
        except ImportGraphInputError as error:
            print(f"Phase 3A decomposition preflight artifacts NOT generated: {error}")
            _print_import_graph_input_receipt(_import_graph_input_receipt(error.source_snapshot))
            return 1
        except DynamicImportReviewMetadataError as error:
            print(f"Phase 3A decomposition preflight artifacts NOT generated: {error}")
            return 1
        print("Phase 3A decomposition preflight artifacts generated.")
        _print_import_graph_input_receipt(import_receipt)
        return 0

    import_source_snapshot = _collect_import_source_snapshot()
    import_receipt = _import_graph_input_receipt(import_source_snapshot)
    findings = run_all_gates(
        live_import_time=args.live_import_time,
        import_source_snapshot=import_source_snapshot,
    )
    payload = {
        "status": "failed" if findings else "passed",
        "finding_count": len(findings),
        "findings": [
            {"gate": finding.gate, "message": finding.message, "detail": finding.detail}
            for finding in findings
        ],
        "import_graph_input_receipt": import_receipt,
    }
    if args.output_json is not None:
        atomic_write_json(args.output_json, payload)
    _print_import_graph_input_receipt(import_receipt)
    if findings:
        print("Phase 3A decomposition preflight gates FAILED:")
        for finding in findings:
            print(f"- {finding.render()}")
        return 1
    print("Phase 3A decomposition preflight gates passed.")
    return 0


if __name__ == "__main__":
    from tools.quality.validation import decomposition_preflight

    raise SystemExit(decomposition_preflight.main())
