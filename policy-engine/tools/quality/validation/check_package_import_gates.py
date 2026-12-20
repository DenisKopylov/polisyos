#!/usr/bin/env python3
"""Fail-closed Phase 6.1 package, public-surface, and import gates."""

from __future__ import annotations

import argparse
import ast
import copy
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.lib.fs import atomic_write_text
from tools.lib.imports import repo_root_from
from tools.quality.validation import architecture_report_only_contracts
from tools.quality.validation.package_import_root_gates import (
    IGNORED_TOP_LEVEL_ROOTS,  # noqa: F401
    MEASUREMENT,  # noqa: F401
    SCHEMA_DATA_SUFFIXES,  # noqa: F401
    SCHEMA_PYTHON_CACHE_SUFFIXES,  # noqa: F401
    Finding,  # noqa: F401
    _allowed_root_py_filenames,  # noqa: F401
    _check_importable_root_contracts,  # noqa: F401
    _check_ir_refs_references_collision,  # noqa: F401
    _check_root_file_exceptions,  # noqa: F401
    _check_schema_only_root,  # noqa: F401
    _check_scientist_first_level_roots,  # noqa: F401
    _check_scientist_root_facade_debt_entries,  # noqa: F401
    _check_scientist_root_python_files,  # noqa: F401
    _check_single_file_shell_packages,  # noqa: F401
    _date_is_today_or_future,  # noqa: F401
    _existing_scientist_duplicate_package_file_pairs,  # noqa: F401
    _first_level_scientist_roots,  # noqa: F401
    _has_dated_ir_refs_resolution,  # noqa: F401
    _has_intentional_single_file_shell_readme,  # noqa: F401
    _is_single_file_shell_package,  # noqa: F401
    _is_test_module,  # noqa: F401
    _pytest_nodeid_exists,  # noqa: F401
    _python_product_imports,  # noqa: F401
    _registered_shim_paths,  # noqa: F401
    _relative,  # noqa: F401
    _render_examples,  # noqa: F401
    _resolve,  # noqa: F401
    _root_file_exception_paths,  # noqa: F401
    _scientist_root_facade_debt,  # noqa: F401
    _single_file_shell_local_documentation_policy,  # noqa: F401
    _single_file_shell_package_exceptions,  # noqa: F401
    _single_file_shell_policy_contract,  # noqa: F401
    _smoke_import_test_finding,  # noqa: F401
    _source_package_path_to_module,  # noqa: F401
    _strip_pytest_param,  # noqa: F401
)
from tools.quality.validation.package_import_size_ratchet import (
    as_int as _as_int,
)
from tools.quality.validation.package_import_size_ratchet import (
    check_module_size_ratchet as _run_module_size_ratchet,
)
from tools.quality.validation.package_import_size_ratchet import (
    read_toml as _read_toml,
)

REPO_ROOT = repo_root_from(__file__)
DEFAULT_CONTRACT = REPO_ROOT / "architecture" / "gates" / "package_import.toml"
PHASE = "repository-best-in-class-phase-6.1"
GATE_COMMAND = "uv run polisyos-tools validation check-package-import-gates --fail-closed"
REQUIRED_GATE_IDS = {
    "root-facade-package-layout",
    "package-boundary",
    "public-surface",
    "deep-import",
    "dynamic-import",
    "import-cycle",
    "package-layout",
    "name-collision",
    "shim-expiry",
    "importable-root-contracts",
    "schema-only-root",
    "module-size-ratchet",
    "scientist-first-level-package-count",
    "single-file-shell-package",
    "cross-cutting-concern-home",
}
REQUIRED_SUMMARY_KEYS = {
    "import_boundary",
    "package_boundary",
    "dynamic_imports",
    "import_cycles",
    "package_layout",
    "name_collisions",
    "shim_debt",
    "phase6_1",
    "importable_roots",
    "schema_only",
    "root_file_exceptions",
    "scientist_layout",
    "scientist_root_facade",
    "scientist_root_files",
    "single_file_shell_packages",
    "ir_refs_references_collision",
    "module_size_ratchet",
    "cross_cutting_concerns",
}


@dataclass(frozen=True)
class ConcernHome:
    name: str
    file_name: str
    canonical_home: str


