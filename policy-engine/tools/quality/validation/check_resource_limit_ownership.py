"""Check canonical ownership and downstream signals for selected resource limits.

The Python selector is all tracked src/polisyos/**/*.py plus the named owner
and consumer paths, so in-progress untracked work cannot disappear from the
audit. Two dashboard inputs are named explicitly. This checker does not claim
to classify every numeric constant in the repository as a defect.
"""

from __future__ import annotations

import argparse
import ast
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.lib.fs import iter_repository_files, measure_file_reads, measured_read_text

ROOT = Path(__file__).resolve().parents[3]
SOURCE_ROOT = Path("src/polisyos")
REQUIRED_PYTHON_PATHS = (
    "src/polisyos/core/contracts/resource_policy.py",
    "src/polisyos/runtime/http/resource_limits.py",
    "src/polisyos/runtime/http/authz_middleware.py",
    "src/polisyos/runtime/http/resource_binding.py",
    "src/polisyos/runtime/http/services/control/capabilities.py",
    "src/polisyos/runtime/http/openapi_contract.py",
    "src/polisyos/core/contracts/control.py",
    "src/polisyos/core/contracts/execution_plan.py",
    "src/polisyos/core/contracts/__init__.py",
    "src/polisyos/runtime/http/services/control/nl_pipeline.py",
    "src/polisyos/runtime/http/mutation_policy.py",
    "src/polisyos/runtime/http/services/artifact_inspector.py",
    "src/polisyos/runtime/http/routes/artifacts.py",
    "src/polisyos/runtime/http/temporary_artifact_egress.py",
    "src/polisyos/core/contracts/runtime.py",
    "tests/unit/runtime/http/test_artifact_inspector_service.py",
    "src/polisyos/runtime/http/services/control/run_lifecycle.py",
    "src/polisyos/runtime/http/services/control/job_nl_execution.py",
    "src/polisyos/runtime/http/app.py",
    "src/polisyos/runtime/http/container.py",
    "src/polisyos/runtime/http/services/control/workspace_loop_transition.py",
    "src/polisyos/runtime/quality/workspace/loop.py",
    "src/polisyos/runtime/quality/workspace/foundry_consumption.py",
    "src/polisyos/runtime/quality/workspace/s2_design_search_operation.py",
    "src/polisyos/pdc/_impl/layer2_design_search.py",
    "src/polisyos/runtime/quality/credal_reference.py",
    "src/polisyos/runtime/quality/credal_replay.py",
    "src/polisyos/runtime/http/services/run_index.py",
    "src/polisyos/runtime/http/services/control_plane_store.py",
    "src/polisyos/runtime/http/routes/runs.py",
    "src/polisyos/fabric/docs/backends/pdf.py",
    "src/polisyos/fabric/docs/normalize.py",
    "src/polisyos/fabric/docs/library.py",
    "src/polisyos/scholar/discover/http_fetch.py",
    "tests/unit/runtime/http/test_resource_limits.py",
    "tests/unit/runtime/http/test_workspace_loop_transition.py",
    "tests/unit/runtime/quality/test_workspace_foundry_consumption.py",
    "tests/unit/pdc/test_layer2_s2_design_search.py",
    "tests/unit/fabric/test_docs_pipeline.py",
    "tests/integration/fabric/test_http_document_library.py",
)
BODY_SETTING = "POLISYOS_RUNTIME_AUTHZ_MAX_BODY_BYTES"
POLICY = "src/polisyos/core/contracts/resource_policy.py"
LIMITS = "src/polisyos/runtime/http/resource_limits.py"
AUTHZ = "src/polisyos/runtime/http/authz_middleware.py"
BINDING = "src/polisyos/runtime/http/resource_binding.py"
CAPABILITIES = "src/polisyos/runtime/http/services/control/capabilities.py"
OPENAPI = "src/polisyos/runtime/http/openapi_contract.py"
REQUESTS = "src/polisyos/core/contracts/control.py"
EXECUTION_PLAN = "src/polisyos/core/contracts/execution_plan.py"
CONTRACT_PACKAGE = "src/polisyos/core/contracts/__init__.py"
NL = "src/polisyos/runtime/http/services/control/nl_pipeline.py"
MUTATION_POLICY = "src/polisyos/runtime/http/mutation_policy.py"
INSPECTOR = "src/polisyos/runtime/http/services/artifact_inspector.py"
ROUTE = "src/polisyos/runtime/http/routes/artifacts.py"
TEMPORARY_EGRESS = "src/polisyos/runtime/http/temporary_artifact_egress.py"
RUNTIME_CONTRACTS = "src/polisyos/core/contracts/runtime.py"
INSPECTOR_TEST = "tests/unit/runtime/http/test_artifact_inspector_service.py"
RUN_LIFECYCLE = "src/polisyos/runtime/http/services/control/run_lifecycle.py"
JOB_NL_EXECUTION = "src/polisyos/runtime/http/services/control/job_nl_execution.py"
APP = "src/polisyos/runtime/http/app.py"
CONTAINER = "src/polisyos/runtime/http/container.py"
WORKSPACE_TRANSITION = "src/polisyos/runtime/http/services/control/workspace_loop_transition.py"
WORKSPACE_LOOP = "src/polisyos/runtime/quality/workspace/loop.py"
FOUNDRY_CONSUMPTION = "src/polisyos/runtime/quality/workspace/foundry_consumption.py"
S2_OPERATION = "src/polisyos/runtime/quality/workspace/s2_design_search_operation.py"
PDC_DESIGN_SEARCH = "src/polisyos/pdc/_impl/layer2_design_search.py"
KREF = "src/polisyos/runtime/quality/credal_reference.py"
CREDAL_REPLAY = "src/polisyos/runtime/quality/credal_replay.py"
RUN_INDEX = "src/polisyos/runtime/http/services/run_index.py"
CONTROL_PLANE_STORE = "src/polisyos/runtime/http/services/control_plane_store.py"
RUNS_ROUTE = "src/polisyos/runtime/http/routes/runs.py"
PDF = "src/polisyos/fabric/docs/backends/pdf.py"
PDF_NORMALIZE = "src/polisyos/fabric/docs/normalize.py"
PDF_LIBRARY = "src/polisyos/fabric/docs/library.py"
SCHOLAR_HTTP_FETCH = "src/polisyos/scholar/discover/http_fetch.py"
PDF_UNIT_TEST = "tests/unit/fabric/test_docs_pipeline.py"
PDF_INTEGRATION_TEST = "tests/integration/fabric/test_http_document_library.py"
RUNTIME_LIMIT_TEST = "tests/unit/runtime/http/test_resource_limits.py"
WORKSPACE_TRANSITION_TEST = "tests/unit/runtime/http/test_workspace_loop_transition.py"
CAPACITY_PROFILE_VERSION = "policyos.gy.constraint_store_capacity.v1"
PDF_PAGE_SETTING = "POLISYOS_FABRIC_PDF_MAX_PAGES"
PDF_CHARACTER_SETTING = "POLISYOS_FABRIC_PDF_MAX_TEXT_CHARACTERS"
KREF_MEMORY_SETTING = "POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES"
KREF_PAGE_READ_SETTING = "POLISYOS_RUNTIME_KREF_PAGE_READ_BYTES"
MODEL_INPUT_PAGE_SIZE = "MODEL_INPUT_INVENTORY_PAGE_SIZE"
DASHBOARD = "apps/runtime-dashboard/src/features/artifacts/routes/ArtifactInspectorPage.tsx"
DASHBOARD_TEST = (
    "apps/runtime-dashboard/src/features/artifacts/routes/ArtifactInspectorPage.test.tsx"
)
CONSTANTS = {
    "MAX_PARALLEL_MODELS": "max_parallel_models",
    "MAX_NL_ITERATIONS": "max_nl_iterations",
    "ARTIFACT_PREVIEW_MAX_BYTES": "artifact_preview_max_bytes",
}
RESOURCE_SETTINGS = {
    "POLISYOS_RUNTIME_AUTHZ_MAX_BODY_BYTES",
    "POLISYOS_RUNTIME_PREVIEW_MAX_BYTES",
    "POLISYOS_RUNTIME_NL_MAX_ITERATIONS",
    "POLISYOS_RUNTIME_NL_MAX_PARALLEL_MODELS",
    "POLISYOS_RUNTIME_NL_LIMIT_EDITION",
    "POLISYOS_RUNTIME_NL_APPROVED_MAX_ITERATIONS",
    "POLISYOS_RUNTIME_NL_APPROVED_MAX_PARALLEL_MODELS",
    "POLISYOS_RUNTIME_NL_RESUME_HISTORY_WINDOW",
    "POLISYOS_RUNTIME_NL_RESUME_PAGE_SIZE",
    "POLISYOS_RUNTIME_CONSTRAINT_STORE_MAX_RECORDS",
    "POLISYOS_RUNTIME_ARTIFACT_CENSUS_MANIFEST_BYTES",
    "POLISYOS_RUNTIME_ARTIFACT_CENSUS_TOTAL_BYTES",
    "POLISYOS_RUNTIME_ARTIFACT_CENSUS_MAX_ENTRIES",
    "POLISYOS_RUNTIME_ARTIFACT_HANDOFF_TIMEOUT_SECONDS",
    "POLISYOS_RUNTIME_MUTATION_WIRE_BYTES",
    "POLISYOS_RUNTIME_MUTATION_DECODED_BYTES",
    "POLISYOS_RUNTIME_MUTATION_JSON_MAX_DEPTH",
    "POLISYOS_RUNTIME_MUTATION_JSON_MAX_ELEMENTS",
    "POLISYOS_RUNTIME_MUTATION_RECORD_BYTES",
    "POLISYOS_RUNTIME_MUTATION_RESERVATION_BYTES",
    "POLISYOS_RUNTIME_MUTATION_MIN_FREE_BYTES",
    "POLISYOS_RUNTIME_RAW_ADMISSION_BYTES",
    "POLISYOS_RUNTIME_PROTECTED_STAGING_BYTES",
    "POLISYOS_RUNTIME_RAW_JSON_MAX_DEPTH",
    "POLISYOS_RUNTIME_RAW_JSON_MAX_ELEMENTS",
    KREF_MEMORY_SETTING,
    KREF_PAGE_READ_SETTING,
    PDF_PAGE_SETTING,
    PDF_CHARACTER_SETTING,
}
MUTATION_LIMITS = (
    "mutation_response_limits",
    "mutation_json_limits",
    "mutation_record_limit",
    "mutation_record_reservation",
    "mutation_minimum_free_bytes",
)
MUTATION_LIMIT_CONSUMERS = {
    "mutation_response_limits": "dispatch",
    "mutation_json_limits": "dispatch",
    "mutation_record_limit": "dispatch",
    "mutation_record_reservation": "_requested_record_reservation",
    "mutation_minimum_free_bytes": "dispatch",
}
RESOURCE_SETTING_TOKENS = {
    "CAP",
    "CAPACITY",
    "CONCURRENCY",
    "DEPTH",
    "ELEMENTS",
    "ITERATIONS",
    "LIMIT",
    "MAX",
    "NODES",
    "PARALLEL",
    "ROWS",
    "SIZE",
    "BYTES",
    "ITEMS",
    "ARTIFACT",
    "TIMEOUT",
    "SECONDS",
    "WORKERS",
}
RESOURCE_SETTING_PREFIXES = (
    "POLISYOS_FABRIC_",
    "POLISYOS_RUNTIME_AUTHZ_",
    "POLISYOS_RUNTIME_PREVIEW_",
    "POLISYOS_RUNTIME_NL_",
    "POLISYOS_RUNTIME_CONSTRAINT_STORE_",
    "POLISYOS_RUNTIME_MUTATION_WIRE_",
    "POLISYOS_RUNTIME_MUTATION_DECODED_",
    "POLISYOS_RUNTIME_MUTATION_JSON_",
    "POLISYOS_RUNTIME_MUTATION_RECORD_",
    "POLISYOS_RUNTIME_MUTATION_RESERVATION_",
    "POLISYOS_RUNTIME_MUTATION_MIN_FREE_",
    "POLISYOS_RUNTIME_RAW_ADMISSION_",
    "POLISYOS_RUNTIME_PROTECTED_STAGING_",
    "POLISYOS_RUNTIME_RAW_JSON_",
    "POLISYOS_RUNTIME_ARTIFACT_",
    "POLISYOS_RUNTIME_KREF_",
)


@dataclass(frozen=True)
class Issue:
    code: str
    path: str
    detail: str


def _name(node: ast.AST | None) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _calls(tree: ast.AST, terminal: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _name(node.func).split(".")[-1] == terminal
    ]


def _function(tree: ast.AST | None, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    if tree is None:
        return None
    found = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    ]
    return found[0] if len(found) == 1 else None


def _class(tree: ast.AST | None, name: str) -> ast.ClassDef | None:
    if tree is None:
        return None
    found = [
        node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == name
    ]
    return found[0] if len(found) == 1 else None


def _class_method(
    tree: ast.AST | None, class_name: str, method_name: str
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    selected = _class(tree, class_name)
    if selected is None:
        return None
    found = [
        node
        for node in selected.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method_name
    ]
    return found[0] if len(found) == 1 else None


def _imports(tree: ast.AST | None, module: str, *, level: int | None = None) -> dict[str, str]:
    result: dict[str, str] = {}
    if tree is None:
        return result
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == module
            and (level is None or node.level == level)
        ):
            for alias in node.names:
                result[alias.asname or alias.name] = alias.name
    return result


def _resource_policy_imports(tree: ast.AST | None) -> dict[str, str]:
    """Collect imports through the public resource-policy contract facade."""
    return _imports(tree, "polisyos.core.contracts")


def _lazy_module_symbols(tree: ast.AST | None, module_name: str) -> set[str]:
    """Read the named lazy-re-export row that points to one owner module."""
    symbols: set[str] = set()
    if tree is None:
        return symbols
    named_exports = {
        target.id: {
            item.value
            for item in node.value.elts
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        }
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.Tuple, ast.List))
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if not isinstance(key, ast.Constant) or key.value != module_name:
                    continue
                if isinstance(value, (ast.Tuple, ast.List)):
                    symbols.update(
                        item.value
                        for item in value.elts
                        if isinstance(item, ast.Constant) and isinstance(item.value, str)
                    )
                elif isinstance(value, ast.Name):
                    symbols.update(named_exports.get(value.id, set()))
        if isinstance(node, ast.Assign):
            matches_module = any(
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == "_MODULE_SYMBOLS"
                and isinstance(target.slice, ast.Constant)
                and target.slice.value == module_name
                for target in node.targets
            )
            if matches_module and isinstance(node.value, (ast.Tuple, ast.List)):
                symbols.update(
                    item.value
                    for item in node.value.elts
                    if isinstance(item, ast.Constant) and isinstance(item.value, str)
                )
            elif matches_module and isinstance(node.value, ast.Name):
                symbols.update(named_exports.get(node.value.id, set()))
    return symbols


def _assignments(tree: ast.AST) -> list[tuple[str, Any]]:
    result: list[tuple[str, Any]] = []
    for node in getattr(tree, "body", ()):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            result.extend(
                (target.id, node.value.value)
                for target in node.targets
                if isinstance(target, ast.Name)
            )
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Constant)
        ):
            result.append((node.target.id, node.value.value))
    return result


def _has_name(tree: ast.AST, name: str) -> bool:
    return any(isinstance(node, ast.Name) and node.id == name for node in ast.walk(tree))


def _has_string_literal(tree: ast.AST, value: str) -> bool:
    return any(isinstance(node, ast.Constant) and node.value == value for node in ast.walk(tree))


def _dict_values(tree: ast.AST, field: str) -> list[ast.AST]:
    values = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            values.extend(
                value
                for key, value in zip(node.keys, node.values, strict=True)
                if isinstance(key, ast.Constant) and key.value == field
            )
    return values


def _configured_settings(tree: ast.AST) -> list[str]:
    constants = dict(_assignments(tree))
    result = []
    for call in _calls(tree, "_configured"):
        if not call.args:
            continue
        arg = call.args[0]
        value = (
            arg.value
            if isinstance(arg, ast.Constant)
            else constants.get(arg.id)
            if isinstance(arg, ast.Name)
            else None
        )
        if isinstance(value, str):
            result.append(value)
    for call in _calls(tree, "_bound"):
        if len(call.args) < 4:
            continue
        arg = call.args[3]
        value = (
            arg.value
            if isinstance(arg, ast.Constant)
            else constants.get(arg.id)
            if isinstance(arg, ast.Name)
            else None
        )
        if isinstance(value, str):
            result.append(value)
    # Expanded NL ceilings flow through a named approval helper rather than the
    # ordinary narrowing helper. Count only exact module constants supplied to
    # that helper; the full source check still catches literal environment reads.
    for call in _calls(tree, "_required_nl_approval"):
        if not call.args:
            continue
        arg = call.args[0]
        value = constants.get(arg.id) if isinstance(arg, ast.Name) else None
        if isinstance(value, str):
            result.append(value)
    return result


