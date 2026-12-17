"""Focused architecture report validator owner."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation.architecture_package_contracts import (
        ArchitectureReportServices,
        FindingLike,
    )

import datetime as dt
import fnmatch
import json
from pathlib import Path
from typing import Any

from tools.quality.lint import lint_imports
from tools.quality.validation import (
    architecture_import_boundary_contracts as _architecture_import_boundary_contracts,
)

_IMPORT_INPUTS_BY_REPOSITORY: ContextVar[
    dict[Path, tuple[lint_imports.PolicyConfig, tuple[lint_imports.ImportRef, ...]]] | None
] = ContextVar("architecture_import_inputs_by_repository", default=None)


@contextmanager
def _import_parse_session() -> Iterator[None]:
    """Share one selected-source parse across the import-boundary summaries in a report."""
    token = _IMPORT_INPUTS_BY_REPOSITORY.set({})
    try:
        yield
    finally:
        _IMPORT_INPUTS_BY_REPOSITORY.reset(token)


def _import_scan_inputs(
    repo_root: Path,
) -> tuple[lint_imports.PolicyConfig, tuple[lint_imports.ImportRef, ...]]:
    root = repo_root.resolve()
    cache = _IMPORT_INPUTS_BY_REPOSITORY.get()
    if cache is not None and root in cache:
        return cache[root]

    config = lint_imports.read_policy(root / "architecture" / "imports" / "policy.toml")
    imports, _, _, _, _ = lint_imports.parse_imports(config, cache_root=None)
    result = (config, tuple(imports))
    if cache is not None:
        cache[root] = result
    return result


def _validate_import_reports(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> list[FindingLike]:
    errors = _services.dispatch(
        "_validate_list_contract",
        repo_root,
        relative_path="architecture/imports/reports.toml",
        header="import_reports",
        entries="report",
        required_fields=("id", "owner", "mode", "source_contracts", "output", "command"),
        list_path_fields=("source_contracts",),
    )
    data = _services.read_toml(repo_root / "architecture" / "imports" / "reports.toml")
    for item in data.get("report", []):
        if item.get("mode") != "report_only":
            errors.append(
                _services.finding(
                    "import-reports",
                    "error",
                    str(item.get("id", "unknown")),
                    "import report mode must be report_only",
                    str(item.get("mode")),
                )
            )
    return errors


def _summarize_dynamic_imports(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> list[FindingLike]:
    summary = _services.dispatch("_dynamic_imports_summary", repo_root)
    return [
        _services.finding(
            "dynamic-imports",
            "report_only",
            "architecture/imports/dynamic.toml",
            "dynamic import registry summary",
            (
                f"patterns={summary['pattern_count']} "
                f"missing_target_slots={summary['missing_target_slots']}"
            ),
        )
    ]


def _dynamic_imports_summary(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> dict[str, Any]:
    data = _services.read_toml(repo_root / "architecture" / "imports" / "dynamic.toml")
    patterns = data.get("pattern", [])
    missing_targets = [
        str(item.get("id", "unknown"))
        for item in patterns
        if not item.get("target") and not item.get("allowed_targets")
    ]
    registered_targets = [
        str(target)
        for item in patterns
        for target in (item.get("target"), *item.get("allowed_targets", []))
        if target
    ]
    return {
        "status": str(data.get("dynamic_imports", {}).get("status", "")),
        "pattern_count": len(patterns),
        "missing_target_slots": len(missing_targets),
        "missing_target_ids": missing_targets,
        "registered_target_count": len(set(registered_targets)),
    }


def _validate_dynamic_imports_contract(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> list[FindingLike]:
    relative_path = "architecture/imports/dynamic.toml"
    path = repo_root / relative_path
    if not path.exists():
        return [
            _services.finding("dynamic-imports", "error", relative_path, "contract file is missing")
        ]
    data = _services.read_toml(path)
    errors: list[FindingLike] = []
    header = data.get("dynamic_imports", {})
    for field in ("owner", "extension_points", "new_entry_required_fields"):
        if header.get(field) in (None, "", []):
            errors.append(
                _services.finding("dynamic-imports", "error", relative_path, f"missing `{field}`")
            )
    extension_points = str(header.get("extension_points", ""))
    if extension_points and not _services.path_pattern_exists(repo_root, extension_points):
        errors.append(
            _services.finding(
                "dynamic-imports",
                "error",
                relative_path,
                "extension_points path is missing",
                extension_points,
            )
        )
    for item in data.get("pattern", []):
        subject = str(item.get("id") or item.get("pattern") or "pattern")
        for field in ("id", "pattern", "source_file", "call", "owner", "verifier"):
            if item.get(field) in (None, "", []):
                errors.append(
                    _services.finding(
                        "dynamic-imports", "error", subject, f"missing required field `{field}`"
                    )
                )
        if item.get("target") in (None, "", []) and item.get("allowed_targets") in (None, "", []):
            errors.append(
                _services.finding(
                    "dynamic-imports",
                    "error",
                    subject,
                    "missing target or allowed_targets",
                )
            )
        source_file = str(item.get("source_file", ""))
        if source_file and not _services.path_pattern_exists(repo_root, source_file):
            errors.append(
                _services.finding(
                    "dynamic-imports", "error", subject, "source_file is missing", source_file
                )
            )
    return errors


def _validate_dynamic_imports_gate(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> list[FindingLike]:
    from tools.quality.validation import decomposition_preflight

    return _services.dispatch(
        "_preflight_errors",
        check="dynamic-imports",
        findings=decomposition_preflight.validate_dynamic_imports(repo_root=repo_root),
        repo_root=repo_root,
    )


def _validate_import_cycles_gate(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> list[FindingLike]:
    from tools.quality.validation import decomposition_preflight

    return _services.dispatch(
        "_preflight_errors",
        check="import-cycle",
        findings=decomposition_preflight.validate_import_cycles(repo_root=repo_root),
        repo_root=repo_root,
    )


def _validate_reexport_shim_shape_gate(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> list[FindingLike]:
    from tools.quality.validation import decomposition_preflight

    return _services.dispatch(
        "_preflight_errors",
        check="reexport-shim-shape",
        findings=decomposition_preflight.validate_reexport_shim_shapes(repo_root=repo_root),
        repo_root=repo_root,
    )


def _preflight_errors(
    *,
    check: str,
    findings: list[Any],
    repo_root: Path,
    _services: ArchitectureReportServices,
) -> list[FindingLike]:
    return [
        _services.finding(
            check,
            "error",
            str(getattr(finding, "gate", check)),
            str(getattr(finding, "message", "")),
            str(getattr(finding, "detail", "")),
        )
        for finding in findings
    ]


def _import_cycles_summary(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> dict[str, Any]:
    from tools.quality.validation import decomposition_preflight

    findings = decomposition_preflight.validate_import_cycles(repo_root=repo_root)
    lazy_path = repo_root / "architecture" / "imports" / "lazy.toml"
    allowed_cycle_count = 0
    if lazy_path.exists():
        allowed_cycle_count = len(_services.read_toml(lazy_path).get("allowed_cycle", []))
    unregistered_scc_messages = {
        "new module-eager import cycle",
        "new import cycle without deferred-cycle registration",
    }
    registered_scc_message = "registered deferred-cycle signature contains a module-eager cycle"
    dispatch_message = "module-time source-known dispatch is not established"
    incomplete_source_message = "selected source input is incomplete"
    unregistered_scc_findings = [
        finding
        for finding in findings
        if getattr(finding, "message", "") in unregistered_scc_messages
    ]
    registered_scc_findings = [
        finding for finding in findings if getattr(finding, "message", "") == registered_scc_message
    ]
    dispatch_findings = [
        finding for finding in findings if getattr(finding, "message", "") == dispatch_message
    ]
    incomplete_source_findings = [
        finding
        for finding in findings
        if getattr(finding, "message", "") == incomplete_source_message
    ]
    classified_messages = unregistered_scc_messages | {
        registered_scc_message,
        dispatch_message,
        incomplete_source_message,
    }
    other_findings = [
        finding
        for finding in findings
        if getattr(finding, "message", "") not in classified_messages
    ]
    return {
        "status": "fail_closed",
        "allowed_cycle_count": allowed_cycle_count,
        # Kept as the historic aggregate consumed by existing gates and reports.
        "new_cycle_count": len(findings),
        "new_cycle_examples": [str(getattr(finding, "detail", "")) for finding in findings[:25]],
        "new_cycle_count_semantics": (
            "legacy aggregate of all fail-closed import-cycle findings; includes unresolved "
            "dispatch and incomplete-source findings"
        ),
        "unregistered_scc_count": len(unregistered_scc_findings),
        "unregistered_scc_examples": [
            str(getattr(finding, "detail", "")) for finding in unregistered_scc_findings[:25]
        ],
        "registered_scc_violation_count": len(registered_scc_findings),
        "registered_scc_violation_examples": [
            str(getattr(finding, "detail", "")) for finding in registered_scc_findings[:25]
        ],
        "unresolved_dispatch_count": len(dispatch_findings),
        "unresolved_dispatch_examples": [
            str(getattr(finding, "detail", "")) for finding in dispatch_findings[:25]
        ],
        "incomplete_source_count": len(incomplete_source_findings),
        "incomplete_source_examples": [
            str(getattr(finding, "detail", "")) for finding in incomplete_source_findings[:25]
        ],
        "other_finding_count": len(other_findings),
        "other_finding_examples": [
            str(getattr(finding, "detail", "")) for finding in other_findings[:25]
        ],
    }


def _structure_gate_summary(
    repo_root: Path, *, gate: str, _services: ArchitectureReportServices
) -> dict[str, Any]:
    from tools.quality.validation import repository_structure_phase0

    findings = repository_structure_phase0.collect_gate_findings(repo_root, gate)
    return {
        "mode": "report_only",
        "parallel_safety": (
            "active package move branches can keep layout/name-collision drift visible "
            "without making Phase 6.1 fail-closed"
        ),
        "finding_count": len(findings),
        "findings": findings[:25],
    }


def _structure_gate_findings(
    repo_root: Path, *, gate: str, _services: ArchitectureReportServices
) -> list[FindingLike]:
    summary = _services.dispatch("_structure_gate_summary", repo_root, gate=gate)
    check = "package-layout" if gate == "loose_files" else "name-collision"
    findings: list[FindingLike] = []
    for item in summary["findings"]:
        subject = str(item.get("package") or item.get("name") or gate)
        findings.append(
            _services.finding(
                check,
                "report_only",
                subject,
                str(item.get("message", "")),
                json.dumps(item, sort_keys=True),
            )
        )
    return findings


def _read_shim_disposition(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> tuple[list[FindingLike], set[str]]:
    """Read expiry findings and root exemptions from the same registry rows."""
    relative_path = "architecture/shims.toml"
    path = repo_root / relative_path
    if not path.exists():
        return [
            _services.finding("shim-expiry", "error", relative_path, "shim registry is missing")
        ], set()
    errors: list[FindingLike] = []
    eligible: set[str] = set()
    today = dt.date.today()
    for shim in _services.read_toml(path).get("shim", []):
        prior_errors = len(errors)
        subject = str(shim.get("id", "unknown"))
        for field in ("id", "source_path", "target_path", "type", "owner", "reason", "sunset_date"):
            if shim.get(field) in (None, "", []):
                errors.append(
                    _services.finding("shim-expiry", "error", subject, f"missing `{field}`")
                )
        raw_sunset = str(shim.get("sunset_date", ""))
        try:
            sunset = dt.date.fromisoformat(raw_sunset)
        except ValueError:
            errors.append(
                _services.finding(
                    "shim-expiry", "error", subject, "invalid sunset_date", raw_sunset
                )
            )
            continue
        if sunset < today:
            errors.append(
                _services.finding(
                    "shim-expiry", "error", subject, "shim sunset has expired", raw_sunset
                )
            )
        path_fields = ["target_path"]
        if str(shim.get("type", "")) in {"python_reexport", "wrapper_only"}:
            path_fields.append("source_path")
        for field in path_fields:
            value = str(shim.get(field, ""))
            if value and not _services.path_pattern_exists(repo_root, value):
                errors.append(
                    _services.finding(
                        "shim-expiry", "error", subject, f"{field} path is missing", value
                    )
                )
        # Layout permits a registered Python re-export at the root. Neither
        # its destination nor a bridge in another format inherits that role.
        if len(errors) == prior_errors and shim.get("type") == "python_reexport":
            source = shim.get("source_path")
            if isinstance(source, str) and source.endswith(".py"):
                eligible.add(source)
    return errors, eligible


def _load_public_surface_packages(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> dict[str, set[str]]:
    data = _services.read_toml(repo_root / "architecture" / "public_surface" / "contract.toml")
    packages: dict[str, set[str]] = {}
    for item in data.get("package", []):
        module = str(item.get("module", "")).strip()
        if not module:
            continue
        entrypoints = {module}
        entrypoints.update(str(entry) for entry in item.get("supported_entrypoints", []))
        packages[module] = entrypoints
    return packages


def _package_for_module(
    module: str, package_modules: list[str], *, _services: ArchitectureReportServices
) -> str | None:
    for package_module in package_modules:
        if module == package_module or module.startswith(f"{package_module}."):
            return package_module
    if module.startswith("polisyos."):
        parts = module.split(".")
        if len(parts) >= 2:
            return ".".join(parts[:2])
    return None


def _is_public_target(
    target_module: str,
    target_package: str,
    public_packages: dict[str, set[str]],
    *,
    _services: ArchitectureReportServices,
) -> bool:
    return target_module in public_packages.get(target_package, {target_package})


def _load_deep_import_baseline(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> dict[str, dict[str, str]]:
    path = repo_root / "architecture" / "baselines" / "imports" / "deep_import.json"
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    baseline: dict[str, dict[str, str]] = {}
    for item in payload.get("edges", []):
        source_module = str(item.get("source_module", ""))
        target_module = str(item.get("target_module", ""))
        if not source_module or not target_module:
            continue
        baseline[f"{source_module}->{target_module}"] = {
            "source_module": source_module,
            "source_root": str(item.get("source_root") or _root_for_import_module(source_module)),
            "source_file": str(item.get("source_file", "")),
            "target_module": target_module,
            "target_root": str(item.get("target_root") or _root_for_import_module(target_module)),
        }
    return baseline


def _read_import_exceptions(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> list[lint_imports.ImportException]:
    try:
        return lint_imports.read_exceptions(
            repo_root / "architecture" / "imports" / "exceptions.toml"
        )
    except ValueError:
        return []


def _validate_import_exception_metadata(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> list[FindingLike]:
    errors: list[FindingLike] = []
    relative_path = "architecture/imports/exceptions.toml"
    path = repo_root / relative_path
    if not path.exists():
        return [
            _services.finding(
                "import-exceptions", "error", relative_path, "exception file is missing"
            )
        ]
    try:
        exceptions = lint_imports.read_exceptions(path)
    except ValueError as exc:
        return [
            _services.finding(
                "import-exceptions",
                "error",
                relative_path,
                "invalid import exception metadata",
                str(exc),
            )
        ]

    today = dt.date.today()
    max_expiry = today + dt.timedelta(days=90)
    for exception in exceptions:
        if exception.expires < today:
            errors.append(
                _services.finding(
                    "import-exceptions",
                    "error",
                    exception.exception_id,
                    "import exception is expired",
                    exception.expires.isoformat(),
                )
            )
        if exception.expires > max_expiry:
            errors.append(
                _services.finding(
                    "import-exceptions",
                    "error",
                    exception.exception_id,
                    "import exception exceeds the 90-day expiry window",
                    exception.expires.isoformat(),
                )
            )

    guardrail_path = repo_root / "architecture" / "exceptions" / "guardrails.toml"
    if not guardrail_path.exists():
        return errors
    for exception in _services.read_toml(guardrail_path).get("exception", []):
        if str(exception.get("check", "")) != "deep_import":
            continue
        subject = str(exception.get("id", "deep_import"))
        for field in ("id", "owner", "reason", "expires"):
            if not str(exception.get(field, "")).strip():
                errors.append(
                    _services.finding("import-exceptions", "error", subject, f"missing `{field}`")
                )
        try:
            expires = dt.date.fromisoformat(str(exception.get("expires", "")))
        except ValueError:
            errors.append(
                _services.finding(
                    "import-exceptions",
                    "error",
                    subject,
                    "deep-import exception has invalid expires date",
                    str(exception.get("expires", "")),
                )
            )
            continue
        if expires < today:
            errors.append(
                _services.finding(
                    "import-exceptions",
                    "error",
                    subject,
                    "deep-import exception is expired",
                    expires.isoformat(),
                )
            )
    return errors


def _registered_import_exception_id(
    *,
    repo_root: Path,
    ref: lint_imports.ImportRef,
    exceptions: list[lint_imports.ImportException],
    target_root: str | None,
    _services: ArchitectureReportServices,
) -> str:
    rel_path = lint_imports.format_path(repo_root, ref.source_file)
    today = dt.date.today()
    for exception in exceptions:
        if exception.expires < today:
            continue
        if not lint_imports.exception_matches(
            exception,
            ref,
            rel_path=rel_path,
            target_module=ref.target_module,
            target_root=target_root,
            external_top=None,
        ):
            continue
        if not exception.owner or not exception.reason or not exception.expires:
            continue
        return exception.exception_id

    guardrail_path = repo_root / "architecture" / "exceptions" / "guardrails.toml"
    if not guardrail_path.exists():
        return ""
    data = _services.read_toml(guardrail_path)
    for exception in data.get("exception", []):
        if str(exception.get("check", "")) != "deep_import":
            continue
        try:
            expires = dt.date.fromisoformat(str(exception.get("expires", "")))
        except ValueError:
            continue
        if expires < today:
            continue
        if not all(str(exception.get(field, "")).strip() for field in ("owner", "reason")):
            continue
        source_matches = fnmatch.fnmatch(
            ref.source_module,
            str(exception.get("source_module_glob", "*")),
        )
        target_matches = fnmatch.fnmatch(
            ref.target_module,
            str(exception.get("target_module_glob", "*")),
        )
        if source_matches and target_matches:
            return str(exception.get("id", ""))
    return ""


_import_boundary_rule = _architecture_import_boundary_contracts._import_boundary_rule
_root_for_import_module = _architecture_import_boundary_contracts._root_for_import_module
_import_edge_comparison_scope = (
    _architecture_import_boundary_contracts._import_edge_comparison_scope
)
_fromlist_hidden_targets = _architecture_import_boundary_contracts._fromlist_hidden_targets
_resolve_selected_source_module_file = (
    _architecture_import_boundary_contracts._resolve_selected_source_module_file
)
_module_attribute_binding_state = (
    _architecture_import_boundary_contracts._module_attribute_binding_state
)
_direct_bound_value_is_not_a_module = (
    _architecture_import_boundary_contracts._direct_bound_value_is_not_a_module
)
_boundary_packages = _architecture_import_boundary_contracts._boundary_packages
_matches_dependency = _architecture_import_boundary_contracts._matches_dependency
_package_pair = _architecture_import_boundary_contracts._package_pair
_package_edge_sets = _architecture_import_boundary_contracts._package_edge_sets
_package_boundary_forbidden_summary = (
    _architecture_import_boundary_contracts._package_boundary_forbidden_summary
)
_build_import_boundary_summary = (
    _architecture_import_boundary_contracts._build_import_boundary_summary
)
_import_boundary_findings = _architecture_import_boundary_contracts._import_boundary_findings
_package_boundary_findings = _architecture_import_boundary_contracts._package_boundary_findings
_import_boundary_delta_errors = (
    _architecture_import_boundary_contracts._import_boundary_delta_errors
)
_package_boundary_forbidden_errors = (
    _architecture_import_boundary_contracts._package_boundary_forbidden_errors
)
_public_surface_import_contract_summary = (
    _architecture_import_boundary_contracts._public_surface_import_contract_summary
)


def _collect_hidden_import_edges(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> dict[str, dict[str, Any]]:
    return _architecture_import_boundary_contracts._collect_hidden_import_edges(
        repo_root,
        import_scan_inputs=_import_scan_inputs,
        _services=_services,
    )


def _collect_forbidden_package_edges(
    repo_root: Path, *, _services: ArchitectureReportServices
) -> dict[str, dict[str, Any]]:
    return _architecture_import_boundary_contracts._collect_forbidden_package_edges(
        repo_root,
        import_scan_inputs=_import_scan_inputs,
        _services=_services,
    )