def build_report(
    repo_root: Path = REPO_ROOT,
    *,
    contract_path: Path = DEFAULT_CONTRACT,
) -> dict[str, Any]:
    repo_root = repo_root.resolve()
    contract_path = _resolve(repo_root, contract_path)
    contract = _read_toml(contract_path)
    findings: list[Finding] = []
    root_measurement: dict[str, Any] = {}
    root_findings = _check_importable_root_contracts(repo_root, measurement=root_measurement)

    findings.extend(_check_conversion_contract(repo_root, contract_path, contract))
    legacy_report = architecture_report_only_contracts.build_report(
        repo_root,
        report="phase6-1",
        enforce_import_boundary_deltas=True,
    )
    summary = copy.deepcopy(legacy_report.get("summary", {}))
    _mark_summary_fail_closed(summary)
    findings.extend(_legacy_contract_findings(legacy_report))
    scientist_layout_findings = _check_scientist_first_level_roots(repo_root)
    scientist_root_file_findings = _check_scientist_root_python_files(repo_root)
    extension_checks = {
        "importable_roots": root_findings,
        "schema_only": _check_schema_only_root(repo_root),
        "root_file_exceptions": _check_root_file_exceptions(repo_root),
        "scientist_layout": scientist_layout_findings,
        "scientist_root_files": scientist_root_file_findings,
        "single_file_shell_packages": _check_single_file_shell_packages(repo_root),
        "ir_refs_references_collision": _check_ir_refs_references_collision(repo_root),
        "module_size_ratchet": _check_module_size_ratchet(repo_root),
        "cross_cutting_concerns": _check_cross_cutting_concern_homes(repo_root),
    }
    for key, check_findings in extension_checks.items():
        summary[key] = _finding_summary(check_findings)
        findings.extend(check_findings)
    summary["scientist_root_facade"] = _scientist_root_facade_summary(
        repo_root,
        layout_findings=scientist_layout_findings,
        root_file_findings=scientist_root_file_findings,
    )
    findings.extend(_check_summary_blockers(summary))

    return {
        "phase": PHASE,
        "mode": "fail_closed",
        "status": "failed" if findings else "passed",
        "complete_verdict": True,
        "finding_coverage": "declared scope only",
        "measurement": {**MEASUREMENT, "importable_roots": root_measurement},
        "contract": _relative(contract_path, repo_root),
        "finding_count": len(findings),
        "findings": [finding.as_dict() for finding in findings],
        "summary": summary,
    }


def dump_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--contract", type=Path, default=DEFAULT_CONTRACT)
    parser.add_argument("--json-output", type=Path)
    parser.add_argument("--fail-closed", action="store_true")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    contract_path = _resolve(repo_root, args.contract)
    try:
        payload = build_report(repo_root, contract_path=contract_path)
    except (OSError, ValueError, SyntaxError, subprocess.CalledProcessError) as exc:
        payload = {
            "status": "UNRUN",
            "complete_verdict": False,
            "finding_coverage": "partial",
            "measurement": MEASUREMENT,
            "reason": f"{type(exc).__name__}: {exc}",
            "findings": [],
            "finding_count": 0,
        }
    rendered = dump_json(payload)

    if args.json_output is not None:
        output = _resolve(repo_root, args.json_output)
        atomic_write_text(output, rendered)
    else:
        print(rendered, end="")  # noqa: T201

    if payload["status"] == "UNRUN":
        return 2
    if args.fail_closed and payload["finding_count"]:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv)