def _environment_settings(tree: ast.AST) -> list[str]:
    """Find literal settings read through common ``os.environ``/``getenv`` forms."""
    module_constants = dict(_assignments(tree))
    os_aliases = {"os"}
    environ_aliases: set[str] = set()
    getenv_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            os_aliases.update(
                alias.asname or alias.name for alias in node.names if alias.name == "os"
            )
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                local = alias.asname or alias.name
                if alias.name == "environ":
                    environ_aliases.add(local)
                elif alias.name == "getenv":
                    getenv_aliases.add(local)

    def is_environ(node: ast.AST) -> bool:
        return (isinstance(node, ast.Name) and node.id in environ_aliases) or (
            isinstance(node, ast.Attribute)
            and node.attr == "environ"
            and isinstance(node.value, ast.Name)
            and node.value.id in os_aliases
        )

    def setting_value(node: ast.AST) -> str | None:
        value = (
            node.value
            if isinstance(node, ast.Constant)
            else constants.get(node.id)
            if isinstance(node, ast.Name)
            else None
        )
        return value if isinstance(value, str) else None

    reads: set[tuple[int, int, str]] = set()
    scopes: list[ast.AST] = [
        tree,
        *[
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ],
    ]
    for scope in scopes:
        constants = module_constants | dict(_assignments(scope))
        for node in ast.walk(scope):
            if isinstance(node, ast.Call) and node.args:
                reads_environment = (
                    (isinstance(node.func, ast.Name) and node.func.id in getenv_aliases)
                    or (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "getenv"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id in os_aliases
                    )
                    or (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "get"
                        and is_environ(node.func.value)
                    )
                )
                setting = setting_value(node.args[0])
                if reads_environment and setting is not None:
                    reads.add((node.lineno, node.col_offset, setting))
            elif isinstance(node, ast.Subscript) and is_environ(node.value):
                setting = setting_value(node.slice)
                if setting is not None:
                    reads.add((node.lineno, node.col_offset, setting))
    return [setting for _, _, setting in sorted(reads)]


def _pdf_setting_declarations(tree: ast.AST) -> list[str]:
    return [
        value
        for _name, value in _assignments(tree)
        if value in {PDF_PAGE_SETTING, PDF_CHARACTER_SETTING}
    ]


def _is_resource_setting(name: str) -> bool:
    return name in RESOURCE_SETTINGS or (
        name.startswith(RESOURCE_SETTING_PREFIXES)
        and (
            bool(set(name.split("_")).intersection(RESOURCE_SETTING_TOKENS))
            or "HISTORY_WINDOW" in name
        )
    )


def _has_keyword_call(tree: ast.AST, callee: str, keyword: str, expected_name: str) -> bool:
    return any(
        any(
            item.arg == keyword
            and isinstance(item.value, ast.Name)
            and item.value.id == expected_name
            for item in call.keywords
        )
        for call in _calls(tree, callee)
    )


def _has_keyword_attribute_call(
    tree: ast.AST, callee: str, keyword: str, expected_attribute: str
) -> bool:
    return any(
        any(
            item.arg == keyword and _name(item.value) == expected_attribute
            for item in call.keywords
        )
        for call in _calls(tree, callee)
    )


def _verifies_against_runtime_capacity_owner(tree: ast.AST) -> bool:
    expected_owner_is_resolved = any(
        isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "expected" for target in node.targets)
        and isinstance(node.value, ast.Call)
        and _name(node.value.func).split(".")[-1] == "constraint_store_capacity_profile"
        for node in ast.walk(tree)
    )
    verifies_from_expected = any(
        any(
            keyword.arg == "constraints"
            and isinstance(keyword.value, ast.Call)
            and _name(keyword.value.func) == "dict"
            and keyword.value.args
            and _name(keyword.value.args[0]) == "expected.constraints"
            for keyword in call.keywords
        )
        and any(
            keyword.arg == "requested" and _name(keyword.value) == "expected.requested"
            for keyword in call.keywords
        )
        and any(
            keyword.arg == "profile_version" and _name(keyword.value) == "expected.profile_version"
            for keyword in call.keywords
        )
        for call in _calls(tree, "verify_constraint_store_capacity")
    )
    return expected_owner_is_resolved and verifies_from_expected


def _has_profile_dump(tree: ast.AST, profile_name: str) -> bool:
    return any(_model_dumped_from(node, profile_name) for node in ast.walk(tree))


def _has_attribute(tree: ast.AST, attribute: str) -> bool:
    return any(
        isinstance(node, ast.Attribute) and node.attr == attribute for node in ast.walk(tree)
    )


def _unpacks_call(tree: ast.AST, callee: str, expected_names: set[str]) -> bool:
    return any(
        isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and _name(node.value.func).split(".")[-1] == callee
        and any(
            isinstance(target, (ast.Tuple, ast.List))
            and {item.id for item in target.elts if isinstance(item, ast.Name)} == expected_names
            for target in node.targets
        )
        for node in ast.walk(tree)
    )


def _model_dumped_from(node: ast.AST, profile_name: str) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "model_dump"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == profile_name
        and any(
            keyword.arg == "mode"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "json"
            for keyword in node.keywords
        )
    )


def _profile_value_is_bound(node: ast.AST, profile_name: str) -> bool:
    return (isinstance(node, ast.Name) and node.id == profile_name) or _model_dumped_from(
        node, profile_name
    )


def _field_uses_constant(
    tree: ast.AST | None, class_name: str, field_name: str, constant_name: str
) -> bool:
    selected = _class(tree, class_name)
    if selected is None:
        return False
    for node in selected.body:
        if not isinstance(node, ast.AnnAssign) or _name(node.target) != field_name:
            continue
        if not isinstance(node.value, ast.Call):
            return False
        return any(
            keyword.arg == "max_length"
            and isinstance(keyword.value, ast.Name)
            and keyword.value.id == constant_name
            for keyword in node.value.keywords
        )
    return False


def _argument_default(node: ast.AST | None, argument_name: str) -> ast.AST | None:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    positional = [*node.args.posonlyargs, *node.args.args]
    positional_default_offset = len(positional) - len(node.args.defaults)
    for index, argument in enumerate(positional):
        if argument.arg == argument_name and index >= positional_default_offset:
            return node.args.defaults[index - positional_default_offset]
    for argument, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
        if argument.arg == argument_name:
            return default
    return None


def _is_name(node: ast.AST | None, value: str) -> bool:
    return isinstance(node, ast.Name) and node.id == value