def _check_conversion_contract(
    repo_root: Path,
    contract_path: Path,
    contract: dict[str, Any],
) -> list[Finding]:
    findings: list[Finding] = []
    subject = _relative(contract_path, repo_root)
    header = contract.get("package_import_gates", {})
    expected = {
        "status": "fail_closed",
        "phase": PHASE,
        "gate_command": GATE_COMMAND,
    }
    for field, expected_value in expected.items():
        if header.get(field) != expected_value:
            findings.append(
                Finding(
                    "conversion-contract",
                    subject,
                    f"`{field}` must be {expected_value!r}",
                    str(header.get(field, "")),
                )
            )
    if header.get("active_source_move_report_only_blockers") != []:
        findings.append(
            Finding(
                "conversion-contract",
                subject,
                "active source-move blockers must be empty before fail-closed conversion",
                str(header.get("active_source_move_report_only_blockers", "")),
            )
        )
    for field in ("owner", "source_contracts"):
        if not header.get(field):
            findings.append(Finding("conversion-contract", subject, f"`{field}` is required"))
    for raw_path in header.get("source_contracts", []):
        if not _path_or_glob_exists(repo_root, str(raw_path)):
            findings.append(
                Finding(
                    "conversion-contract",
                    subject,
                    "source contract path is missing",
                    str(raw_path),
                )
            )

    gates = {str(gate.get("id", "")): gate for gate in contract.get("gate", [])}
    missing = sorted(REQUIRED_GATE_IDS - set(gates))
    if missing:
        findings.append(
            Finding(
                "conversion-contract",
                subject,
                "missing converted gate ids",
                ", ".join(missing),
            )
        )
    for gate_id, gate in sorted(gates.items()):
        if gate_id not in REQUIRED_GATE_IDS:
            continue
        if gate.get("mode") != "fail_closed":
            findings.append(Finding("conversion-contract", gate_id, "gate is not fail_closed"))
        owner = str(gate.get("owner", ""))
        if not owner.startswith("team-"):
            findings.append(
                Finding("conversion-contract", gate_id, "`owner` must be a team owner", owner)
            )
        for field in ("source_contracts", "blocks"):
            if not gate.get(field):
                findings.append(Finding("conversion-contract", gate_id, f"`{field}` is required"))
        for raw_path in gate.get("source_contracts", []):
            if not _path_or_glob_exists(repo_root, str(raw_path)):
                findings.append(
                    Finding(
                        "conversion-contract",
                        gate_id,
                        "source contract path is missing",
                        str(raw_path),
                    )
                )
    return findings