def _is_legacy_128_page_bound(node: ast.AST | None) -> bool:
    """Accept the retained store page method's documented historical 128 bound."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    default = _argument_default(node, "limit")
    has_legacy_upper_bound = any(
        isinstance(item, ast.Compare)
        and any(
            isinstance(value, ast.Name) and value.id == "limit"
            for value in (item.left, *item.comparators)
        )
        and any(
            isinstance(value, ast.Constant) and value.value == 128 for value in item.comparators
        )
        for item in ast.walk(node)
    )
    return isinstance(default, ast.Constant) and default.value == 128 and has_legacy_upper_bound


def _get_query_page_size_is_bound(node: ast.AST | None) -> bool:
    default = _argument_default(node, "model_input_page_size")
    if not isinstance(default, ast.Call) or _name(default.func).split(".")[-1] != "Query":
        return False
    values = {keyword.arg: keyword.value for keyword in default.keywords}
    return (
        _is_name(values.get("default"), MODEL_INPUT_PAGE_SIZE)
        and isinstance(values.get("ge"), ast.Constant)
        and values["ge"].value == 1
        and _is_name(values.get("le"), MODEL_INPUT_PAGE_SIZE)
    )


def analyse_sources(sources: dict[str, str]) -> dict[str, Any]:
    """Analyze a caller-supplied source map. Missing and malformed inputs fail closed."""
    issues: list[Issue] = []
    trees: dict[str, ast.Module] = {}
    for path, source in sorted(sources.items()):
        if not path.endswith(".py"):
            continue
        try:
            trees[path] = ast.parse(source, filename=path)
        except SyntaxError as exc:
            issues.append(Issue("source_syntax_unsupported", path, str(exc.lineno)))

    owner = trees.get(LIMITS)
    owner_literals = (
        [name for name, value in _assignments(owner) if value == BODY_SETTING] if owner else []
    )
    declarations = [
        path
        for path, tree in trees.items()
        if any(
            name == "_BODY_SETTING" and value == BODY_SETTING for name, value in _assignments(tree)
        )
    ]
    if owner is None or owner_literals.count("_BODY_SETTING") != 1 or declarations != [LIMITS]:
        issues.append(Issue("body_limit_owner_missing_or_duplicated", LIMITS, repr(declarations)))
    else:
        if not any(_name(call.func).endswith("environ.get") for call in _calls(owner, "get")):
            issues.append(Issue("body_limit_owner_not_live", LIMITS, "no environment read"))
        if _function(owner, "authorization_body_limit") is None:
            issues.append(Issue("body_limit_resolver_missing", LIMITS, "definition missing"))

    if owner is not None:
        pdf_environment_declarations = [
            setting for tree in trees.values() for setting in _pdf_setting_declarations(tree)
        ]
        configured_settings = (
            _configured_settings(owner)
            + _environment_settings(owner)
            + (_environment_settings(trees[KREF]) if KREF in trees else [])
            + pdf_environment_declarations
        )
        missing_settings = sorted(RESOURCE_SETTINGS - set(configured_settings))
        duplicate_settings = sorted(
            setting
            for setting in set(configured_settings)
            if configured_settings.count(setting) != 1
        )
        unexpected_settings = sorted(set(configured_settings) - RESOURCE_SETTINGS)
        if missing_settings or duplicate_settings or unexpected_settings:
            issues.append(
                Issue(
                    "resource_setting_inventory_drift",
                    LIMITS,
                    f"missing={missing_settings}, duplicated={duplicate_settings}, unexpected={unexpected_settings}",
                )
            )

    policy = trees.get(POLICY)
    capacity_resolver = _function(policy, "resolve_constraint_store_capacity")
    capacity_verifier = _function(policy, "verify_constraint_store_capacity")
    policy_constants = dict(_assignments(policy)) if policy is not None else {}
    expected_policy_constants = {
        "CONSTRAINT_STORE_CAPACITY_OPERATION": "constraint_store_snapshot",
        "CONSTRAINT_STORE_CAPACITY_UNIT": "constraint_records",
        "CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION": CAPACITY_PROFILE_VERSION,
        "CONSTRAINT_STORE_CAPACITY_DEFAULT_OWNER": "constraint_store_owner",
        "CONSTRAINT_STORE_CAPACITY_DEFAULT": 40,
    }
    if (
        policy is None
        or capacity_resolver is None
        or capacity_verifier is None
        or any(
            policy_constants.get(key) != value for key, value in expected_policy_constants.items()
        )
        or not _calls(capacity_resolver, "resolve_limit")
        or not _has_name(capacity_resolver, "CONSTRAINT_STORE_CAPACITY_OPERATION")
        or not _has_name(capacity_resolver, "CONSTRAINT_STORE_CAPACITY_UNIT")
        or not _has_name(capacity_verifier, "verify_limit")
    ):
        issues.append(
            Issue(
                "constraint_capacity_policy_owner_drift",
                POLICY,
                "one versioned shared resolver and verifier",
            )
        )

    capacity_profile_factory = _function(owner, "constraint_store_capacity_profile")
    capacity_profile_verifier = _function(owner, "verify_runtime_constraint_store_capacity_profile")
    capacity_setting_declarations = [
        (path, name)
        for path, tree in trees.items()
        for name, value in _assignments(tree)
        if value == "POLISYOS_RUNTIME_CONSTRAINT_STORE_MAX_RECORDS"
    ]
    if (
        owner is None
        or capacity_profile_factory is None
        or capacity_profile_verifier is None
        or capacity_setting_declarations != [(LIMITS, "_CONSTRAINT_STORE_CAPACITY_SETTING")]
        or not _calls(capacity_profile_factory, "_configured")
        or not _calls(capacity_profile_factory, "resolve_constraint_store_capacity")
        or not _has_name(capacity_profile_factory, "CONSTRAINT_STORE_CAPACITY_DEFAULT")
        or not _has_name(capacity_profile_factory, "JSON_SAFE_INTEGER_MAX")
        or not _verifies_against_runtime_capacity_owner(capacity_profile_verifier)
    ):
        issues.append(
            Issue(
                "constraint_capacity_runtime_owner_drift",
                LIMITS,
                "one server-owned setting resolved through the shared typed policy",
            )
        )

    app = trees.get(APP)
    app_factory = _function(app, "create_runtime_api_app")
    app_limit_imports = _imports(app, "polisyos.runtime.http.resource_limits")
    app_capacity_factory = next(
        (
            alias
            for alias, source in app_limit_imports.items()
            if source == "constraint_store_capacity_profile"
        ),
        None,
    )
    container = trees.get(CONTAINER)
    container_config_init = _class_method(container, "RuntimeContainerConfig", "__post_init__")
    container_startup = _class_method(container, "RuntimeServiceContainer", "startup")
    service_init = _class_method(trees.get(RUN_LIFECYCLE), "ControlPlaneService", "__init__")
    transition = trees.get(WORKSPACE_TRANSITION)
    workspace_loop = trees.get(WORKSPACE_LOOP)
    loop_init = _class_method(workspace_loop, "WorkspaceLoop", "__init__")
    loop_intent = _class_method(workspace_loop, "WorkspaceLoop", "run_intent")
    loop_s2 = _class_method(
        workspace_loop, "WorkspaceLoop", "execute_registered_s2_design_search_operation"
    )
    s2_execute = _function(trees.get(S2_OPERATION), "execute_s2_design_search_operation")
    pdc_run = _function(trees.get(PDC_DESIGN_SEARCH), "run_s2_shadow_design_loop")
    pdc_store = _function(trees.get(PDC_DESIGN_SEARCH), "_constraint_store")
    foundry_init = _class_method(
        trees.get(FOUNDRY_CONSUMPTION), "ConstraintStoreIngestor", "__init__"
    )
    foundry_packet = _class_method(
        trees.get(FOUNDRY_CONSUMPTION), "ConstraintStoreIngestor", "_current_packet"
    )
    transition_workspace_calls = _calls(transition, "WorkspaceLoop") if transition else []
    transition_passes_profile = len(transition_workspace_calls) == 3 and all(
        any(
            keyword.arg == "constraint_capacity_profile"
            and _name(keyword.value) == "self._constraint_store_capacity_profile"
            for keyword in call.keywords
        )
        for call in transition_workspace_calls
    )
    capacity_service_flow = (
        app is not None
        and app_factory is not None
        and app_capacity_factory is not None
        and any(
            isinstance(call.func, ast.Name) and call.func.id == app_capacity_factory
            for call in _calls(app_factory, app_capacity_factory)
        )
        and _has_keyword_call(
            app_factory,
            "RuntimeContainerConfig",
            "constraint_store_capacity_profile",
            "constraint_capacity_profile",
        )
        and container_config_init is not None
        and _has_name(container_config_init, "verify_runtime_constraint_store_capacity_profile")
        and container_startup is not None
        and _has_keyword_attribute_call(
            container_startup,
            "ControlPlaneService",
            "constraint_store_capacity_profile",
            "self.config.constraint_store_capacity_profile",
        )
        and service_init is not None
        and _has_name(service_init, "verify_runtime_constraint_store_capacity_profile")
        and _has_attribute(service_init, "_constraint_store_capacity_profile")
        and transition_passes_profile
        and loop_init is not None
        and _has_name(loop_init, "verify_constraint_store_capacity")
        and loop_s2 is not None
        and _has_keyword_attribute_call(
            loop_s2,
            "execute_s2_design_search_operation",
            "constraint_capacity_profile",
            "self._constraint_capacity_profile",
        )
        and s2_execute is not None
        and _has_keyword_call(
            s2_execute,
            "run_s2_shadow_design_loop",
            "constraint_capacity_profile",
            "constraint_capacity_profile",
        )
        and pdc_run is not None
        and _has_keyword_call(
            pdc_run,
            "_constraint_store",
            "capacity_profile",
            "constraint_capacity_profile",
        )
        and pdc_store is not None
        and _has_name(pdc_store, "verify_constraint_store_capacity")
        and _has_name(pdc_store, "posture_update_count")
        and _has_attribute(pdc_store, "constraint_store_updates")
        and _has_string_literal(pdc_store, "constraint_store_capacity_profile_exceeded")
        and _has_attribute(pdc_store, "effective")
        and loop_intent is not None
        and _has_keyword_attribute_call(
            loop_intent,
            "ConstraintStoreIngestor",
            "capacity_profile",
            "self._constraint_capacity_profile",
        )
        and foundry_init is not None
        and _has_name(foundry_init, "verify_constraint_store_capacity")
        and foundry_packet is not None
        and _has_name(foundry_packet, "verify_constraint_store_capacity")
    )
    if not capacity_service_flow:
        issues.append(
            Issue(
                "constraint_capacity_service_flow_drift",
                WORKSPACE_TRANSITION,
                "server profile must reach and be recomputed by both live consumers",
            )
        )

    pdf = trees.get(PDF)
    pdf_profile = _class(pdf, "PdfExtractionProfile")
    pdf_host_limit = _function(pdf, "_read_host_limit")
    pdf_resolver = _function(pdf, "resolve_pdf_resource_profile")
    pdf_verifier = _function(pdf, "verify_pdf_resource_profile")
    pdf_extract = _function(pdf, "extract_pdf_pages")
    pdf_assignments = dict(_assignments(pdf)) if pdf is not None else {}
    pdf_setting_declarations = sorted(
        (path, name, value)
        for path, tree in trees.items()
        for name, value in _assignments(tree)
        if value in {PDF_PAGE_SETTING, PDF_CHARACTER_SETTING}
    )
    pdf_settings_valid = (
        pdf_assignments.get("PDF_TEXT_PAGE_LIMIT_ENV") == PDF_PAGE_SETTING
        and pdf_assignments.get("PDF_TEXT_CHARACTER_LIMIT_ENV") == PDF_CHARACTER_SETTING
        and sum(value == PDF_PAGE_SETTING for _name, value in _assignments(pdf)) == 1
        and sum(value == PDF_CHARACTER_SETTING for _name, value in _assignments(pdf)) == 1
        and pdf_setting_declarations
        == [
            (PDF, "PDF_TEXT_CHARACTER_LIMIT_ENV", PDF_CHARACTER_SETTING),
            (PDF, "PDF_TEXT_PAGE_LIMIT_ENV", PDF_PAGE_SETTING),
        ]
    )
    pdf_resolver_settings = {
        arg.id
        for call in (_calls(pdf_resolver, "_read_host_limit") if pdf_resolver else [])
        for arg in call.args[:1]
        if isinstance(arg, ast.Name)
    }
    pdf_owner_flow = (
        pdf is not None
        and pdf_settings_valid
        and pdf_profile is not None
        and pdf_host_limit is not None
        and any(_name(call.func) == "os.environ.get" for call in _calls(pdf_host_limit, "get"))
        and pdf_resolver is not None
        and pdf_resolver_settings == {"PDF_TEXT_PAGE_LIMIT_ENV", "PDF_TEXT_CHARACTER_LIMIT_ENV"}
        and _calls(pdf_resolver, "_profile_from_host_limits")
        and pdf_verifier is not None
        and _calls(pdf_verifier, "resolve_pdf_resource_profile")
        and _calls(pdf_verifier, "verify_limit")
        and pdf_extract is not None
        and _calls(pdf_extract, "verify_pdf_resource_profile")
        and _has_name(pdf_extract, "page_limit")
        and _has_name(pdf_extract, "character_limit")
    )
    pdf_normalize = _function(trees.get(PDF_NORMALIZE), "_normalized_document_payload")
    pdf_normalize_doc = _function(trees.get(PDF_NORMALIZE), "normalize_doc")
    pdf_replay = _function(trees.get(PDF_NORMALIZE), "_replay_normalized_document_payload")
    pdf_library_persist = _function(trees.get(PDF_LIBRARY), "persist_http_document")
    pdf_library_replay = _function(trees.get(PDF_LIBRARY), "_replay_normalized_member")
    scholar_capture = _function(trees.get(SCHOLAR_HTTP_FETCH), "capture_url_document")
    pdf_production_flow = (
        pdf_normalize is not None
        and _has_name(pdf_normalize, "resolve_pdf_resource_profile")
        and _has_name(pdf_normalize, "verify_pdf_resource_profile")
        and _has_keyword_call(pdf_normalize, "extract_pdf_pages", "profile", "profile")
        and _has_profile_dump(pdf_normalize, "profile")
        and pdf_normalize_doc is not None
        and _calls(pdf_normalize_doc, "_normalized_document_payload")
        and pdf_library_persist is not None
        and _calls(pdf_library_persist, "normalize_doc")
        and scholar_capture is not None
        and _calls(scholar_capture, "persist_http_document")
    )
    if not pdf_owner_flow or not pdf_production_flow:
        issues.append(
            Issue(
                "pdf_capacity_owner_or_producer_flow_drift",
                PDF,
                "host settings must govern profile, normalization, and extraction",
            )
        )
    pdf_replay_flow = (
        pdf_replay is not None
        and _has_name(pdf_replay, "verify_pdf_resource_profile")
        and _has_keyword_call(
            pdf_replay,
            "_normalized_document_payload",
            "pdf_profile",
            "profile",
        )
        and pdf_library_replay is not None
        and _calls(pdf_library_replay, "_replay_normalized_document_payload")
    )
    if not pdf_replay_flow:
        issues.append(
            Issue(
                "pdf_capacity_replay_flow_drift",
                PDF_LIBRARY,
                "persisted profile must be reverified before normalized PDF replay",
            )
        )
    pdf_unit_tests = trees.get(PDF_UNIT_TEST)
    pdf_integration_tests = trees.get(PDF_INTEGRATION_TEST)
    pdf_tests_present = (
        _function(
            pdf_unit_tests, "test_default_pdf_profile_preserves_the_historical_v1_payload_hash"
        )
        is not None
        and _function(
            pdf_unit_tests, "test_pdf_profile_uses_host_limits_and_rejects_a_broader_replay"
        )
        is not None
        and _function(
            pdf_integration_tests,
            "test_host_profile_reads_page_186_and_replays_only_under_current_authorization",
        )
        is not None
    )
    if not pdf_tests_present:
        issues.append(
            Issue(
                "pdf_capacity_test_coverage_missing",
                PDF_UNIT_TEST,
                "legacy v1 replay and configured production/replay controls",
            )
        )

    kref = trees.get(KREF)
    kref_resolver = _function(kref, "resolve_credal_reference_index_storage_policy")
    kref_setting_declarations = [
        (path, name)
        for path, tree in trees.items()
        for name, value in _assignments(tree)
        if value == KREF_MEMORY_SETTING
    ]
    kref_builder = _class_method(kref, "_CredalReferenceEdgeIndexBuilder", "add")
    kref_builder_init = _class_method(kref, "_CredalReferenceEdgeIndexBuilder", "__init__")
    kref_build = _function(kref, "build_credal_reference")
    kref_limit_calls = _calls(kref_resolver, "resolve_limit") if kref_resolver else []
    kref_limit_is_bound = any(
        any(
            keyword.arg == "operation"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "credal_reference.edge_index"
            for keyword in call.keywords
        )
        and any(
            keyword.arg == "unit"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "serialized_payload_bytes"
            for keyword in call.keywords
        )
        and any(
            keyword.arg == "profile_version"
            and _is_name(keyword.value, "_CREDAL_REFERENCE_INDEX_MEMORY_PROFILE_VERSION")
            for keyword in call.keywords
        )
        and any(
            keyword.arg == "constraints"
            and isinstance(keyword.value, ast.Dict)
            and any(
                isinstance(key, ast.Constant)
                and key.value == "deployment"
                and _is_name(value, "memory_payload_bytes")
                for key, value in zip(keyword.value.keys, keyword.value.values, strict=True)
            )
            for keyword in call.keywords
        )
        for call in kref_limit_calls
    )
    kref_policy_is_resolved = (
        any(
            any(
                keyword.arg == "memory_payload_bytes"
                and isinstance(keyword.value, ast.Call)
                and _name(keyword.value.func).split(".")[-1] == "resolve_limit"
                for keyword in call.keywords
            )
            for call in _calls(kref_resolver, "CredalReferenceIndexStoragePolicy")
        )
        if kref_resolver
        else False
    )
    kref_replacement = _function(kref, "replace_reference_edge")
    kref_owner_flow = (
        kref is not None
        and kref_setting_declarations == [(KREF, "_CREDAL_REFERENCE_INDEX_MEMORY_SETTING")]
        and sorted(_environment_settings(kref))
        == sorted([KREF_MEMORY_SETTING, KREF_PAGE_READ_SETTING])
        and dict(_assignments(kref)).get("_CREDAL_REFERENCE_INDEX_MEMORY_PROFILE_VERSION")
        == "policyos.runtime.credal_reference.index_memory.v1"
        and kref_resolver is not None
        and any(_name(call.func) == "os.environ.get" for call in _calls(kref_resolver, "get"))
        and kref_limit_is_bound
        and kref_policy_is_resolved
        and _has_name(kref_resolver, "_CREDAL_REFERENCE_INDEX_MEMORY_DEFAULT_BYTES")
        and _has_name(kref_resolver, "int")
        and _has_name(kref_resolver, "_CREDAL_REFERENCE_INDEX_MEMORY_SETTING")
        and _has_name(kref_resolver, "_CREDAL_REFERENCE_INDEX_MEMORY_PROFILE_VERSION")
        and kref_builder_init is not None
        and _has_name(kref_builder_init, "storage_policy")
        and kref_builder is not None
        and _has_attribute(kref_builder, "in_memory_payload_bytes")
        and kref_build is not None
        and _calls(kref_build, "resolve_credal_reference_index_storage_policy")
        and any(
            _name(call.func) == "_CredalReferenceEdgeIndexBuilder"
            and any(_is_name(argument, "resolved_storage_policy") for argument in call.args)
            for call in ast.walk(kref_build)
            if isinstance(call, ast.Call)
        )
        and kref_replacement is not None
        and _calls(kref_replacement, "resolve_credal_reference_index_storage_policy")
        and _calls(kref_replacement, "_CredalReferenceEdgeIndexBuilder")
    )
    if not kref_owner_flow:
        issues.append(
            Issue(
                "kref_index_memory_owner_or_consumer_drift",
                KREF,
                "one deployment setting must resolve a typed spill threshold consumed by the full edge-index builder",
            )
        )

    kref_page_read_setting_declarations = [
        (path, name)
        for path, tree in trees.items()
        for name, value in _assignments(tree)
        if value == KREF_PAGE_READ_SETTING
    ]
    kref_page_read_resolver = _function(kref, "resolve_credal_replay_read_limits")
    kref_page_read_limit_calls = (
        _calls(kref_page_read_resolver, "resolve_limit") if kref_page_read_resolver else []
    )
    kref_page_read_limit_is_bound = any(
        any(
            keyword.arg == "operation"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "credal_reference.replay_page_read"
            for keyword in call.keywords
        )
        and any(
            keyword.arg == "unit"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "serialized_payload_bytes"
            for keyword in call.keywords
        )
        and any(
            keyword.arg == "profile_version"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "policyos.runtime.credal_reference.replay_page_read.v1"
            for keyword in call.keywords
        )
        and any(
            keyword.arg == "constraints"
            and isinstance(keyword.value, ast.Dict)
            and any(
                isinstance(key, ast.Constant)
                and key.value == "deployment"
                and _is_name(value, "requested")
                for key, value in zip(keyword.value.keys, keyword.value.values, strict=True)
            )
            for keyword in call.keywords
        )
        for call in kref_page_read_limit_calls
    )
    kref_page_read_limits_returned = (
        kref_page_read_resolver is not None
        and isinstance(kref_page_read_resolver.returns, ast.BinOp)
        and isinstance(kref_page_read_resolver.returns.op, ast.BitOr)
        and _name(kref_page_read_resolver.returns.left) == "artifacts.CoreJsonReadLimits"
        and isinstance(kref_page_read_resolver.returns.right, ast.Constant)
        and kref_page_read_resolver.returns.right.value is None
        and any(
            _name(call.func) == "artifacts.CoreJsonReadLimits"
            and all(
                _is_name(
                    next(
                        (keyword.value for keyword in call.keywords if keyword.arg == field),
                        None,
                    ),
                    "selected",
                )
                for field in ("max_bytes", "max_elements", "max_manifest_bytes")
            )
            for call in _calls(kref_page_read_resolver, "CoreJsonReadLimits")
        )
    )
    kref_page_read_owner_flow = (
        kref_page_read_setting_declarations == [(KREF, "_CREDAL_REPLAY_PAGE_READ_SETTING")]
        and kref_page_read_resolver is not None
        and any(
            _name(call.func) == "os.environ.get" for call in _calls(kref_page_read_resolver, "get")
        )
        and _has_name(kref_page_read_resolver, "_CREDAL_REPLAY_PAGE_READ_SETTING")
        and _has_name(kref_page_read_resolver, "requested")
        and _has_name(kref_page_read_resolver, "selected")
        and kref_page_read_limit_is_bound
        and kref_page_read_limits_returned
    )
    if not kref_page_read_owner_flow:
        issues.append(
            Issue(
                "kref_replay_page_read_budget_owner_drift",
                KREF,
                "one deployment setting must resolve the typed optional byte budget under the replay-page policy",
            )
        )

    credal_replay = trees.get(CREDAL_REPLAY)
    pages_to_reference = _function(credal_replay, "_pages_to_reference")
    read_page = _function(credal_replay, "_read_page")
    replay_resolver_imports = _imports(credal_replay, "polisyos.runtime.quality.credal_reference")
    replay_resolver_alias = next(
        (
            alias
            for alias, source in replay_resolver_imports.items()
            if source == "resolve_credal_replay_read_limits"
        ),
        None,
    )
    replay_resolver_calls = (
        _calls(pages_to_reference, replay_resolver_alias) if replay_resolver_alias else []
    )
    page_loop = (
        next(
            (
                node
                for node in ast.walk(pages_to_reference)
                if isinstance(node, ast.For)
                and any(
                    isinstance(child, ast.Attribute) and child.attr == "page_refs"
                    for child in ast.walk(node.iter)
                )
            ),
            None,
        )
        if pages_to_reference
        else None
    )
    page_read_limits_default = _argument_default(read_page, "limits")
    bounded_read_calls = _calls(read_page, "read_core_json_artifact_bounded") if read_page else []
    bounded_read_branch = (
        any(
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and _is_name(node.test.left, "limits")
            and any(
                isinstance(value, ast.Constant) and value.value is None
                for value in node.test.comparators
            )
            and any(
                isinstance(child, ast.Call)
                and _name(child.func).split(".")[-1] == "read_core_json_artifact_bounded"
                for statement in node.orelse
                for child in ast.walk(statement)
            )
            and not any(
                isinstance(child, ast.Call) and _name(child.func).split(".")[-1] == "get_bytes"
                for statement in node.orelse
                for child in ast.walk(statement)
            )
            for node in ast.walk(read_page)
        )
        if read_page
        else False
    )
    replay_page_read_flow = (
        pages_to_reference is not None
        and read_page is not None
        and replay_resolver_alias is not None
        and len(replay_resolver_calls) == 1
        and page_loop is not None
        and replay_resolver_calls[0].lineno < page_loop.lineno
        and _has_attribute(pages_to_reference, "CoreJSONArtifactBoundedMemberReader")
        and _has_keyword_call(pages_to_reference, "_read_page", "limits", "read_limits")
        and any(
            isinstance(default, ast.Constant) and default.value is None
            for default in (page_read_limits_default,)
        )
        and _has_keyword_call(read_page, "read_core_json_artifact_bounded", "limits", "limits")
        and bounded_read_calls
        and bounded_read_branch
    )
    if not replay_page_read_flow:
        issues.append(
            Issue(
                "kref_replay_page_read_budget_flow_drift",
                CREDAL_REPLAY,
                "resolve before page iteration, pass the same limit to the bounded reader, and keep unbounded reads confined to the no-limit branch",
            )
        )

    contracts = trees.get(RUNTIME_CONTRACTS)
    page_size_constants = [
        value for name, value in _assignments(contracts) if name == MODEL_INPUT_PAGE_SIZE
    ]
    page_validator = _function(contracts, "_validate_model_input_window")
    action_envelope_bound = _field_uses_constant(
        contracts,
        "RunModelInputUseActionsProjection",
        "actions",
        MODEL_INPUT_PAGE_SIZE,
    )
    observation_envelope_bound = _field_uses_constant(
        contracts,
        "RunModelInputInitialObservationsProjection",
        "observations",
        MODEL_INPUT_PAGE_SIZE,
    )
    run_index = trees.get(RUN_INDEX)
    inventory_window = _class(run_index, "RunInventoryWindow")
    inventory_window_limit = None
    if inventory_window is not None:
        inventory_window_limit = next(
            (
                node.value
                for node in inventory_window.body
                if isinstance(node, ast.AnnAssign) and _name(node.target) == "limit"
            ),
            None,
        )
    inventory_select = _class_method(run_index, "RunInventoryWindow", "select")
    store = trees.get(CONTROL_PLANE_STORE)
    store_imports = _imports(store, "polisyos.core.contracts.runtime")
    store_page_validator = _class_method(
        store, "ControlPlaneStore", "_validate_model_input_inventory_page"
    )
    legacy_store_page = _class_method(
        store, "ControlPlaneStore", "list_generic_model_input_initial_frontiers_by_source"
    )
    runs_route = trees.get(RUNS_ROUTE)
    run_details_route = _function(runs_route, "get_run_details")
    runs_imports = _imports(runs_route, "polisyos.core.contracts.runtime")
    run_index_imports = _imports(run_index, "polisyos.core.contracts.runtime")
    route_window_binding = run_details_route is not None and _has_keyword_call(
        run_details_route,
        "RunInventoryWindow",
        "limit",
        "model_input_page_size",
    )
    page_size_flow = (
        page_size_constants == [128]
        and page_validator is not None
        and _has_name(page_validator, MODEL_INPUT_PAGE_SIZE)
        and action_envelope_bound
        and observation_envelope_bound
        and inventory_window_limit is not None
        and _is_name(inventory_window_limit, MODEL_INPUT_PAGE_SIZE)
        and inventory_select is not None
        and _has_name(inventory_select, MODEL_INPUT_PAGE_SIZE)
        and run_index_imports.get(MODEL_INPUT_PAGE_SIZE) == MODEL_INPUT_PAGE_SIZE
        and store_imports.get(MODEL_INPUT_PAGE_SIZE) == MODEL_INPUT_PAGE_SIZE
        and store_page_validator is not None
        and _has_name(store_page_validator, MODEL_INPUT_PAGE_SIZE)
        and _is_legacy_128_page_bound(legacy_store_page)
        and runs_imports.get(MODEL_INPUT_PAGE_SIZE) == MODEL_INPUT_PAGE_SIZE
        and _get_query_page_size_is_bound(run_details_route)
        and route_window_binding
    )
    if not page_size_flow:
        issues.append(
            Issue(
                "model_input_inventory_page_size_flow_drift",
                RUNTIME_CONTRACTS,
                "shared page ceiling must bind both DTO envelopes, database validation, run cursor window, and GET route; the existing store default 128 is retained as a legacy value",
            )
        )

    env_reads = [
        (path, setting)
        for path, tree in trees.items()
        for setting in (
            _environment_settings(tree)
            + _configured_settings(tree)
            + _pdf_setting_declarations(tree)
        )
        if _is_resource_setting(setting)
    ]
    authz = trees.get(AUTHZ)
    authz_class = _class(authz, "AuthzMiddleware")
    authz_init = _class_method(authz, "AuthzMiddleware", "__init__")
    authz_imports = _imports(authz, "polisyos.runtime.http.resource_limits")
    authz_resolver = next(
        (alias for alias, source in authz_imports.items() if source == "authorization_body_limit"),
        None,
    )
    authz_ceiling_flows = authz_class is not None and any(
        isinstance(node, ast.Attribute)
        and node.attr == "_body_ceiling"
        and isinstance(node.ctx, ast.Load)
        for node in ast.walk(authz_class)
    )
    authz_setting_assigned = (
        authz_init is not None
        and authz_resolver is not None
        and any(
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Attribute) and target.attr == "_body_ceiling"
                for target in node.targets
            )
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == authz_resolver
            for node in ast.walk(authz_init)
        )
    )
    if (
        authz_init is None
        or authz_resolver is None
        or not authz_setting_assigned
        or not authz_ceiling_flows
    ):
        issues.append(
            Issue("body_limit_boundary_not_using_owner", AUTHZ, "AuthzMiddleware.__init__")
        )

    binding = trees.get(BINDING)
    bind_resource = _function(binding, "bind_authorization_resource")
    binding_imports = _imports(binding, "polisyos.runtime.http.resource_limits")
    binding_resolver = next(
        (
            alias
            for alias, source in binding_imports.items()
            if source == "authorization_body_limit"
        ),
        None,
    )
    body_size_check = bind_resource is not None and any(
        isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Call)
        and _name(node.left.func).split(".")[-1] == "len"
        and len(node.left.args) == 1
        and isinstance(node.left.args[0], ast.Name)
        and node.left.args[0].id == "body_bytes"
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.Gt)
        and any(isinstance(item, ast.Name) and item.id == "ceiling" for item in node.comparators)
        for node in ast.walk(bind_resource)
    )
    resolver_definition = _function(binding, "_resolve_body_ceiling")
    if (
        bind_resource is None
        or binding_resolver is None
        or resolver_definition is None
        or not any(
            isinstance(call.func, ast.Name) and call.func.id == "_resolve_body_ceiling"
            for call in _calls(bind_resource, "_resolve_body_ceiling")
        )
        or not any(
            isinstance(call.func, ast.Name) and call.func.id == binding_resolver
            for call in _calls(resolver_definition, binding_resolver)
        )
        or not body_size_check
    ):
        issues.append(
            Issue("body_limit_boundary_not_using_owner", BINDING, "bind_authorization_resource")
        )
    foreign_env = sorted(
        {
            (path, setting)
            for path, setting in env_reads
            if path != LIMITS
            and not (path == PDF and setting in {PDF_PAGE_SETTING, PDF_CHARACTER_SETTING})
            and not (path == KREF and setting in {KREF_MEMORY_SETTING, KREF_PAGE_READ_SETTING})
        }
    )
    if foreign_env:
        issues.append(Issue("resource_setting_bypasses_owner", LIMITS, repr(foreign_env[:12])))
    policy = trees.get(POLICY)
    limits = trees.get(LIMITS)
    if policy is None or limits is None:
        issues.append(Issue("resource_profile_source_missing", POLICY, "source unavailable"))
    else:
        assigned = _assignments(policy)
        imports = _resource_policy_imports(limits)
        for constant in CONSTANTS:
            if sum(name == constant and type(value) is int for name, value in assigned) != 1:
                issues.append(Issue("profile_constant_missing_or_duplicated", POLICY, constant))
            if constant not in imports:
                issues.append(Issue("runtime_profile_not_imported", LIMITS, constant))
        safe_integer_values = [value for name, value in assigned if name == "JSON_SAFE_INTEGER_MAX"]
        if safe_integer_values != [9_007_199_254_740_991] or "JSON_SAFE_INTEGER_MAX" not in imports:
            issues.append(
                Issue(
                    "request_wire_integer_bound_drift",
                    POLICY,
                    "JavaScript exact integer representation bound",
                )
            )
        runtime = _function(limits, "runtime_constraints")
        runtime_advertises_edition = runtime is not None and any(
            isinstance(node, ast.Dict)
            and any(
                isinstance(key, ast.Constant) and key.value == "nl_resource_edition"
                for key in node.keys
            )
            for node in ast.walk(runtime)
        )
        if (
            runtime is None
            or not all(
                _has_name(runtime, name)
                for name in ("preview_limit", "nl_resource_edition", "nl_execution_profile")
            )
            or not runtime_advertises_edition
        ):
            issues.append(Issue("runtime_profile_not_resolved", LIMITS, "runtime_constraints"))
        nl_profile = _function(limits, "nl_execution_profile")
        nl_compatibility = _function(limits, "nl_execution_limits")
        edition = _function(limits, "nl_resource_edition")
        request_edition = _function(limits, "require_nl_request_within_edition")
        profile_calls = _calls(nl_compatibility, "nl_execution_profile") if nl_compatibility else []
        effective_projection_count = (
            sum(
                isinstance(node, ast.Attribute) and node.attr == "effective"
                for node in ast.walk(nl_compatibility)
            )
            if nl_compatibility
            else 0
        )
        if nl_profile is None or not profile_calls or effective_projection_count < 2:
            issues.append(Issue("nl_limit_profile_wrapper_drift", LIMITS, "nl_execution_limits"))
        approval_inputs = {
            value
            for name, value in _assignments(limits)
            if name in {"_NL_APPROVED_ITERATIONS_SETTING", "_NL_APPROVED_PARALLEL_SETTING"}
            and isinstance(value, str)
        }
        profile_resolution_calls = _calls(nl_profile, "resolve_limit") if nl_profile else []
        selected_edition_calls = [
            call
            for call in profile_resolution_calls
            if any(
                keyword.arg == "profile_version"
                and isinstance(keyword.value, ast.Attribute)
                and keyword.value.attr == "profile_version"
                and isinstance(keyword.value.value, ast.Name)
                and keyword.value.value.id == "edition"
                for keyword in call.keywords
            )
        ]
        legacy_edition_calls = [
            call
            for call in profile_resolution_calls
            if any(
                keyword.arg == "profile_version"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value == "v1"
                for keyword in call.keywords
            )
        ]

        def has_constraint_keys(call: ast.Call, expected_keys: set[str]) -> bool:
            return any(
                keyword.arg == "constraints"
                and isinstance(keyword.value, ast.Dict)
                and expected_keys
                <= {key.value for key in keyword.value.keys if isinstance(key, ast.Constant)}
                for keyword in call.keywords
            )

        selected_edition_constraints = len(selected_edition_calls) >= 2 and all(
            has_constraint_keys(call, {"edition", "deployment"})
            and {"iteration_deployment", "parallel_deployment"}
            & {node.id for node in ast.walk(call) if isinstance(node, ast.Name)}
            for call in selected_edition_calls
        )
        legacy_protocol_constraints = len(legacy_edition_calls) >= 2 and all(
            has_constraint_keys(call, {"protocol", "deployment"})
            and any(
                isinstance(node, ast.Name)
                and node.id in {"iteration_deployment", "parallel_deployment"}
                for node in ast.walk(call)
            )
            for call in legacy_edition_calls
        )
        edition_profile_bound = (
            selected_edition_constraints
            and legacy_protocol_constraints
            and _has_name(nl_profile, "NL_RESOURCE_EDITION_V1")
        )
        approved_edition_is_explicit = (
            edition is not None
            and _has_name(edition, "_required_nl_approval")
            and _has_name(edition, "NL_RESOURCE_EDITION_APPROVED_V2")
            and len(approval_inputs) == 2
            and len(_calls(edition, "_required_nl_approval")) >= 2
        )
        request_bound_is_live = (
            request_edition is not None
            and _has_name(request_edition, "JSON_SAFE_INTEGER_MAX")
            and _has_name(request_edition, "nl_resource_edition")
            and any(
                isinstance(node, ast.Compare)
                and isinstance(node.left, ast.Name)
                and node.left.id == request_name
                and any(isinstance(op, ast.Gt) for op in node.ops)
                and any(
                    isinstance(comparator, ast.Attribute)
                    and comparator.attr == request_name
                    and isinstance(comparator.value, ast.Name)
                    and comparator.value.id == "edition"
                    for comparator in node.comparators
                )
                for request_name in ("max_iterations", "max_parallel_models")
                for node in ast.walk(request_edition)
            )
        )
        if not edition_profile_bound or not approved_edition_is_explicit:
            issues.append(
                Issue(
                    "nl_edition_approval_or_replay_drift",
                    LIMITS,
                    "explicit finite approval and persisted selected edition",
                )
            )
        if not request_bound_is_live:
            issues.append(
                Issue("nl_request_edition_gate_drift", LIMITS, "request values before work")
            )

    contract_package = trees.get(CONTRACT_PACKAGE)
    contract_package_getattr = _function(contract_package, "__getattr__")
    facade_symbols = _lazy_module_symbols(contract_package, ".resource_policy")
    if (
        contract_package_getattr is None
        or not _calls(contract_package_getattr, "import_module")
        or not (
            set(CONSTANTS)
            | {
                "JSON_SAFE_INTEGER_MAX",
                "NL_RESOURCE_EDITION_V1",
                "NL_RESOURCE_EDITION_APPROVED_V2",
                "CONSTRAINT_STORE_CAPACITY_OPERATION",
                "CONSTRAINT_STORE_CAPACITY_UNIT",
                "CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION",
                "CONSTRAINT_STORE_CAPACITY_DEFAULT_OWNER",
                "CONSTRAINT_STORE_CAPACITY_DEFAULT",
                "resolve_constraint_store_capacity",
                "verify_constraint_store_capacity",
            }
        )
        <= facade_symbols
    ):
        issues.append(
            Issue(
                "resource_policy_facade_owner_drift",
                CONTRACT_PACKAGE,
                "canonical lazy exports must resolve to .resource_policy",
            )
        )

    capability = trees.get(CAPABILITIES)
    capability_fn = _function(capability, "get_capabilities")
    cap_imports = _imports(capability, "polisyos.runtime.http.resource_limits")
    if (
        capability_fn is None
        or "runtime_constraints" not in cap_imports
        or not any(
            isinstance(call.func, ast.Name) and call.func.id == "runtime_constraints"
            for call in _calls(capability_fn, "runtime_constraints")
        )
    ):
        issues.append(
            Issue(
                "capability_projection_not_resolved", CAPABILITIES, "get_capabilities.constraints"
            )
        )

    openapi = trees.get(OPENAPI)
    openapi_imports = _resource_policy_imports(openapi)
    if openapi is None:
        issues.append(Issue("openapi_surface_missing", OPENAPI, "source unavailable"))
    else:
        for constant, field in {
            **CONSTANTS,
            "NL_RESOURCE_EDITION_V1": "nl_resource_edition",
        }.items():
            if constant not in openapi_imports or not any(
                any(isinstance(node, ast.Name) and node.id == constant for node in ast.walk(value))
                for value in _dict_values(openapi, field)
            ):
                issues.append(Issue("openapi_surface_drift", OPENAPI, field))

    request_contract = trees.get(REQUESTS)
    request_imports = _resource_policy_imports(request_contract)
    # Sibling DTOs inside the canonical contract package may import their owner directly.
    request_imports.update(_imports(request_contract, "resource_policy", level=1))
    for field_name in ("max_iterations", "max_parallel_models"):
        request_field = (
            next(
                (
                    node
                    for node in ast.walk(request_contract)
                    if isinstance(node, ast.AnnAssign)
                    and isinstance(node.target, ast.Name)
                    and node.target.id == field_name
                ),
                None,
            )
            if request_contract
            else None
        )
        field_call = (
            next((node for node in ast.walk(request_field) if isinstance(node, ast.Call)), None)
            if request_field
            else None
        )
        if (
            "JSON_SAFE_INTEGER_MAX" not in request_imports
            or field_call is None
            or not any(
                kw.arg == "le"
                and any(
                    isinstance(node, ast.Name) and node.id == "JSON_SAFE_INTEGER_MAX"
                    for node in ast.walk(kw.value)
                )
                for kw in field_call.keywords
            )
            or not any(
                kw.arg == "ge" and isinstance(kw.value, ast.Constant) and kw.value.value == 1
                for kw in field_call.keywords
            )
            or not any(
                kw.arg == "strict" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                for kw in field_call.keywords
            )
        ):
            issues.append(Issue("request_contract_limit_drift", REQUESTS, field_name))

    nl = trees.get(NL)
    nl_pipeline = _function(nl, "_execute_nl_pipeline_impl")
    nl_imports = _imports(nl, "polisyos.runtime.http.resource_limits")
    nl_resolver = next(
        (alias for alias, source in nl_imports.items() if source == "nl_execution_profile"), None
    )
    nl_admission = next(
        (
            alias
            for alias, source in nl_imports.items()
            if source == "require_nl_request_within_edition"
        ),
        None,
    )
    if (
        nl_pipeline is None
        or nl_resolver is None
        or nl_admission is None
        or not any(
            isinstance(call.func, ast.Name) and call.func.id == nl_admission
            for call in _calls(nl_pipeline, nl_admission)
        )
        or not any(
            isinstance(call.func, ast.Name) and call.func.id == nl_resolver
            for call in _calls(nl_pipeline, nl_resolver)
        )
        or not any(
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == target_name for target in node.targets
            )
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "effective"
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == profile_name
            for node in ast.walk(nl_pipeline)
            for target_name, profile_name in (
                ("max_iterations", "iteration_limit_profile"),
                ("max_parallel_models", "parallel_models_limit_profile"),
            )
        )
    ):
        issues.append(
            Issue("nl_execution_profile_not_consumed", NL, "effective limits and saved profiles")
        )
    lifecycle = trees.get(RUN_LIFECYCLE)
    launch_nl = _function(lifecycle, "launch_nl_run")
    lifecycle_imports = _imports(lifecycle, "polisyos.runtime.http.resource_limits")
    lifecycle_admission = next(
        (
            alias
            for alias, source in lifecycle_imports.items()
            if source == "require_nl_request_within_edition"
        ),
        None,
    )
    if (
        launch_nl is None
        or lifecycle_admission is None
        or not any(
            isinstance(call.func, ast.Name) and call.func.id == lifecycle_admission
            for call in _calls(launch_nl, lifecycle_admission)
        )
    ):
        issues.append(
            Issue("nl_launch_admission_gate_missing", RUN_LIFECYCLE, "before run dispatch")
        )
    nl_timeout = _function(nl, "_nl_pipeline_timeout_seconds")
    timeout_setting_literals = (
        {
            node.value
            for node in ast.walk(nl_timeout)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        if nl_timeout
        else set()
    )
    job_nl = trees.get(JOB_NL_EXECUTION)
    compile_nl_job = _function(job_nl, "_compile_control_nl_job")
    job_imports = _imports(job_nl, "polisyos.runtime.http.services.control.nl_pipeline")
    job_timeout_resolver = next(
        (
            alias
            for alias, source in job_imports.items()
            if source == "_nl_pipeline_timeout_seconds"
        ),
        None,
    )
    timeout_assignment = (
        compile_nl_job is not None
        and job_timeout_resolver is not None
        and any(
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "pipeline_timeout"
                for target in node.targets
            )
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == job_timeout_resolver
            for node in ast.walk(compile_nl_job)
        )
    )
    timeout_consumer = (
        compile_nl_job is not None
        and timeout_assignment
        and _has_keyword_call(
            compile_nl_job, "run_coro_sync", "timeout_seconds", "pipeline_timeout"
        )
        and bool(_calls(compile_nl_job, "run_coro_sync"))
        and min(call.lineno for call in _calls(compile_nl_job, job_timeout_resolver))
        < min(call.lineno for call in _calls(compile_nl_job, "run_coro_sync"))
    )
    if (
        not timeout_consumer
        or not {
            "POLISYOS_NL_PIPELINE_TIMEOUT_SECONDS",
            "POLISYOS_RUN_CORO_SYNC_TIMEOUT_SECONDS",
        }
        <= timeout_setting_literals
    ):
        issues.append(
            Issue(
                "nl_pipeline_timeout_not_consumed",
                JOB_NL_EXECUTION,
                "selected finite timeout reaches the NL run's blocking coroutine",
            )
        )
    iteration_state = _class(trees.get(EXECUTION_PLAN), "IterationState")
    required_profile_fields = {"iteration_limit_profile", "parallel_models_limit_profile"}
    state_fields_present = iteration_state is not None and required_profile_fields <= {
        node.target.id
        for node in iteration_state.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    }
    state_snapshot_written = nl_pipeline is not None and any(
        isinstance(node, ast.Call)
        and _name(node.func).split(".")[-1] == "IterationState"
        and all(
            any(
                keyword.arg == field and _profile_value_is_bound(keyword.value, profile_name)
                for keyword in node.keywords
            )
            for field, profile_name in (
                ("iteration_limit_profile", "iteration_limit_profile"),
                ("parallel_models_limit_profile", "parallel_models_limit_profile"),
            )
        )
        for node in ast.walk(nl_pipeline)
    )
    variant_snapshots_written = nl_pipeline is not None and all(
        any(_model_dumped_from(value, profile_name) for value in _dict_values(nl_pipeline, field))
        for field, profile_name in (
            ("iteration_limit_profile", "iteration_limit_profile"),
            ("parallel_models_limit_profile", "parallel_models_limit_profile"),
        )
    )
    if not state_fields_present or not state_snapshot_written or not variant_snapshots_written:
        issues.append(
            Issue(
                "nl_profile_persistence_missing",
                EXECUTION_PLAN,
                "IterationState fields and serialized variant snapshots",
            )
        )

    mutation = trees.get(MUTATION_POLICY)
    dispatch = _function(mutation, "dispatch")
    mutation_imports = _imports(mutation, "polisyos.runtime.http.resource_limits")
    missing_mutation_calls = []
    for name in MUTATION_LIMITS:
        local = next((alias for alias, source in mutation_imports.items() if source == name), None)
        consumer = _function(mutation, MUTATION_LIMIT_CONSUMERS[name])
        if (
            local is None
            or consumer is None
            or not any(
                isinstance(call.func, ast.Name) and call.func.id == local
                for call in _calls(consumer, local)
            )
        ):
            missing_mutation_calls.append(name)
    if missing_mutation_calls:
        issues.append(
            Issue("mutation_limits_not_consumed", MUTATION_POLICY, repr(missing_mutation_calls))
        )
    mutation_flow_missing = []
    if dispatch is not None:
        if not _unpacks_call(dispatch, "mutation_response_limits", {"wire_limit", "decoded_limit"}):
            mutation_flow_missing.append("wire/decoded pair")
        if not _unpacks_call(dispatch, "mutation_json_limits", {"max_depth", "max_elements"}):
            mutation_flow_missing.append("JSON structure pair")
        if not _has_keyword_call(dispatch, "CoreJsonReadLimits", "max_bytes", "decoded_limit"):
            mutation_flow_missing.append("decoded bytes -> core limits")
        if not _has_keyword_call(dispatch, "_capture_response_body", "ceiling", "wire_limit"):
            mutation_flow_missing.append("wire bytes -> response capture")
        if not _has_keyword_call(dispatch, "_decode_response_body", "ceiling", "decoded_limit"):
            mutation_flow_missing.append("decoded bytes -> response decode")
        if not _has_keyword_call(
            dispatch, "CoreJsonReadLimits", "max_depth", "max_depth"
        ) or not _has_keyword_call(dispatch, "CoreJsonReadLimits", "max_elements", "max_elements"):
            mutation_flow_missing.append("JSON structure -> core limits")
        if not _has_keyword_call(
            dispatch, "enforce_core_json_structure_bounds", "limits", "json_limits"
        ):
            mutation_flow_missing.append("core limits -> response validation")
        record_limit_is_bound = any(
            keyword.arg == "max_bytes"
            and isinstance(keyword.value, ast.Call)
            and _name(keyword.value.func).split(".")[-1] == "mutation_record_limit"
            for call in _calls(dispatch, "CoreJsonReadLimits")
            for keyword in call.keywords
        )
        if not record_limit_is_bound or not _has_keyword_call(
            dispatch, "begin", "record_limits", "record_limits"
        ):
            mutation_flow_missing.append("record bytes -> replay store")
        reservation_helper = _function(mutation, "_requested_record_reservation")
        reservation_header_bound = (
            reservation_helper is not None
            and any(
                isinstance(node, ast.Constant)
                and node.value == "X-PolicyOS-Record-Reservation-Bytes"
                for node in ast.walk(reservation_helper)
            )
            and any(
                isinstance(node, ast.Compare)
                and any(
                    isinstance(comparator, ast.Name) and comparator.id == "ceiling"
                    for comparator in node.comparators
                )
                for node in ast.walk(reservation_helper)
            )
            and any(
                keyword.arg == "ceiling"
                and any(
                    isinstance(node, ast.Attribute) and node.attr == "max_bytes"
                    for node in ast.walk(keyword.value)
                )
                for call in _calls(dispatch, "_requested_record_reservation")
                for keyword in call.keywords
            )
        )
        reservation_calls = _calls(dispatch, "_reserve_mutation_record")
        physical_reservation_is_bound = (
            any(
                keyword.arg == "size"
                and isinstance(keyword.value, ast.Name)
                and keyword.value.id == "capacity"
                for call in reservation_calls
                for keyword in call.keywords
            )
            and any(
                keyword.arg == "minimum_free"
                and isinstance(keyword.value, ast.Name)
                and keyword.value.id == "minimum_free"
                for call in reservation_calls
                for keyword in call.keywords
            )
            and any(
                isinstance(node, ast.Assign)
                and any(
                    isinstance(target, ast.Name) and target.id == "minimum_free"
                    for target in node.targets
                )
                and isinstance(node.value, ast.Call)
                and _name(node.value.func).split(".")[-1] == "mutation_minimum_free_bytes"
                for node in ast.walk(dispatch)
            )
        )
        reservation_lines = [
            call.lineno
            for call in (
                _calls(dispatch, "_requested_record_reservation")
                + reservation_calls
                + _calls(dispatch, "mutation_minimum_free_bytes")
            )
        ]
        call_next_lines = [call.lineno for call in _calls(dispatch, "call_next")]
        managed_handler_line = max(call_next_lines) if call_next_lines else None
        reservation_precedes_handler = (
            bool(reservation_lines)
            and managed_handler_line is not None
            and max(reservation_lines) < managed_handler_line
        )
        refusal_before_handler = (
            any(
                managed_handler_line is not None
                and call.lineno < managed_handler_line
                and any(
                    keyword.arg == "status_code"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value == 503
                    for keyword in call.keywords
                )
                for call in _calls(dispatch, "problem_response")
            )
            if managed_handler_line is not None
            else False
        )
        if not reservation_header_bound:
            mutation_flow_missing.append("requested reservation -> receipt ceiling")
        if not physical_reservation_is_bound:
            mutation_flow_missing.append("capacity and free-space profile -> physical reservation")
        if not reservation_precedes_handler or not refusal_before_handler:
            mutation_flow_missing.append("reservation failure -> fail-closed pre-dispatch response")
    if mutation_flow_missing:
        issues.append(
            Issue("mutation_limit_flow_drift", MUTATION_POLICY, repr(mutation_flow_missing))
        )

    inspector = trees.get(INSPECTOR)
    method = _function(inspector, "get_content_preview")
    preview_normalizer = _function(inspector, "_normalize_preview_limit")
    preview_imports = _imports(inspector, "polisyos.runtime.http.resource_limits")
    resolver = next(
        (alias for alias, source in preview_imports.items() if source == "preview_limit"), None
    )
    has_byte_comparison = method is not None and any(
        isinstance(node, ast.Compare)
        and _name(node.left) == "byte_size"
        and any(_name(item) == "preview_limit" for item in node.comparators)
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.Gt)
        for node in ast.walk(method)
    )
    has_truncation_write = method is not None and any(
        kw.arg == "truncated" and isinstance(kw.value, ast.Name) and kw.value.id == "truncated"
        for node in ast.walk(method)
        if isinstance(node, ast.Call)
        for kw in node.keywords
    )
    has_preview_slice = method is not None and any(
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id == "data"
        and isinstance(node.slice, ast.Slice)
        and node.slice.lower is None
        and isinstance(node.slice.upper, ast.Name)
        and node.slice.upper.id == "preview_limit"
        for node in ast.walk(method)
    )
    normalizer_uses_owner = (
        preview_normalizer is not None
        and resolver is not None
        and any(
            isinstance(call.func, ast.Name) and call.func.id == resolver
            for call in _calls(preview_normalizer, resolver)
        )
    )
    if (
        method is None
        or not any(
            _name(call.func).split(".")[-1] == "_normalize_preview_limit"
            for call in _calls(method, "_normalize_preview_limit")
        )
        or not normalizer_uses_owner
        or not has_byte_comparison
        or not has_preview_slice
        or not has_truncation_write
        or not _has_keyword_call(
            method, "_read_inspector_semantic_json", "max_payload_bytes", "preview_limit"
        )
    ):
        issues.append(Issue("preview_truncation_not_propagated", INSPECTOR, "get_content_preview"))

    non_json_preview = _function(inspector, "_read_inspector_non_json_preview")
    non_json_imports = _imports(inspector, "polisyos.runtime.http.resource_limits")
    raw_admission_resolver = next(
        (alias for alias, source in non_json_imports.items() if source == "raw_semantic_limit"),
        None,
    )
    bounded_open_alias = None
    if non_json_preview is not None:
        bounded_open_alias = next(
            (
                target.id
                for node in ast.walk(non_json_preview)
                if isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and _name(node.value.func).split(".")[-1] == "getattr"
                and len(node.value.args) > 1
                and isinstance(node.value.args[1], ast.Constant)
                and node.value.args[1].value == "open_member_bounded"
                for target in node.targets
                if isinstance(target, ast.Name)
            ),
            None,
        )
    non_json_admission_bound = non_json_preview is not None and any(
        isinstance(node, ast.Compare)
        and _name(node.left) in {"manifest.byte_size", "expected_size"}
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.Gt)
        and any(
            isinstance(item, ast.Name) and item.id == "admission_limit" for item in node.comparators
        )
        for node in ast.walk(non_json_preview)
    )
    non_json_streams = (
        non_json_preview is not None
        and raw_admission_resolver is not None
        and bounded_open_alias is not None
        and any(
            isinstance(call.func, ast.Name) and call.func.id == raw_admission_resolver
            for call in _calls(non_json_preview, raw_admission_resolver)
        )
        and non_json_admission_bound
        and any(
            isinstance(call.func, ast.Name)
            and call.func.id == bounded_open_alias
            and any(
                keyword.arg == "max_member_bytes"
                and isinstance(keyword.value, ast.Name)
                and keyword.value.id == "admission_limit"
                for keyword in call.keywords
            )
            for call in _calls(non_json_preview, bounded_open_alias)
        )
        and bool(_calls(non_json_preview, "read"))
        and bool(_calls(non_json_preview, "extend"))
        and any(
            isinstance(node, ast.Attribute) and node.attr == "payload_integrity_verified"
            for node in ast.walk(non_json_preview)
        )
        and any(
            isinstance(node, ast.Return)
            and isinstance(node.value, ast.Tuple)
            and len(node.value.elts) == 2
            and isinstance(node.value.elts[0], ast.Call)
            and isinstance(node.value.elts[0].func, ast.Name)
            and node.value.elts[0].func.id == "bytes"
            and len(node.value.elts[0].args) == 1
            and isinstance(node.value.elts[0].args[0], ast.Name)
            and node.value.elts[0].args[0].id == "admitted"
            and (
                (
                    isinstance(node.value.elts[1], ast.Name)
                    and node.value.elts[1].id == "expected_size"
                )
                or _name(node.value.elts[1]) == "manifest.byte_size"
            )
            for node in ast.walk(non_json_preview)
        )
    )
    bounded_preview_consumed = (
        method is not None
        and any(
            _name(call.func).split(".")[-1] == "_read_inspector_non_json_preview"
            for call in _calls(method, "_read_inspector_non_json_preview")
        )
        and any(
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "admission_payload"
                for target in node.targets
            )
            and isinstance(node.value, ast.Name)
            and node.value.id == "data"
            for node in ast.walk(method)
        )
    )
    inspector_tests = trees.get(INSPECTOR_TEST)
    bounded_preview_test = _function(
        inspector_tests, "test_non_json_preview_uses_bounded_full_read_and_preserves_gate_payload"
    )
    corrupt_tail_test = _function(
        inspector_tests, "test_non_json_preview_refuses_corrupt_final_chunk_without_get_bytes"
    )
    bounded_test_attributes = (
        {node.attr for node in ast.walk(bounded_preview_test) if isinstance(node, ast.Attribute)}
        if bounded_preview_test
        else set()
    )
    corrupt_test_attributes = (
        {node.attr for node in ast.walk(corrupt_tail_test) if isinstance(node, ast.Attribute)}
        if corrupt_tail_test
        else set()
    )
    admission_test = _function(
        inspector_tests, "test_non_json_preview_refuses_over_admission_limit_before_payload_open"
    )
    admission_test_attributes = (
        {node.attr for node in ast.walk(admission_test) if isinstance(node, ast.Attribute)}
        if admission_test
        else set()
    )
    if (
        not non_json_streams
        or not bounded_preview_consumed
        or not {"truncated", "size_bytes", "payload_integrity_verified", "get_bytes_calls"}
        <= bounded_test_attributes
        or not any(
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Name)
            and node.left.id == "admitted_payloads"
            and any(
                isinstance(comparator, ast.List)
                and len(comparator.elts) == 1
                and isinstance(comparator.elts[0], ast.Name)
                and comparator.elts[0].id == "payload"
                for comparator in node.comparators
            )
            for node in ast.walk(bounded_preview_test)
        )
        or not {"payload_integrity_verified", "get_bytes_calls"} <= corrupt_test_attributes
        or not any(
            any(
                isinstance(arg, ast.Name) and arg.id == "ArtifactIntegrityError"
                for arg in call.args
            )
            for call in _calls(corrupt_tail_test, "raises")
        )
        or not {"bounded_opens", "get_bytes_calls"} <= admission_test_attributes
        or not any(
            any(
                isinstance(arg, ast.Name) and arg.id == "CanonicalProfileRefusalError"
                for arg in call.args
            )
            for call in _calls(admission_test, "raises")
        )
    ):
        issues.append(
            Issue(
                "preview_stream_integrity_or_test_missing",
                INSPECTOR_TEST,
                "bounded prefix, full readback, and corrupt-tail refusal",
            )
        )

    preview_contract = trees.get(RUNTIME_CONTRACTS)
    class_nodes = (
        [
            node
            for node in ast.walk(preview_contract)
            if isinstance(node, ast.ClassDef) and node.name == "ArtifactContentPreview"
        ]
        if preview_contract
        else []
    )
    if len(class_nodes) != 1 or not any(
        isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "truncated"
        for node in class_nodes[0].body
    ):
        issues.append(
            Issue(
                "preview_truncation_contract_missing",
                RUNTIME_CONTRACTS,
                "ArtifactContentPreview.truncated",
            )
        )

    route = trees.get(ROUTE)
    route_fn = _function(route, "get_artifact_content")
    route_imports = _resource_policy_imports(route)
    if (
        route_fn is None
        or "ARTIFACT_PREVIEW_MAX_BYTES" not in route_imports
        or not any(
            kw.arg == "le"
            and any(
                isinstance(node, ast.Name) and node.id == "ARTIFACT_PREVIEW_MAX_BYTES"
                for node in ast.walk(kw.value)
            )
            for call in ast.walk(route_fn)
            if isinstance(call, ast.Call)
            for kw in call.keywords
        )
    ):
        issues.append(Issue("preview_route_limit_drift", ROUTE, "get_artifact_content.max_bytes"))

    raw_limit_imports = _imports(route, "polisyos.runtime.http.resource_limits")
    raw_limit = next(
        (alias for alias, source in raw_limit_imports.items() if source == "raw_semantic_limit"),
        None,
    )
    bounded_raw = _function(route, "_bounded_raw_payload")
    raw_helper_capacity_bound = bounded_raw is not None and any(
        isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Attribute)
        and node.left.attr == "byte_size"
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.Gt)
        and any(isinstance(item, ast.Name) and item.id == "limit" for item in node.comparators)
        for node in ast.walk(bounded_raw)
    )
    raw_helper_open_member = bounded_raw is not None and any(
        len(call.args) > 1
        and isinstance(call.args[1], ast.Constant)
        and call.args[1].value == "open_member_bounded"
        for call in _calls(bounded_raw, "getattr")
    )
    raw_helper_stream_bound = (
        bounded_raw is not None
        and raw_helper_open_member
        and any(
            keyword.arg == "max_member_bytes"
            and isinstance(keyword.value, ast.Name)
            and keyword.value.id == "limit"
            for call in _calls(bounded_raw, "open_member")
            for keyword in call.keywords
        )
        and any(
            isinstance(node, ast.Attribute) and node.attr == "payload_integrity_verified"
            for node in ast.walk(bounded_raw)
        )
    )
    if not raw_helper_capacity_bound or not raw_helper_stream_bound:
        issues.append(
            Issue("raw_semantic_admission_flow_drift", ROUTE, "bounded raw member reader")
        )
    raw_json_check = _function(route, "_check_raw_json_structure")
    raw_json_limits_import = next(
        (
            alias
            for alias, source in raw_limit_imports.items()
            if source == "raw_json_structure_limits"
        ),
        None,
    )
    raw_json_profile_consumed = (
        raw_json_check is not None
        and raw_json_limits_import is not None
        and any(
            isinstance(call.func, ast.Name) and call.func.id == raw_json_limits_import
            for call in _calls(raw_json_check, raw_json_limits_import)
        )
        and _unpacks_call(raw_json_check, raw_json_limits_import, {"depth", "elements"})
        and _has_keyword_call(raw_json_check, "CoreJsonReadLimits", "max_depth", "depth")
        and _has_keyword_call(raw_json_check, "CoreJsonReadLimits", "max_elements", "elements")
        and bool(_calls(raw_json_check, "enforce_core_json_structure_bounds"))
        and bool(_calls(bounded_raw, "_check_raw_json_structure"))
    )
    if not raw_json_profile_consumed:
        issues.append(
            Issue(
                "raw_json_structure_profile_not_consumed",
                ROUTE,
                "bounded raw payload before semantic JSON parsing",
            )
        )
    for function_name in ("get_artifact_content", "download_artifact_content"):
        raw_function = _function(route, function_name)
        raw_reads = _calls(raw_function, "_bounded_raw_payload") if raw_function else []
        raw_limit_calls = _calls(raw_function, raw_limit) if raw_function and raw_limit else []
        if (
            raw_limit is None
            or not raw_limit_calls
            or not raw_reads
            or not any(
                keyword.arg == "limit"
                and isinstance(keyword.value, ast.Name)
                and keyword.value.id == "raw_limit"
                for call in raw_reads
                for keyword in call.keywords
            )
            or min(call.lineno for call in raw_limit_calls)
            >= min(call.lineno for call in raw_reads)
        ):
            issues.append(
                Issue(
                    "raw_semantic_limit_not_consumed",
                    ROUTE,
                    f"{function_name}: configured limit before bounded raw read",
                )
            )

    artifact_limit_imports = _imports(route, "polisyos.runtime.http.resource_limits")
    artifact_census_resolver = next(
        (
            alias
            for alias, source in artifact_limit_imports.items()
            if source == "artifact_profile_census_limits"
        ),
        None,
    )
    census_write = _function(route, "_run_with_artifact_profile_census")
    census_write_consumed = (
        census_write is not None
        and artifact_census_resolver is not None
        and bool(_calls(census_write, artifact_census_resolver))
        and _unpacks_call(
            census_write,
            artifact_census_resolver,
            {"max_manifest_bytes", "max_total_manifest_bytes", "max_scanned_entries"},
        )
        and all(
            _has_keyword_call(census_write, "_apply_guarded_artifact_profile_census", keyword, name)
            for keyword, name in (
                ("max_manifest_bytes", "max_manifest_bytes"),
                ("max_total_manifest_bytes", "max_total_manifest_bytes"),
                ("max_scanned_entries", "max_scanned_entries"),
            )
        )
    )
    decision_limit_resolver = next(
        (
            alias
            for alias, source in artifact_limit_imports.items()
            if source == "decision_grade_read_limits"
        ),
        None,
    )
    decision_read = _function(route, "_selected_segment_export")
    decision_limits_consumed = (
        decision_read is not None
        and decision_limit_resolver is not None
        and bool(_calls(decision_read, decision_limit_resolver))
        and _has_keyword_call(
            decision_read, "apply_current_decision_grade_export", "read_limits", "effective"
        )
        and bool(_calls(decision_read, "min"))
    )
    if not census_write_consumed or not decision_limits_consumed:
        issues.append(
            Issue(
                "artifact_profile_limits_not_consumed",
                ROUTE,
                "protected-profile census and decision-grade export read limits",
            )
        )

    temporary_egress = trees.get(TEMPORARY_EGRESS)
    staging_class = _class(temporary_egress, "TemporaryArtifactEgressMiddleware")
    staging_init = _class_method(temporary_egress, "TemporaryArtifactEgressMiddleware", "__init__")
    staging_call = _class_method(temporary_egress, "TemporaryArtifactEgressMiddleware", "__call__")
    staging_imports = _imports(temporary_egress, "polisyos.runtime.http.resource_limits")
    staging_limit = next(
        (alias for alias, source in staging_imports.items() if source == "protected_staging_limit"),
        None,
    )
    staging_default_resolved = (
        staging_init is not None
        and staging_limit is not None
        and any(
            isinstance(call.func, ast.Name) and call.func.id == staging_limit
            for call in _calls(staging_init, staging_limit)
        )
    )
    staging_state_bound = staging_class is not None and any(
        isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Attribute) and target.attr == "_staging_bytes"
            for target in node.targets
        )
        and isinstance(node.value, ast.Name)
        and node.value.id == "staging_bytes"
        for node in ast.walk(staging_class)
    )
    staging_state_consumed = staging_call is not None and any(
        isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Call)
        and _name(node.left.func).split(".")[-1] == "len"
        and any(
            isinstance(candidate, ast.Attribute)
            and candidate.attr == "_staging_bytes"
            and isinstance(candidate.ctx, ast.Load)
            for comparator in node.comparators
            for candidate in ast.walk(comparator)
        )
        for node in ast.walk(staging_call)
    )
    if not staging_default_resolved or not staging_state_bound or not staging_state_consumed:
        issues.append(
            Issue(
                "protected_staging_limit_not_consumed",
                TEMPORARY_EGRESS,
                "middleware profile to staged response",
            )
        )
    census_limit = next(
        (
            alias
            for alias, source in staging_imports.items()
            if source == "artifact_profile_census_limits"
        ),
        None,
    )
    handoff_timeout = next(
        (
            alias
            for alias, source in staging_imports.items()
            if source == "artifact_handoff_timeout_seconds"
        ),
        None,
    )
    census_handoff_consumed = (
        staging_call is not None
        and census_limit is not None
        and handoff_timeout is not None
        and bool(_calls(staging_call, census_limit))
        and bool(_calls(staging_call, handoff_timeout))
        and _has_keyword_call(staging_call, "ArtifactHandoff", "timeout_seconds", "timeout")
        and all(
            _has_keyword_call(staging_call, "_apply_guarded_artifact_profile_census", keyword, name)
            for keyword, name in (
                ("max_manifest_bytes", "max_manifest"),
                ("max_total_manifest_bytes", "max_total"),
                ("max_scanned_entries", "max_entries"),
            )
        )
    )
    if not census_handoff_consumed:
        issues.append(
            Issue(
                "artifact_handoff_profile_not_consumed",
                TEMPORARY_EGRESS,
                "census bounds and timeout reach the guarded ASGI handoff",
            )
        )

    dashboard = sources.get(DASHBOARD, "")
    dashboard_test = sources.get(DASHBOARD_TEST, "")
    if "content.truncated" not in dashboard:
        issues.append(Issue("preview_dashboard_hides_truncation", DASHBOARD, "content.truncated"))
    if "truncated" not in dashboard_test or "renders content previews" not in dashboard_test:
        issues.append(
            Issue("preview_dashboard_control_missing", DASHBOARD_TEST, "truncation behavior test")
        )

    return {
        "status": "pass" if not issues else "fail",
        "issues": [issue.__dict__ for issue in issues],
        "selected_file_count": len(sources),
        "unresolved_by_construction": [
            "Dynamic environment-name construction and runtime monkeypatches are not resolved by this AST pass.",
            "Python scope is all tracked src/polisyos/**/*.py plus the exact named owner/consumer/test paths selected below.",
            "Only two named dashboard files are selected; other app, provider, deployment, and native inputs are outside scope.",
            "Git enumeration and imports are outside the explicit read receipt.",
        ],
    }


def audit_repository(root: Path = ROOT) -> dict[str, Any]:
    """Recompute ownership from tracked product sources and exact consumer paths."""
    root = root.resolve()
    product = root / SOURCE_ROOT
    repository_paths = set(iter_repository_files(root))
    tracked_paths = {
        path for path in repository_paths if path.is_relative_to(product) and path.suffix == ".py"
    }
    explicit_paths = {root / relative for relative in REQUIRED_PYTHON_PATHS}
    paths = sorted(tracked_paths | explicit_paths, key=lambda path: path.as_posix())
    explicit_relative = {path.relative_to(root).as_posix() for path in explicit_paths}
    sources: dict[str, str] = {}
    unreadable: list[dict[str, str]] = []
    syntax_errors: list[dict[str, str]] = []
    body_declaration_paths: set[str] = set()
    whole_tree_resource_reads: set[tuple[str, str]] = set()
    readable_paths: set[str] = set()
    with measure_file_reads(root) as reads:
        for path in paths:
            relative = path.relative_to(root).as_posix()
            try:
                source = measured_read_text(path)
            except (OSError, UnicodeError) as exc:
                unreadable.append({"path": relative, "error": type(exc).__name__})
                continue
            readable_paths.add(relative)
            if relative in explicit_relative:
                sources[relative] = source
            if (
                "POLISYOS_RUNTIME_" not in source
                and "POLISYOS_FABRIC_" not in source
                and "_BODY_SETTING" not in source
            ):
                continue
            try:
                tree = ast.parse(source, filename=relative)
            except SyntaxError as exc:
                syntax_errors.append({"path": relative, "line": str(exc.lineno or 0)})
                continue
            if any(
                name == "_BODY_SETTING" and value == BODY_SETTING
                for name, value in _assignments(tree)
            ):
                body_declaration_paths.add(relative)
            whole_tree_resource_reads.update(
                (relative, setting)
                for setting in _environment_settings(tree) + _configured_settings(tree)
                if _is_resource_setting(setting)
            )
            whole_tree_resource_reads.update(
                (relative, setting)
                for setting in _pdf_setting_declarations(tree)
                if _is_resource_setting(setting)
            )
        for relative in (DASHBOARD, DASHBOARD_TEST):
            try:
                sources[relative] = measured_read_text(root / relative)
            except (OSError, UnicodeError) as exc:
                unreadable.append({"path": relative, "error": type(exc).__name__})
        report = analyse_sources(sources)
        report["selector"] = (
            f"tracked src/polisyos/**/*.py plus {len(REQUIRED_PYTHON_PATHS)} exact owner/consumer/test paths; static runtime settings are AST-scanned"
        )
        untracked_named_paths = sorted(
            path.relative_to(root).as_posix() for path in explicit_paths - repository_paths
        )
        whole_tree_foreign = sorted(
            (path, setting)
            for path, setting in whole_tree_resource_reads
            if path != LIMITS
            and not (path == PDF and setting in {PDF_PAGE_SETTING, PDF_CHARACTER_SETTING})
            and not (path == KREF and setting in {KREF_MEMORY_SETTING, KREF_PAGE_READ_SETTING})
        )
        if whole_tree_foreign and not any(
            issue["code"] == "resource_setting_bypasses_owner" for issue in report["issues"]
        ):
            report["issues"].append(
                Issue(
                    "resource_setting_bypasses_owner",
                    LIMITS,
                    repr(whole_tree_foreign[:20]),
                ).__dict__
            )
        if body_declaration_paths != {LIMITS} and not any(
            issue["code"] == "body_limit_owner_missing_or_duplicated" for issue in report["issues"]
        ):
            report["issues"].append(
                Issue(
                    "body_limit_owner_missing_or_duplicated",
                    LIMITS,
                    repr(sorted(body_declaration_paths)),
                ).__dict__
            )
        report["issues"].extend(
            {"code": "source_syntax_unsupported", **item} for item in syntax_errors
        )
        report["selected_file_count"] = len(paths) + 2
        report["denominator"] = {
            "tracked_product_python_files": len(tracked_paths),
            "named_owner_consumer_paths": len(explicit_paths),
            "named_paths_not_tracked": len(untracked_named_paths),
            "untracked_named_paths": untracked_named_paths,
            "selected_product_python_files": len(paths),
            "readable_product_python_files": len(readable_paths),
            "resource_setting_occurrences_found": len(whole_tree_resource_reads),
            "dashboard_files": 2,
        }
        report["unreadable"] = unreadable
        report["complete_verdict"] = not unreadable and report["denominator"][
            "readable_product_python_files"
        ] == len(paths)
        report["file_read_receipt"] = reads.snapshot(complete_verdict=report["complete_verdict"])
        if unreadable:
            report["issues"].extend({"code": "source_unreadable", **item} for item in unreadable)
        if report["issues"]:
            report["status"] = "fail"
    return report


def _fixture() -> dict[str, str]:
    return {
        POLICY: "MAX_PARALLEL_MODELS=16\nMAX_NL_ITERATIONS=10\nARTIFACT_PREVIEW_MAX_BYTES=2000000\nJSON_SAFE_INTEGER_MAX=9007199254740991\nNL_RESOURCE_EDITION_V1='policyos.nl.resource.v1'\nNL_RESOURCE_EDITION_APPROVED_V2='policyos.nl.resource.approved.v2'\nCONSTRAINT_STORE_CAPACITY_OPERATION='constraint_store_snapshot'\nCONSTRAINT_STORE_CAPACITY_UNIT='constraint_records'\nCONSTRAINT_STORE_CAPACITY_PROFILE_VERSION='policyos.gy.constraint_store_capacity.v1'\nCONSTRAINT_STORE_CAPACITY_DEFAULT_OWNER='constraint_store_owner'\nCONSTRAINT_STORE_CAPACITY_DEFAULT=40\ndef resolve_constraint_store_capacity(*, constraints=None, requested=None, profile_version=CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION): return resolve_limit(operation=CONSTRAINT_STORE_CAPACITY_OPERATION, unit=CONSTRAINT_STORE_CAPACITY_UNIT, constraints=constraints, requested=requested, profile_version=profile_version)\ndef verify_constraint_store_capacity(record, *, constraints, requested, profile_version=CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION): return verify_limit(record, operation=CONSTRAINT_STORE_CAPACITY_OPERATION, unit=CONSTRAINT_STORE_CAPACITY_UNIT, constraints=constraints, requested=requested, profile_version=profile_version)\n",
        CONTRACT_PACKAGE: "import importlib\n_MODULE_SYMBOLS = {'.resource_policy': ('ARTIFACT_PREVIEW_MAX_BYTES', 'MAX_NL_ITERATIONS', 'MAX_PARALLEL_MODELS', 'JSON_SAFE_INTEGER_MAX', 'NL_RESOURCE_EDITION_V1', 'NL_RESOURCE_EDITION_APPROVED_V2', 'CONSTRAINT_STORE_CAPACITY_OPERATION', 'CONSTRAINT_STORE_CAPACITY_UNIT', 'CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION', 'CONSTRAINT_STORE_CAPACITY_DEFAULT_OWNER', 'CONSTRAINT_STORE_CAPACITY_DEFAULT', 'resolve_constraint_store_capacity', 'verify_constraint_store_capacity')}\ndef __getattr__(name): return getattr(importlib.import_module('.resource_policy', __name__), name)\n",
        LIMITS: """
from polisyos.core.contracts import ARTIFACT_PREVIEW_MAX_BYTES, MAX_NL_ITERATIONS, MAX_PARALLEL_MODELS, JSON_SAFE_INTEGER_MAX, NL_RESOURCE_EDITION_V1, NL_RESOURCE_EDITION_APPROVED_V2, CONSTRAINT_STORE_CAPACITY_DEFAULT, CONSTRAINT_STORE_CAPACITY_DEFAULT_OWNER, CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION, resolve_constraint_store_capacity
_BODY_SETTING = "POLISYOS_RUNTIME_AUTHZ_MAX_BODY_BYTES"
_NL_EDITION_SETTING = "POLISYOS_RUNTIME_NL_LIMIT_EDITION"
_NL_APPROVED_ITERATIONS_SETTING = "POLISYOS_RUNTIME_NL_APPROVED_MAX_ITERATIONS"
_NL_APPROVED_PARALLEL_SETTING = "POLISYOS_RUNTIME_NL_APPROVED_MAX_PARALLEL_MODELS"
_NL_RESUME_HISTORY_WINDOW_SETTING = "POLISYOS_RUNTIME_NL_RESUME_HISTORY_WINDOW"
_NL_RESUME_PAGE_SIZE_SETTING = "POLISYOS_RUNTIME_NL_RESUME_PAGE_SIZE"
_CONSTRAINT_STORE_CAPACITY_SETTING = "POLISYOS_RUNTIME_CONSTRAINT_STORE_MAX_RECORDS"
def _required_nl_approval(setting): return int(os.environ[setting])
def nl_resource_edition():
    edition = os.environ.get(_NL_EDITION_SETTING, NL_RESOURCE_EDITION_V1)
    if edition == NL_RESOURCE_EDITION_V1: return NLResourceEdition(profile_version=edition, max_iterations=MAX_NL_ITERATIONS, max_parallel_models=MAX_PARALLEL_MODELS)
    if edition != NL_RESOURCE_EDITION_APPROVED_V2: raise ValueError()
    return NLResourceEdition(profile_version=edition, max_iterations=_required_nl_approval(_NL_APPROVED_ITERATIONS_SETTING), max_parallel_models=_required_nl_approval(_NL_APPROVED_PARALLEL_SETTING))