def _legacy_contract_findings(report: dict[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    for item in report.get("contract_errors", []):
        findings.append(
            Finding(
                str(item.get("check", "contract")),
                str(item.get("subject", "architecture_report_only_contracts")),
                str(item.get("message", "contract error")),
                str(item.get("detail", "")),
            )
        )
    return findings


def _check_summary_blockers(summary: dict[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    missing = sorted(REQUIRED_SUMMARY_KEYS - set(summary))
    if missing:
        return [
            Finding(
                "phase6-1-summary",
                "architecture_report_only_contracts",
                "missing Phase 6.1 summary sections",
                ", ".join(missing),
            )
        ]

    import_boundary = summary["import_boundary"]
    hidden_growth = _as_int(import_boundary.get("unregistered_added_hidden_edge_count"))
    if hidden_growth:
        findings.append(
            Finding(
                "deep-import",
                "architecture/baselines/imports/deep_import.json",
                "unregistered hidden cross-package import growth",
                str(hidden_growth),
            )
        )
    surface_contract = import_boundary.get("public_surface_import_contract", {})
    surface_drift = _as_int(surface_contract.get("drift_count"))
    inventory_drift = _as_int(surface_contract.get("inventory_drift_count"))
    if surface_drift or inventory_drift:
        findings.append(
            Finding(
                "public-surface",
                "architecture/public_surface/contract.toml",
                "public-surface inventory and import contracts disagree",
                f"drift={surface_drift} inventory_drift={inventory_drift}",
            )
        )

    package_boundary = summary["package_boundary"]
    forbidden_growth = _as_int(package_boundary.get("unregistered_forbidden_edge_count"))
    if forbidden_growth:
        findings.append(
            Finding(
                "package-boundary",
                "architecture/packages/boundaries.toml",
                "unregistered forbidden package edges",
                str(forbidden_growth),
            )
        )

    dynamic_imports = summary["dynamic_imports"]
    missing_dynamic_targets = _as_int(dynamic_imports.get("missing_target_slots"))
    if missing_dynamic_targets:
        findings.append(
            Finding(
                "dynamic-import",
                "architecture/imports/dynamic.toml",
                "registered dynamic import slots are missing target ids",
                str(missing_dynamic_targets),
            )
        )

    import_cycles = summary["import_cycles"]
    new_cycles = _as_int(import_cycles.get("new_cycle_count"))
    if new_cycles:
        cycle_detail = [f"legacy_gate_finding_count={new_cycles}"]
        for field, label in (
            ("unregistered_scc_count", "unregistered_scc"),
            ("registered_scc_violation_count", "registered_scc_violation"),
            ("unresolved_dispatch_count", "dispatch_not_established"),
            ("incomplete_source_count", "incomplete_source"),
            ("other_finding_count", "other"),
        ):
            if field in import_cycles:
                cycle_detail.append(f"{label}={_as_int(import_cycles.get(field))}")
        findings.append(
            Finding(
                "import-cycle",
                "architecture/imports/lazy.toml",
                "import-cycle gate has fail-closed findings",
                " ".join(cycle_detail),
            )
        )

    package_layout = summary["package_layout"]
    layout_findings = _as_int(package_layout.get("finding_count"))
    if layout_findings:
        findings.append(
            Finding(
                "package-layout",
                "architecture/packages/layout.toml",
                "package layout findings remain outside registered exceptions",
                _render_examples(package_layout.get("findings", [])),
            )
        )

    name_collisions = summary["name_collisions"]
    collision_findings = _as_int(name_collisions.get("finding_count"))
    if collision_findings:
        findings.append(
            Finding(
                "name-collision",
                "architecture/name_registry.toml",
                "name collision findings remain outside registry/backlog",
                _render_examples(name_collisions.get("findings", [])),
            )
        )

    shim_debt = summary["shim_debt"]
    expired_shims = _as_int(shim_debt.get("expired_count"))
    if expired_shims:
        findings.append(
            Finding(
                "shim-expiry",
                "architecture/shims.toml",
                "expired shims remain without owner-approved renewal",
                str(expired_shims),
            )
        )
    return findings


def _check_module_size_ratchet(repo_root: Path) -> list[Finding]:
    return _run_module_size_ratchet(repo_root, finding_factory=Finding)


def _check_cross_cutting_concern_homes(repo_root: Path) -> list[Finding]:
    contract_path = repo_root / "architecture" / "policies" / "cross_cutting_concerns.toml"
    source_root = repo_root / "src" / "polisyos"
    if not contract_path.exists() or not source_root.exists():
        return []

    contract = _read_toml(contract_path)
    home_contract = contract.get("canonical_home_contract", {})
    if home_contract.get("fail_closed") is not True:
        return []

    concern_by_file = _cross_cutting_concern_by_file_name(contract)
    blocked_names = {
        str(item) for item in home_contract.get("blocked_file_names", []) if str(item).strip()
    }
    concern_by_file = {
        file_name: concern
        for file_name, concern in concern_by_file.items()
        if file_name in blocked_names or not blocked_names
    }
    exceptions = _cross_cutting_scoped_exceptions(contract)
    findings = _cross_cutting_exception_findings(repo_root, exceptions)

    for directory in sorted(path for path in source_root.rglob("*") if path.is_dir()):
        rel_parts = directory.relative_to(source_root).parts
        if directory.name not in concern_by_file:
            continue
        if len(rel_parts) not in {1, 2}:
            continue
        concern = concern_by_file[directory.name]
        rel = _relative(directory, repo_root)
        if _is_canonical_concern_path(rel, concern, repo_root):
            continue
        if _has_cross_cutting_exception(exceptions, rel, concern):
            continue
        findings.append(
            Finding(
                "cross-cutting-concern-home",
                rel,
                "cross-cutting concern package is outside its canonical home and lacks "
                "a scoped exception",
                _cross_cutting_detail(concern),
            )
        )

    for path in sorted(source_root.rglob("*.py")):
        file_name = path.stem
        concern = concern_by_file.get(file_name)
        if concern is None:
            continue
        rel_parts = path.relative_to(source_root).parts
        rel = _relative(path, repo_root)
        if _is_canonical_concern_path(rel, concern, repo_root):
            continue
        if len(rel_parts) >= 3 and rel_parts[1] == "_adapters" and len(rel_parts) == 3:
            if not _file_imports_module(path, concern.canonical_home):
                findings.append(
                    Finding(
                        "cross-cutting-concern-adapter",
                        rel,
                        "cross-cutting concern adapter must import its canonical home",
                        _cross_cutting_detail(concern),
                    )
                )
            continue
        if _has_cross_cutting_exception(exceptions, rel, concern):
            continue
        if len(rel_parts) <= 2:
            findings.append(
                Finding(
                    "cross-cutting-concern-home",
                    rel,
                    "cross-cutting concern root is outside its canonical home and lacks "
                    "a scoped exception",
                    _cross_cutting_detail(concern),
                )
            )
            continue
        findings.append(
            Finding(
                "cross-cutting-concern-home",
                rel,
                "group-level cross-cutting concern file must live under "
                "<package>/_adapters/<concern>.py or carry a scoped exception",
                _cross_cutting_detail(concern),
            )
        )
    return findings


def _cross_cutting_concern_by_file_name(contract: dict[str, Any]) -> dict[str, ConcernHome]:
    concerns: dict[str, ConcernHome] = {}
    for raw_concern in contract.get("concern", []):
        if not isinstance(raw_concern, dict):
            continue
        name = str(raw_concern.get("name", "")).strip()
        canonical_home = str(
            raw_concern.get("canonical_home") or raw_concern.get("canonical_interface") or ""
        ).strip()
        if not name or not canonical_home:
            continue
        file_names = raw_concern.get("file_names")
        if not isinstance(file_names, list) or not file_names:
            file_names = [name]
        for raw_file_name in file_names:
            file_name = str(raw_file_name).strip()
            if not file_name:
                continue
            concerns.setdefault(
                file_name,
                ConcernHome(
                    name=name,
                    file_name=file_name,
                    canonical_home=canonical_home,
                ),
            )
    return concerns


def _cross_cutting_scoped_exceptions(contract: dict[str, Any]) -> list[dict[str, str]]:
    exceptions: list[dict[str, str]] = []
    for raw_item in contract.get("scoped_exception", []):
        if not isinstance(raw_item, dict):
            continue
        exceptions.append({str(key): str(value) for key, value in raw_item.items()})
    return exceptions


def _cross_cutting_exception_findings(
    repo_root: Path,
    exceptions: list[dict[str, str]],
) -> list[Finding]:
    findings: list[Finding] = []
    for item in exceptions:
        rel = str(item.get("path", ""))
        subject = rel or "architecture/policies/cross_cutting_concerns.toml"
        for field in ("concern", "path", "owner", "rationale", "sunset"):
            if not str(item.get(field, "")).strip():
                findings.append(
                    Finding(
                        "cross-cutting-concern-home",
                        subject,
                        f"scoped cross-cutting concern exception missing `{field}`",
                    )
                )
        sunset = str(item.get("sunset", "")).strip()
        if sunset and sunset != "none" and not _date_is_today_or_future(sunset):
            findings.append(
                Finding(
                    "cross-cutting-concern-home",
                    subject,
                    "scoped cross-cutting concern exception sunset is expired or invalid",
                    sunset,
                )
            )
        if rel and not (repo_root / rel).exists():
            findings.append(
                Finding(
                    "cross-cutting-concern-home",
                    rel,
                    "scoped cross-cutting concern exception path is missing",
                )
            )
    return findings


def _has_cross_cutting_exception(
    exceptions: list[dict[str, str]],
    rel: str,
    concern: ConcernHome,
) -> bool:
    valid_concern_names = {concern.name, concern.file_name}
    for item in exceptions:
        if str(item.get("path", "")) != rel:
            continue
        if str(item.get("concern", "")) in valid_concern_names:
            return True
    return False


def _is_canonical_concern_path(
    rel: str,
    concern: ConcernHome,
    repo_root: Path,
) -> bool:
    canonical_rel = _canonical_home_source_rel(repo_root, concern.canonical_home)
    return rel == canonical_rel or rel.startswith(f"{canonical_rel}/")


def _canonical_home_source_rel(repo_root: Path, module_name: str) -> str:
    source_root = repo_root / "src" / Path(*module_name.split("."))
    if source_root.with_suffix(".py").exists():
        return _relative(source_root.with_suffix(".py"), repo_root)
    return _relative(source_root, repo_root)


def _cross_cutting_detail(concern: ConcernHome) -> str:
    return f"concern={concern.file_name} canonical_home={concern.canonical_home}"


def _file_imports_module(path: Path, module_name: str) -> bool:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.as_posix())
    except SyntaxError:
        return False

    parent, _, leaf = module_name.rpartition(".")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == module_name or alias.name.startswith(f"{module_name}."):
                    return True
        elif isinstance(node, ast.ImportFrom):
            imported_from = node.module or ""
            if imported_from == module_name or imported_from.startswith(f"{module_name}."):
                return True
            if imported_from == parent and any(alias.name == leaf for alias in node.names):
                return True
    return False


def _mark_summary_fail_closed(summary: dict[str, Any]) -> None:
    for key in ("import_boundary", "package_boundary", "package_layout", "name_collisions"):
        if isinstance(summary.get(key), dict):
            summary[key]["mode"] = "fail_closed"
    if isinstance(summary.get("phase6_1"), dict):
        summary["phase6_1"]["status"] = "fail_closed_conversion"
        summary["phase6_1"]["gate_command"] = GATE_COMMAND
        summary["phase6_1"]["active_source_move_report_only_blockers"] = []


def _finding_summary(findings: list[Finding]) -> dict[str, Any]:
    return {
        "mode": "fail_closed",
        "finding_count": len(findings),
        "findings": [finding.as_dict() for finding in findings],
    }


def _scientist_root_facade_summary(
    repo_root: Path,
    *,
    layout_findings: list[Finding],
    root_file_findings: list[Finding],
) -> dict[str, Any]:
    findings = [*layout_findings, *root_file_findings]
    summary = _finding_summary(findings)
    scientist_root = repo_root / "src" / "polisyos" / "scientist"
    contract_path = repo_root / "architecture" / "packages" / "scientist.toml"
    if not scientist_root.exists() or not contract_path.exists():
        summary.update(
            {
                "root_loose_py_count": 0,
                "canonical_first_level_root_count": 0,
                "compatibility_shim_root_count": 0,
                "registered_root_py_shim_count": 0,
                "registered_root_py_shim_files": [],
                "duplicate_package_file_pair_count": 0,
                "wave2_root_file_debt_count": 0,
                "unregistered_root_py_count": len(root_file_findings),
            }
        )
        return summary

    contract = _read_toml(contract_path)
    layout = contract.get("layout", {})
    allowed_names = _allowed_root_py_filenames(repo_root)
    loose_root_py_files = [
        _relative(path, repo_root)
        for path in sorted(scientist_root.glob("*.py"))
        if path.name not in allowed_names
    ]
    registered_shims = _registered_shim_paths(repo_root)
    registered_root_py_shims = [path for path in loose_root_py_files if path in registered_shims]
    canonical_roots = {str(item) for item in layout.get("canonical_first_level_roots", [])}
    canonical_roots.update(_first_level_scientist_roots(layout.get("implementation_roots", [])))
    compatibility_roots = {
        str(item).rstrip("/")
        for item in layout.get("compatibility_shim_roots", [])
        if str(item).strip()
    }
    duplicate_pairs = _existing_scientist_duplicate_package_file_pairs(repo_root, contract)
    summary.update(
        {
            "root_loose_py_count": len(loose_root_py_files),
            "root_loose_py_files": loose_root_py_files,
            "canonical_first_level_root_count": len(canonical_roots),
            "compatibility_shim_root_count": len(compatibility_roots),
            "registered_root_py_shim_count": len(registered_root_py_shims),
            "registered_root_py_shim_files": registered_root_py_shims,
            "compatibility_shim_first_level_root_count": len(
                _first_level_scientist_roots(sorted(compatibility_roots))
            ),
            "duplicate_package_file_pair_count": len(duplicate_pairs),
            "duplicate_package_file_pairs": duplicate_pairs,
            "wave2_root_file_debt_count": len(_scientist_root_facade_debt(contract)),
            "unregistered_root_py_count": len(root_file_findings),
        }
    )
    return summary


def _path_or_glob_exists(repo_root: Path, pattern: str) -> bool:
    if any(char in pattern for char in "*?["):
        return bool(list(repo_root.glob(pattern)))
    path = Path(pattern)
    if path.is_absolute():
        return path.exists()
    return (repo_root / path).exists()


if __name__ == "__main__":
    raise SystemExit(main())