def require_nl_request_within_edition(max_iterations, max_parallel_models):
    if type(max_iterations) is not int or not 1 <= max_iterations <= JSON_SAFE_INTEGER_MAX: raise ValueError()
    if type(max_parallel_models) is not int or not 1 <= max_parallel_models <= JSON_SAFE_INTEGER_MAX: raise ValueError()
    edition = nl_resource_edition()
    if max_iterations > edition.max_iterations or max_parallel_models > edition.max_parallel_models: raise ValueError()
    return edition
def _configured(setting, default): return os.environ.get(setting, default)
def _bound(operation, unit, maximum, setting, requested=None): return resolve_limit(operation=operation, unit=unit, constraints={"protocol": maximum, "deployment": _configured(setting, maximum)}, requested=requested)
def authorization_body_limit(configured=None): return _configured(_BODY_SETTING, 1048576)
def constraint_store_capacity_profile():
    maximum = _configured(_CONSTRAINT_STORE_CAPACITY_SETTING, CONSTRAINT_STORE_CAPACITY_DEFAULT)
    if maximum > JSON_SAFE_INTEGER_MAX: raise ValueError()
    return resolve_constraint_store_capacity(constraints={CONSTRAINT_STORE_CAPACITY_DEFAULT_OWNER: maximum}, profile_version=CONSTRAINT_STORE_CAPACITY_PROFILE_VERSION)
def verify_runtime_constraint_store_capacity_profile(profile):
    if profile.effective is None or profile.effective < 1: raise ValueError("runtime_constraint_store_capacity_not_established")
    expected = constraint_store_capacity_profile()
    return verify_constraint_store_capacity(profile, constraints=dict(expected.constraints), requested=expected.requested, profile_version=expected.profile_version)
def mutation_response_limits(): return (_configured("POLISYOS_RUNTIME_MUTATION_WIRE_BYTES", 8388608), _configured("POLISYOS_RUNTIME_MUTATION_DECODED_BYTES", 33554432))
def preview_limit(requested=None): return _bound("artifact.preview", "bytes", ARTIFACT_PREVIEW_MAX_BYTES, "POLISYOS_RUNTIME_PREVIEW_MAX_BYTES", requested).effective
def nl_execution_profile(iterations, parallel):
    edition = nl_resource_edition()
    iteration_deployment = _configured("POLISYOS_RUNTIME_NL_MAX_ITERATIONS", edition.max_iterations)
    parallel_deployment = _configured("POLISYOS_RUNTIME_NL_MAX_PARALLEL_MODELS", edition.max_parallel_models)
    if edition.profile_version == NL_RESOURCE_EDITION_V1:
        return (resolve_limit(operation="nl.iterations", unit="iterations", constraints={"protocol": MAX_NL_ITERATIONS, "deployment": iteration_deployment}, requested=iterations, profile_version="v1"), resolve_limit(operation="nl.parallel", unit="models", constraints={"protocol": MAX_PARALLEL_MODELS, "deployment": parallel_deployment}, requested=parallel, profile_version="v1"))
    return (resolve_limit(operation="nl.iterations", unit="iterations", constraints={"edition": edition.max_iterations, "deployment": iteration_deployment}, requested=iterations, profile_version=edition.profile_version), resolve_limit(operation="nl.parallel", unit="models", constraints={"edition": edition.max_parallel_models, "deployment": parallel_deployment}, requested=parallel, profile_version=edition.profile_version))
def nl_execution_limits(iterations, parallel):
    iteration_profile, parallel_profile = nl_execution_profile(iterations, parallel)
    return iteration_profile.effective, parallel_profile.effective
def nl_resume_audit_read_profile():
    history_window_size = _configured(_NL_RESUME_HISTORY_WINDOW_SETTING, 2)
    page_size = _configured(_NL_RESUME_PAGE_SIZE_SETTING, 16)
    return history_window_size, page_size
def mutation_json_limits(): return (_configured("POLISYOS_RUNTIME_MUTATION_JSON_MAX_DEPTH", 128), _configured("POLISYOS_RUNTIME_MUTATION_JSON_MAX_ELEMENTS", 1000000))
def mutation_record_limit(): return _configured("POLISYOS_RUNTIME_MUTATION_RECORD_BYTES", 67108864)
def mutation_record_reservation(): return _configured("POLISYOS_RUNTIME_MUTATION_RESERVATION_BYTES", 1048576)
def mutation_minimum_free_bytes(): return _configured("POLISYOS_RUNTIME_MUTATION_MIN_FREE_BYTES", 0)
def raw_semantic_limit(): return _configured("POLISYOS_RUNTIME_RAW_ADMISSION_BYTES", 16777216)
def protected_staging_limit(): return _configured("POLISYOS_RUNTIME_PROTECTED_STAGING_BYTES", 16777216)
def raw_json_structure_limits(): return (_configured("POLISYOS_RUNTIME_RAW_JSON_MAX_DEPTH", 128), _configured("POLISYOS_RUNTIME_RAW_JSON_MAX_ELEMENTS", 100000))
def artifact_profile_census_limits(): return (_configured("POLISYOS_RUNTIME_ARTIFACT_CENSUS_MANIFEST_BYTES", 1048576), _configured("POLISYOS_RUNTIME_ARTIFACT_CENSUS_TOTAL_BYTES", 16777216), _configured("POLISYOS_RUNTIME_ARTIFACT_CENSUS_MAX_ENTRIES", 100000))
def artifact_handoff_timeout_seconds(): return float(_configured("POLISYOS_RUNTIME_ARTIFACT_HANDOFF_TIMEOUT_SECONDS", 15))
def decision_grade_read_limits():
    depth, elements = raw_json_structure_limits()
    manifest, _total, _entries = artifact_profile_census_limits()
    return CoreJsonReadLimits(max_bytes=raw_semantic_limit(), max_manifest_bytes=manifest, max_depth=depth, max_elements=elements)
def runtime_constraints():
    edition = nl_resource_edition()
    i, p = nl_execution_profile(edition.max_iterations, edition.max_parallel_models)
    return {"nl_resource_edition": edition.profile_version, "max_parallel_models": p.effective, "max_nl_iterations": i.effective, "artifact_preview_max_bytes": preview_limit()}
""",
        AUTHZ: "from polisyos.runtime.http.resource_limits import authorization_body_limit\nclass AuthzMiddleware:\n    def __init__(self): self._body_ceiling = authorization_body_limit()\n    def read(self): return _capture(ceiling=self._body_ceiling)\n",
        BINDING: "from polisyos.runtime.http.resource_limits import authorization_body_limit\ndef _resolve_body_ceiling(configured): return authorization_body_limit(configured)\ndef bind_authorization_resource(body_bytes, max_body_bytes=None):\n    ceiling = _resolve_body_ceiling(max_body_bytes)\n    if len(body_bytes) > ceiling: raise ValueError()\n",
        CAPABILITIES: 'from polisyos.runtime.http.resource_limits import runtime_constraints\ndef get_capabilities(): return {"constraints": {**runtime_constraints()}}\n',
        OPENAPI: """
from polisyos.core.contracts import MAX_PARALLEL_MODELS, MAX_NL_ITERATIONS, NL_RESOURCE_EDITION_V1, ARTIFACT_PREVIEW_MAX_BYTES
EXAMPLE={"nl_resource_edition":NL_RESOURCE_EDITION_V1,"max_parallel_models":MAX_PARALLEL_MODELS,"max_nl_iterations":MAX_NL_ITERATIONS,"artifact_preview_max_bytes":ARTIFACT_PREVIEW_MAX_BYTES}
""",
        REQUESTS: "from polisyos.core.contracts import JSON_SAFE_INTEGER_MAX\nclass Request:\n    max_iterations: int = Field(default=3, ge=1, le=JSON_SAFE_INTEGER_MAX, strict=True)\n    max_parallel_models: int = Field(default=1, ge=1, le=JSON_SAFE_INTEGER_MAX, strict=True)\n",
        NL: 'def _execute_nl_pipeline_impl(max_nl_iterations,max_parallel_models):\n    from polisyos.runtime.http.resource_limits import nl_execution_profile, require_nl_request_within_edition\n    require_nl_request_within_edition(max_nl_iterations,max_parallel_models)\n    iteration_limit_profile, parallel_models_limit_profile = nl_execution_profile(max_nl_iterations,max_parallel_models)\n    max_nl_iterations = iteration_limit_profile.effective\n    max_parallel_models = parallel_models_limit_profile.effective\n    state = IterationState(iteration_limit_profile=iteration_limit_profile, parallel_models_limit_profile=parallel_models_limit_profile)\n    return {"iteration_limit_profile": iteration_limit_profile.model_dump(mode="json"), "parallel_models_limit_profile": parallel_models_limit_profile.model_dump(mode="json")}\ndef _nl_pipeline_timeout_seconds():\n    raw = os.getenv("POLISYOS_NL_PIPELINE_TIMEOUT_SECONDS")\n    if raw is None: raw = os.getenv("POLISYOS_RUN_CORO_SYNC_TIMEOUT_SECONDS")\n    return float(raw or 1800)\n',
        JOB_NL_EXECUTION: "def _compile_control_nl_job(self):\n    from polisyos.runtime.http.services.control.nl_pipeline import _nl_pipeline_timeout_seconds\n    pipeline_timeout = _nl_pipeline_timeout_seconds()\n    async_tools.run_coro_sync(self.compile(), timeout_seconds=pipeline_timeout)\n",
        EXECUTION_PLAN: "class IterationState:\n    iteration_limit_profile: dict\n    parallel_models_limit_profile: dict\n",
        MUTATION_POLICY: """from polisyos.runtime.http.resource_limits import mutation_response_limits, mutation_json_limits, mutation_record_limit, mutation_record_reservation, mutation_minimum_free_bytes
def _requested_record_reservation(request, *, ceiling):
    raw = request.headers.get("X-PolicyOS-Record-Reservation-Bytes")
    if raw is None: return min(mutation_record_reservation(), ceiling)
    requested = int(raw)
    if requested < 1 or requested > ceiling: raise ValueError()
    return requested
async def dispatch(request):
    wire_limit, decoded_limit = mutation_response_limits()
    max_depth, max_elements = mutation_json_limits()
    json_limits = CoreJsonReadLimits(max_bytes=decoded_limit, max_depth=max_depth, max_elements=max_elements)
    record_limits = CoreJsonReadLimits(max_bytes=mutation_record_limit(), max_depth=max_depth + 1, max_elements=max_elements + 64)
    capacity = _requested_record_reservation(request, ceiling=record_limits.max_bytes)
    operation_record_limits = CoreJsonReadLimits(max_bytes=capacity, max_depth=max_depth + 1, max_elements=max_elements + 64)
    minimum_free = mutation_minimum_free_bytes()
    reservation = _reserve_mutation_record(size=capacity, minimum_free=minimum_free)
    if reservation is None: return problem_response(status_code=503)
    body_bytes = _capture_response_body(ceiling=wire_limit)
    payload = _decode_response_body(body_bytes, ceiling=decoded_limit)
    enforce_core_json_structure_bounds(payload, limits=json_limits)
    store.begin(record_limits=record_limits)
    response = await call_next(request)
""",
        INSPECTOR: """
from polisyos.runtime.http.resource_limits import preview_limit as resolve_preview_limit, raw_semantic_limit
def _normalize_preview_limit(requested, default_value): return resolve_preview_limit(requested)
def _read_inspector_non_json_preview(store, selected_ref, manifest):
    admission_limit = raw_semantic_limit()
    if manifest.byte_size > admission_limit: raise ValueError()
    bounded_open = getattr(store, "open_member_bounded", None)
    if not callable(bounded_open): raise ValueError()
    attempt = bounded_open(selected_ref, max_member_bytes=admission_limit)
    admitted = bytearray()
    with attempt as source:
        while chunk := source.read(65536):
            if len(chunk) > admission_limit - len(admitted): raise ValueError()
            admitted.extend(chunk)
    if not attempt.usage.payload_integrity_verified: raise ValueError()
    return bytes(admitted), manifest.byte_size
class Inspector:
    def get_content_preview(self):
        preview_limit=_normalize_preview_limit(requested, None)
        data, byte_size=_read_inspector_non_json_preview(store, selected_ref, manifest)
        admission_payload=data
        truncated=byte_size > preview_limit
        preview_bytes=data[:preview_limit]
        _read_inspector_semantic_json(max_payload_bytes=preview_limit)
        _assert_surface_admission_allowed(admission_payload)
        return ArtifactContentPreview(max_bytes=preview_limit, truncated=truncated)
""",
        ROUTE: """
from polisyos.core.contracts import ARTIFACT_PREVIEW_MAX_BYTES
from polisyos.runtime.http.resource_limits import raw_semantic_limit, raw_json_structure_limits, artifact_profile_census_limits, decision_grade_read_limits
def _check_raw_json_structure(payload):
    depth, elements = raw_json_structure_limits()
    enforce_core_json_structure_bounds(payload, limits=CoreJsonReadLimits(max_bytes=len(payload), max_depth=depth, max_elements=elements))
def _bounded_raw_payload(store, header, *, limit):
    if header.manifest.byte_size > limit: raise ValueError()
    open_member = getattr(store, "open_member_bounded", None)
    if not callable(open_member): raise ValueError()
    result = open_member(header, max_member_bytes=limit)
    if not result.payload_integrity_verified: raise ValueError()
    _check_raw_json_structure(result)
    return result, len(result)
def get_artifact_content(max_bytes=Query(le=ARTIFACT_PREVIEW_MAX_BYTES)):
    raw_limit = raw_semantic_limit()
    payload, initial_read_bytes = _bounded_raw_payload(store, header, limit=raw_limit)
    return inspector.get_content_preview(max_bytes=max_bytes)
def download_artifact_content():
    raw_limit = raw_semantic_limit()
    payload, initial_read_bytes = _bounded_raw_payload(store, header, limit=raw_limit)
    return Response(content=payload)
def _run_with_artifact_profile_census(store, ref, apply):
    max_manifest_bytes, max_total_manifest_bytes, max_scanned_entries = artifact_profile_census_limits()
    return _apply_guarded_artifact_profile_census(store, ref, max_manifest_bytes=max_manifest_bytes, max_total_manifest_bytes=max_total_manifest_bytes, max_scanned_entries=max_scanned_entries, apply=apply)
def _selected_segment_export(selected):
    limits = decision_grade_read_limits()
    requested = selected.read_limits
    effective = CoreJsonReadLimits(max_bytes=min(limits.max_bytes, requested.max_bytes), max_manifest_bytes=min(limits.max_manifest_bytes, requested.max_manifest_bytes), max_depth=min(limits.max_depth, requested.max_depth), max_elements=min(limits.max_elements, requested.max_elements))
    return apply_current_decision_grade_export(read_limits=effective)
""",
        TEMPORARY_EGRESS: "from polisyos.runtime.http.resource_limits import protected_staging_limit, artifact_profile_census_limits, artifact_handoff_timeout_seconds\nclass TemporaryArtifactEgressMiddleware:\n    def __init__(self, staging_bytes=None):\n        if staging_bytes is None: staging_bytes = protected_staging_limit()\n        self._staging_bytes = staging_bytes\n    async def __call__(self, body):\n        if len(body) > self._staging_bytes: return None\n        max_manifest, max_total, max_entries = artifact_profile_census_limits()\n        timeout = artifact_handoff_timeout_seconds()\n        handoff = ArtifactHandoff(send, timeout_seconds=timeout)\n        _apply_guarded_artifact_profile_census(max_manifest_bytes=max_manifest, max_total_manifest_bytes=max_total, max_scanned_entries=max_entries, apply=lambda: handoff.send(body))\n",
        RUNTIME_CONTRACTS: "class ArtifactContentPreview:\n    truncated: bool\nMODEL_INPUT_INVENTORY_PAGE_SIZE=128\ndef _validate_model_input_window(page):\n    if page.limit > MODEL_INPUT_INVENTORY_PAGE_SIZE: raise ValueError()\nclass RunModelInputUseActionsProjection:\n    actions: tuple = Field(max_length=MODEL_INPUT_INVENTORY_PAGE_SIZE)\nclass RunModelInputInitialObservationsProjection:\n    observations: tuple = Field(max_length=MODEL_INPUT_INVENTORY_PAGE_SIZE)\n",
        INSPECTOR_TEST: "def test_non_json_preview_uses_bounded_full_read_and_preserves_gate_payload():\n    assert preview.truncated is True\n    assert preview.size_bytes == len(payload)\n    assert admitted_payloads == [payload]\n    assert observed_store.get_bytes_calls == 0\n    assert observed_store.attempt.usage.payload_integrity_verified is True\ndef test_non_json_preview_refuses_corrupt_final_chunk_without_get_bytes():\n    with pytest.raises(ArtifactIntegrityError): service.get_content_preview()\n    assert observed_store.get_bytes_calls == 0\n    assert observed_store.attempt.usage.payload_integrity_verified is False\ndef test_non_json_preview_refuses_over_admission_limit_before_payload_open():\n    with pytest.raises(CanonicalProfileRefusalError): service.get_content_preview()\n    assert observed_store.bounded_opens == 0\n    assert observed_store.get_bytes_calls == 0\n",
        DASHBOARD: "const canLoadMore = content ? Boolean(content.truncated && nextPreviewLimit(previewLimit) !== null) : false;",
        DASHBOARD_TEST: 'it("renders content previews, related refs, and escalates preview size with truncated signal");',
        APP: "from polisyos.runtime.http.resource_limits import constraint_store_capacity_profile\ndef create_runtime_api_app():\n    constraint_capacity_profile = constraint_store_capacity_profile()\n    return RuntimeContainerConfig(constraint_store_capacity_profile=constraint_capacity_profile)\n",
        CONTAINER: "class RuntimeContainerConfig:\n    def __post_init__(self): verify_runtime_constraint_store_capacity_profile(self.constraint_store_capacity_profile)\nclass RuntimeServiceContainer:\n    def startup(self): return ControlPlaneService(constraint_store_capacity_profile=self.config.constraint_store_capacity_profile)\n",
        RUN_LIFECYCLE: "def launch_nl_run(request):\n    from polisyos.runtime.http.resource_limits import require_nl_request_within_edition\n    require_nl_request_within_edition(request.max_iterations, request.max_parallel_models)\nclass ControlPlaneService:\n    def __init__(self, constraint_store_capacity_profile=None):\n        selected = verify_runtime_constraint_store_capacity_profile(constraint_store_capacity_profile)\n        self._constraint_store_capacity_profile = selected\n",
        WORKSPACE_TRANSITION: "class ControlPlaneWorkspaceLoopTransitionMixin:\n    def run(self):\n        WorkspaceLoop(constraint_capacity_profile=self._constraint_store_capacity_profile)\n        WorkspaceLoop(constraint_capacity_profile=self._constraint_store_capacity_profile)\n        WorkspaceLoop(constraint_capacity_profile=self._constraint_store_capacity_profile)\n",
        WORKSPACE_LOOP: "class WorkspaceLoop:\n    def __init__(self, constraint_capacity_profile=None):\n        self._constraint_capacity_profile = verify_constraint_store_capacity(constraint_capacity_profile, constraints=dict(constraint_capacity_profile.constraints), requested=constraint_capacity_profile.requested, profile_version=constraint_capacity_profile.profile_version)\n    def run_intent(self): return ConstraintStoreIngestor(capacity_profile=self._constraint_capacity_profile)\n    def execute_registered_s2_design_search_operation(self): return execute_s2_design_search_operation(constraint_capacity_profile=self._constraint_capacity_profile)\n",
        FOUNDRY_CONSUMPTION: "class ConstraintStoreIngestor:\n    def __init__(self, capacity_profile=None): self._capacity_profile = verify_constraint_store_capacity(capacity_profile, constraints=dict(capacity_profile.constraints), requested=capacity_profile.requested, profile_version=capacity_profile.profile_version)\n    def _current_packet(self): return verify_constraint_store_capacity(self._capacity_profile, constraints=self._capacity_constraints, requested=self._requested_capacity, profile_version=self._capacity_profile_version)\n",
        S2_OPERATION: "def execute_s2_design_search_operation(constraint_capacity_profile=None): return run_s2_shadow_design_loop(constraint_capacity_profile=constraint_capacity_profile)\n",
        PDC_DESIGN_SEARCH: """
def run_s2_shadow_design_loop(constraint_capacity_profile=None):
    return _constraint_store(capacity_profile=constraint_capacity_profile)
def _constraint_store(capacity_profile=None, posture=None):
    selected_capacity = verify_constraint_store_capacity(capacity_profile, constraints=dict(capacity_profile.constraints), requested=capacity_profile.requested, profile_version=capacity_profile.profile_version)
    posture_update_count = len(posture.constraint_store_updates) if posture is not None else 0
    if selected_capacity.effective is None: raise ValueError()
    if posture_update_count > selected_capacity.effective: raise ValueError("constraint_store_capacity_profile_exceeded")
    return selected_capacity
""",
        PDF: "PDF_TEXT_PAGE_LIMIT_ENV='POLISYOS_FABRIC_PDF_MAX_PAGES'\nPDF_TEXT_CHARACTER_LIMIT_ENV='POLISYOS_FABRIC_PDF_MAX_TEXT_CHARACTERS'\ndef _read_host_limit(environment_name, default): return os.environ.get(environment_name, default)\ndef resolve_pdf_resource_profile():\n    return _profile_from_host_limits(page_limit=_read_host_limit(PDF_TEXT_PAGE_LIMIT_ENV, 25), character_limit=_read_host_limit(PDF_TEXT_CHARACTER_LIMIT_ENV, 1000000))\ndef verify_pdf_resource_profile(profile):\n    current = resolve_pdf_resource_profile()\n    return verify_limit(profile, operation='fabric_pdf_text_extraction', unit='pages', constraints={'pdf_host_operator': current.pages.effective}, profile_version='fabric.pdf.text_extraction.v2', requested=None)\ndef extract_pdf_pages(raw_bytes, *, profile=None):\n    active = resolve_pdf_resource_profile() if profile is None else verify_pdf_resource_profile(profile)\n    page_limit = active.pages.effective\n    character_limit = active.characters.effective\n    return page_limit, character_limit\nclass PdfExtractionProfile: pass\n",
        PDF_NORMALIZE: "def _normalized_document_payload(raw_bytes, mime, options, *, pdf_profile=None):\n    profile = resolve_pdf_resource_profile() if pdf_profile is None else verify_pdf_resource_profile(pdf_profile)\n    extracted = extract_pdf_pages(raw_bytes, profile=profile)\n    payload = {}\n    payload.update(schema_version='2.0', algorithm='pdf_text_layout_v2', resource_profile=profile.model_dump(mode='json'))\n    return payload\ndef normalize_doc(): return _normalized_document_payload(raw_bytes, mime, options)\ndef _replay_normalized_document_payload(raw_bytes, mime, options, persisted_payload):\n    profile = verify_pdf_resource_profile(persisted_payload)\n    return _normalized_document_payload(raw_bytes, mime, options, pdf_profile=profile)\n",
        PDF_LIBRARY: "def persist_http_document(): return normalize_doc()\ndef _replay_normalized_member(): return _replay_normalized_document_payload(raw, mime, options, persisted)\n",
        SCHOLAR_HTTP_FETCH: "def capture_url_document(): return persist_http_document()\n",
        RUNTIME_LIMIT_TEST: "def test_constraint_store_capacity_is_server_owned_and_versioned(): pass\n",
        WORKSPACE_TRANSITION_TEST: "def test_s2_design_search_real_http_worker_closes_run_bound_case(): pass\n",
        PDF_UNIT_TEST: "def test_default_pdf_profile_preserves_the_historical_v1_payload_hash(): pass\ndef test_pdf_profile_uses_host_limits_and_rejects_a_broader_replay(): pass\n",
        PDF_INTEGRATION_TEST: "def test_host_profile_reads_page_186_and_replays_only_under_current_authorization(): pass\n",
        KREF: "import os\n_CREDAL_REPLAY_PAGE_READ_SETTING='POLISYOS_RUNTIME_KREF_PAGE_READ_BYTES'\n_CREDAL_REFERENCE_INDEX_MEMORY_SETTING='POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES'\n_CREDAL_REFERENCE_INDEX_MEMORY_DEFAULT_BYTES=16777216\n_CREDAL_REFERENCE_INDEX_MEMORY_PROFILE_VERSION='policyos.runtime.credal_reference.index_memory.v1'\ndef resolve_credal_replay_read_limits() -> artifacts.CoreJsonReadLimits | None:\n    raw=os.environ.get(_CREDAL_REPLAY_PAGE_READ_SETTING)\n    requested=int(raw)\n    selected=core_contracts.resolve_limit(operation='credal_reference.replay_page_read', unit='serialized_payload_bytes', constraints={'deployment':requested}, profile_version='policyos.runtime.credal_reference.replay_page_read.v1').effective\n    return artifacts.CoreJsonReadLimits(max_bytes=selected, max_depth=CanonSpec().max_depth, max_elements=selected, max_manifest_bytes=selected)\ndef resolve_credal_reference_index_storage_policy():\n    raw_value=os.environ.get(_CREDAL_REFERENCE_INDEX_MEMORY_SETTING)\n    memory_payload_bytes=int(raw_value or _CREDAL_REFERENCE_INDEX_MEMORY_DEFAULT_BYTES)\n    return CredalReferenceIndexStoragePolicy(memory_payload_bytes=core_contracts.resolve_limit(operation='credal_reference.edge_index', unit='serialized_payload_bytes', constraints={'deployment':memory_payload_bytes}, profile_version=_CREDAL_REFERENCE_INDEX_MEMORY_PROFILE_VERSION))\nclass _CredalReferenceEdgeIndexBuilder:\n    def __init__(self, storage_policy): self._storage_policy=storage_policy\n    def add(self, edge): return self._storage_policy.in_memory_payload_bytes\ndef build_credal_reference(storage_policy=None):\n    resolved_storage_policy=resolve_credal_reference_index_storage_policy() if storage_policy is None else storage_policy\n    return _CredalReferenceEdgeIndexBuilder(resolved_storage_policy)\ndef replace_reference_edge(reference, edge):\n    return _CredalReferenceEdgeIndexBuilder(resolve_credal_reference_index_storage_policy())\n",
        CREDAL_REPLAY: "from polisyos.core import artifacts\nfrom polisyos.core.artifacts import CoreJsonReadLimits\ndef _pages_to_reference(pages, store):\n    from polisyos.runtime.quality.credal_reference import resolve_credal_replay_read_limits\n    read_limits=resolve_credal_replay_read_limits()\n    if read_limits is not None and not isinstance(store, artifacts.CoreJSONArtifactBoundedMemberReader): raise ValueError()\n    for index, ref in enumerate(pages.page_refs):\n        page, raw=_read_page(store, ref, limits=read_limits)\ndef _read_page(store, ref, *, limits: CoreJsonReadLimits | None=None):\n    if limits is None:\n        return store.get_bytes(ref)\n    else:\n        bounded=artifacts.read_core_json_artifact_bounded(store, ref, limits=limits)\n        return bounded\n",
        RUN_INDEX: "from polisyos.core.contracts.runtime import MODEL_INPUT_INVENTORY_PAGE_SIZE\nclass RunInventoryWindow:\n    limit: int = MODEL_INPUT_INVENTORY_PAGE_SIZE\n    def select(self):\n        if self.limit > MODEL_INPUT_INVENTORY_PAGE_SIZE: raise ValueError()\n",
        CONTROL_PLANE_STORE: "from polisyos.core.contracts.runtime import MODEL_INPUT_INVENTORY_PAGE_SIZE\nclass ControlPlaneStore:\n    def _validate_model_input_inventory_page(self, limit):\n        if limit > MODEL_INPUT_INVENTORY_PAGE_SIZE: raise ValueError()\n    def list_generic_model_input_initial_frontiers_by_source(self, *, limit=128):\n        if limit > 128: raise ValueError()\n",
        RUNS_ROUTE: "from polisyos.core.contracts.runtime import MODEL_INPUT_INVENTORY_PAGE_SIZE\ndef get_run_details(model_input_page_size: int = Query(default=MODEL_INPUT_INVENTORY_PAGE_SIZE, ge=1, le=MODEL_INPUT_INVENTORY_PAGE_SIZE)):\n    return RunInventoryWindow(limit=model_input_page_size)\n",
    }


def self_test() -> None:
    """Exercise positive, counterexample, removal and unreadable-owner cases."""
    baseline = _fixture()
    assert analyse_sources(baseline)["status"] == "pass"

    changed = dict(baseline)
    changed[APP] = changed[APP].replace(
        "constraint_store_capacity_profile=constraint_capacity_profile", ""
    )
    codes = {item["code"] for item in analyse_sources(changed)["issues"]}
    assert "constraint_capacity_service_flow_drift" in codes, codes

    changed = dict(baseline)
    changed[PDF_NORMALIZE] = changed[PDF_NORMALIZE].replace(
        "extract_pdf_pages(raw_bytes, profile=profile)", "extract_pdf_pages(raw_bytes)"
    )
    codes = {item["code"] for item in analyse_sources(changed)["issues"]}
    assert "pdf_capacity_owner_or_producer_flow_drift" in codes, codes

    changed = dict(baseline)
    changed[PDF_LIBRARY] = changed[PDF_LIBRARY].replace(
        "_replay_normalized_document_payload(raw, mime, options, persisted)", "persisted"
    )
    codes = {item["code"] for item in analyse_sources(changed)["issues"]}
    assert "pdf_capacity_replay_flow_drift" in codes, codes

    changed = dict(baseline)
    changed[AUTHZ] += (
        '\nimport os\ndef alternate(): return os.environ["POLISYOS_RUNTIME_AUTHZ_BODY_BYTES"]\n'
    )
    codes = {item["code"] for item in analyse_sources(changed)["issues"]}
    assert "resource_setting_bypasses_owner" in codes, codes

    changed = dict(baseline)
    changed[AUTHZ] += (
        '\nimport os\ndef unrelated(): return os.getenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT")\n'
    )
    assert analyse_sources(changed)["status"] == "pass"

    changed = dict(baseline)
    changed[AUTHZ] += (
        '\nimport os\nBODY_LIMIT="POLISYOS_RUNTIME_AUTHZ_MAX_BODY_BYTES"\ndef alternate(): return os.getenv(BODY_LIMIT)\n'
    )
    codes = {item["code"] for item in analyse_sources(changed)["issues"]}
    assert "resource_setting_bypasses_owner" in codes, codes

    changed = dict(baseline)
    changed[INSPECTOR] = changed[INSPECTOR].replace("truncated=truncated", "truncated=False")
    codes = {item["code"] for item in analyse_sources(changed)["issues"]}
    assert "preview_truncation_not_propagated" in codes, codes

    changed = dict(baseline)
    changed[RUNTIME_CONTRACTS] = changed[RUNTIME_CONTRACTS].replace("    truncated: bool\n", "")
    codes = {item["code"] for item in analyse_sources(changed)["issues"]}
    assert "preview_truncation_contract_missing" in codes, codes

    changed = dict(baseline)
    changed[DASHBOARD] = changed[DASHBOARD].replace("content.truncated", "content.size_bytes")
    codes = {item["code"] for item in analyse_sources(changed)["issues"]}
    assert "preview_dashboard_hides_truncation" in codes, codes

    changed = dict(baseline)
    changed[MUTATION_POLICY] = changed[MUTATION_POLICY].replace(
        "max_bytes=mutation_record_limit()", "max_bytes=67108864"
    )
    codes = {item["code"] for item in analyse_sources(changed)["issues"]}
    assert "mutation_limits_not_consumed" in codes or "mutation_limit_flow_drift" in codes, codes

    changed = dict(baseline)
    changed[ROUTE] = changed[ROUTE].replace("le=ARTIFACT_PREVIEW_MAX_BYTES", "le=9000000")
    codes = {item["code"] for item in analyse_sources(changed)["issues"]}
    assert "preview_route_limit_drift" in codes, codes

    changed = dict(baseline)
    del changed[LIMITS]
    codes = {item["code"] for item in analyse_sources(changed)["issues"]}
    assert "body_limit_owner_missing_or_duplicated" in codes, codes

    changed = dict(baseline)
    changed["src/polisyos/scientist/method.py"] = "x = value / 100\nPAGE_SIZE = 200\n"
    assert analyse_sources(changed)["status"] == "pass"

    print(
        "PASS D82 self-test: shared body owner, renamed configuration, duplicate "
        "caller, removed truncation behavior, missing owner, and legal method/page limits."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        self_test()
        return 0
    report = audit_repository()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["status"] == "pass" and report["complete_verdict"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
