#!/usr/bin/env python3
"""Read-only Phase 0.1 inventory for last-mile repository regressions."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tools.lib.document_references import filter_live_reference_scan_text
from tools.lib.fs import write_scoped_report_text
from tools.lib.imports import ensure_repo_import_roots

REPO_ROOT, _SRC_ROOT = ensure_repo_import_roots(__file__)

SCHEMA_VERSION = "repository.last_mile_inventory.v1"
PHASE = "0.1"
GENERATED_AT = "2026-05-07T00:00:00Z"
LAST_REVIEWED = "2026-05-07"
DEFAULT_BASELINE_DIR = Path("architecture") / "baselines" / "repository_best_in_class_last_mile"
DEFAULT_INVENTORY = DEFAULT_BASELINE_DIR / "inventory.json"
PLAN_PATH = Path("docs/plans/active/REPOSITORY_BEST_IN_CLASS_LAST_MILE_REMEDIATION_PLAN.md")

from tools.quality.validation.repository_source_topology import (
    _ACTIVE_CENSUS,  # noqa: F401
    CANONICAL_ARCHITECTURE_TEST_ROOT,  # noqa: F401
    CROSS_CUTTING_NAMES,  # noqa: F401
    EXPECTED_FINDING_IDS,  # noqa: F401
    GOVERNANCE_AUDIT_NAMES,  # noqa: F401
    IGNORED_DIR_NAMES,  # noqa: F401
    LOCAL_JUNK_NAMES,  # noqa: F401
    PACKAGE_OWNER,  # noqa: F401
    PHASE0_4_ALLOWED_NAME_DECISIONS,  # noqa: F401
    PHASE0_4_ALLOWED_SCIENTIST_ACTIONS,  # noqa: F401
    PHASE0_4_CONCERN_ALIASES,  # noqa: F401
    PHASE0_4_REQUIRED_CONCERNS,  # noqa: F401
    PHASE0_4_REQUIRED_SCIENTIST_FAMILIES,  # noqa: F401
    REMOVED_ARCHITECTURE_TEST_ROOT,  # noqa: F401
    REQUIRED_FINDING_FIELDS,  # noqa: F401
    SCIENTIST_PARALLEL_FAMILIES,  # noqa: F401
    SEMANTIC_DUPLICATE_PAIRS,  # noqa: F401
    TEXT_SUFFIXES,  # noqa: F401
    _collect_loose_root_modules,  # noqa: F401
    _collect_phase0_4_cross_cutting_concerns,  # noqa: F401
    _collect_phase0_4_name_collisions,  # noqa: F401
    _collect_phase0_4_scientist_parallel_implementations,  # noqa: F401
    _collect_schema_residue,  # noqa: F401
    _collect_scientist_parallel_families,  # noqa: F401
    _collect_semantic_pairs,  # noqa: F401
    _collect_single_file_shell_packages,  # noqa: F401
    _direct_python_files,  # noqa: F401
    _existing_paths,  # noqa: F401
    _exists,  # noqa: F401
    _first_level_name_index,  # noqa: F401
    _git_lines,  # noqa: F401
    _glob,  # noqa: F401
    _is_dir,  # noqa: F401
    _is_file,  # noqa: F401
    _is_single_file_shell_package,  # noqa: F401
    _is_tracked,  # noqa: F401
    _iterdir,  # noqa: F401
    _load_json,  # noqa: F401
    _load_toml,  # noqa: F401
    _package_from_location,  # noqa: F401
    _package_name,  # noqa: F401
    _phase0_4_concern_contracts,  # noqa: F401
    _phase0_4_existing_locations,  # noqa: F401
    _phase0_4_first_level_directory_index,  # noqa: F401
    _phase0_4_name_decisions,  # noqa: F401
    _phase0_4_registry_coverage,  # noqa: F401
    _read_text,  # noqa: F401
    _rel,  # noqa: F401
    _repeated_name_groups,  # noqa: F401
    _RepositoryCensus,  # noqa: F401
    _single_file_shell_policy,  # noqa: F401
    _source_package_dirs,  # noqa: F401
    _src_package_for_relpath,  # noqa: F401
    _tracked_paths,  # noqa: F401
    _walk,  # noqa: F401
    _walk_source_paths,  # noqa: F401
)


def _extract_sunset(readme_path: Path, repo_root: Path) -> dict[str, Any]:
    try:
        text = _read_text(readme_path)
    except FileNotFoundError:
        if _is_tracked(readme_path):
            raise
        text = ""
    date_match = None
    for line in text.splitlines():
        if "sunset" not in line.lower():
            continue
        date_match = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", line)
        if date_match:
            break
    return {
        "metadata_present": date_match is not None,
        "sunset_date": date_match.group(1) if date_match else None,
        "source": _rel(readme_path, repo_root) if _exists(readme_path) else None,
    }


def _merge_sunsets(repo_root: Path, paths: Sequence[str]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    dates: list[str] = []
    for path in paths:
        readme = repo_root / path / "README.md"
        sunset = _extract_sunset(readme, repo_root)
        rows.append({"path": path, **sunset})
        if sunset["sunset_date"]:
            dates.append(str(sunset["sunset_date"]))
    return {
        "metadata_present": any(row["metadata_present"] for row in rows),
        "sunset_date": sorted(set(dates))[0] if dates else None,
        "source": rows[0]["source"] if len(rows) == 1 else None,
        "rows": rows,
    }


def _collect_large_modules(repo_root: Path) -> dict[str, Any]:
    contract = _load_toml(repo_root / "architecture" / "module_size_budget.toml")
    rows: list[dict[str, Any]] = []
    for item in contract.get("budget", []):
        if not isinstance(item, Mapping):
            continue
        path = str(item.get("path", ""))
        current = int(item.get("current_lines") or item.get("baseline_lines") or 0)
        target = int(item.get("target_lines") or 0)
        if path and current > target:
            rows.append(
                {
                    "path": path,
                    "package": str(item.get("package", "")),
                    "owner": str(item.get("owner", "")),
                    "current_lines": current,
                    "target_lines": target,
                    "sunset": str(item.get("sunset", "")),
                }
            )
    return {"rows": rows, "paths": [row["path"] for row in rows]}


def _collect_mirror_regression_packages(repo_root: Path) -> dict[str, Any]:
    target_packages = {"scientist", "fabric", "foundry", "ir", "core", "berl", "lex", "scholar"}
    payload = _load_json(
        repo_root
        / "architecture"
        / "baselines"
        / "repository_best_in_class_phase0_4"
        / "verification_inventory.json"
    )
    rows: list[dict[str, Any]] = []
    for row in payload.get("ratchet_starting_points", []):
        if not isinstance(row, Mapping) or row.get("package") not in target_packages:
            continue
        package = str(row["package"])
        path = f"architecture/packages/{package}.toml"
        rows.append(
            {
                "path": path,
                "package": package,
                "mirror_floor": row.get("mirror_floor"),
                "property_file_floor": row.get("property_file_floor"),
                "unit_test_file_floor": row.get("unit_test_file_floor"),
            }
        )
    return {"rows": rows, "paths": [row["path"] for row in rows]}


def _collect_local_ignored_residue(repo_root: Path) -> list[str]:
    residue: set[str] = set()
    for path in _git_lines(repo_root, "ls-files", "-o", "-i", "--exclude-standard"):
        parts = path.split("/")
        if len(parts) >= 2 and parts[0] == "_build" and parts[1].startswith("phase7-local-junk"):
            residue.add("/".join(parts[:2]))
            continue
        if parts and parts[0] in LOCAL_JUNK_NAMES:
            residue.add(parts[0])
    return sorted(residue)


def _collect_architecture_gate_split(repo_root: Path) -> list[str]:
    root_files = sorted(
        _rel(path, repo_root)
        for path in _glob(repo_root / "architecture", "*gate*.toml")
        if _is_file(path)
    )
    gate_files = sorted(
        _rel(path, repo_root)
        for path in _glob(repo_root / "architecture" / "gates", "*", recursive=True)
        if _is_file(path)
    )
    return root_files + gate_files


def _collect_entry_point_example_gaps(repo_root: Path) -> dict[str, Any]:
    pyproject = _load_toml(repo_root / "pyproject.toml")
    project = pyproject.get("project", {}) if isinstance(pyproject.get("project"), Mapping) else {}
    groups = (
        project.get("entry-points", {}) if isinstance(project.get("entry-points"), Mapping) else {}
    )
    group_name = "polisyos.scientist_governance_passes"
    entries = groups.get(group_name, {}) if isinstance(groups.get(group_name), Mapping) else {}
    example_paths = [
        path
        for path in _tracked_paths(repo_root)
        if path.startswith("examples/") and "scientist" in path.lower()
    ]
    paths = ["pyproject.toml"]
    paths.extend(example_paths)
    return {
        "paths": sorted(set(paths)),
        "entry_point_group": group_name,
        "entry_point_count": len(entries),
        "scientist_example_count": len(example_paths),
    }


def _collect_adr_index_paths(repo_root: Path) -> list[str]:
    paths = [
        "docs/adr/index.toml",
        "docs/adr/index.md",
        "tools/quality/validation/generate_adr_index.py",
    ]
    return _existing_paths(repo_root, paths)


def _collect_operability_bundle_paths(repo_root: Path) -> list[str]:
    component_root = repo_root / "ops" / "components"
    if not _exists(component_root):
        return []
    required = (
        "alerts.yml",
        "dashboard.json",
        "retention-policy.toml",
        "runtime-contract.toml",
        "slo.yaml",
    )
    paths: list[str] = (
        ["ops/components/index.toml"] if _exists(component_root / "index.toml") else []
    )
    for child in sorted(_iterdir(component_root)):
        if not _is_dir(child):
            continue
        missing = [name for name in required if not _exists(child / name)]
        if missing:
            paths.append(_rel(child, repo_root))
    return sorted(set(paths))


def _collect_tool_budget_paths(repo_root: Path) -> dict[str, Any]:
    contract = _load_toml(repo_root / "architecture" / "module_size_budget.toml")
    budgets = contract.get("budget", [])
    budget_paths = {
        str(item.get("path"))
        for item in budgets
        if isinstance(item, Mapping)
        and str(item.get("path", "")).startswith("tools/quality/validation/")
    }
    new_tool = "tools/quality/validation/repository_last_mile_inventory.py"
    return {
        "paths": [new_tool, "architecture/module_size_budget.toml"],
        "budget_registered": new_tool in budget_paths,
    }


def _collect_test_helper_paths(repo_root: Path) -> list[str]:
    tracked = _tracked_paths(repo_root)
    paths = [
        path
        for path in tracked
        if path.startswith("tests/_helpers/")
        or (path.startswith("tests/") and path.endswith("/conftest.py"))
    ]
    return sorted(paths)


def _collect_frontend_mentions(repo_root: Path) -> list[str]:
    paths: list[str] = []
    for rel_path in sorted(_tracked_paths(repo_root)):
        if rel_path.startswith(("frontend/", "_build/", "_cache/", ".venv/")):
            continue
        path = repo_root / rel_path
        if path.suffix not in TEXT_SUFFIXES:
            continue
        text = filter_live_reference_scan_text(Path(rel_path), _read_text(path))
        if "frontend/" in text or "`frontend`" in text or "frontend path" in text.lower():
            paths.append(rel_path)
    return paths


def _collect_taxonomy_paths(repo_root: Path) -> list[str]:
    architecture_root = repo_root / "architecture"
    concern_terms = ("taxonomy", "concept", "gate", "concern")
    return sorted(
        _rel(path, repo_root)
        for path in _glob(architecture_root, "*.toml")
        if _is_file(path) and any(term in path.stem for term in concern_terms)
    )


def _finding(
    *,
    finding_id: str,
    kind: str,
    owner: str,
    package: str,
    paths: Sequence[str],
    suggested_target: str,
    current_status: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    sunset: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    unique_paths = sorted(dict.fromkeys(paths))
    row: dict[str, Any] = {
        "finding_id": finding_id,
        "kind": kind,
        "owner": owner,
        "package": package,
        "path": unique_paths[0] if unique_paths else "",
        "paths": unique_paths,
        "count": len(unique_paths),
        "suggested_target": suggested_target,
        "current_status": current_status or ("observed" if unique_paths else "not_observed"),
    }
    if metadata is not None:
        row["metadata"] = dict(metadata)
    if sunset is not None:
        row["sunset"] = dict(sunset)
    return row


def collect_inventory(
    repo_root: Path = REPO_ROOT,
    *,
    include_local_ignored_residue: bool = False,
) -> dict[str, Any]:
    repo_root = repo_root.resolve()
    token = _ACTIVE_CENSUS.set(
        _RepositoryCensus.read(repo_root, tracked_names=_tracked_paths(repo_root))
    )
    try:
        return _collect_inventory(
            repo_root, include_local_ignored_residue=include_local_ignored_residue
        )
    finally:
        _ACTIVE_CENSUS.reset(token)


def _collect_inventory(repo_root: Path, *, include_local_ignored_residue: bool) -> dict[str, Any]:
    loose = _collect_loose_root_modules(repo_root)
    shells = _collect_single_file_shell_packages(repo_root)
    semantic_pairs = _collect_semantic_pairs(repo_root)
    scientist_families = _collect_scientist_parallel_families(repo_root)
    concern_groups = _repeated_name_groups(repo_root, CROSS_CUTTING_NAMES)
    repeated_groups = _repeated_name_groups(repo_root, GOVERNANCE_AUDIT_NAMES)
    large_modules = _collect_large_modules(repo_root)
    mirror = _collect_mirror_regression_packages(repo_root)
    shims = _existing_paths(repo_root, ("src/polisyos/ddm_15_7", "src/polisyos/synthetic_world"))
    local_residue = (
        _collect_local_ignored_residue(repo_root) if include_local_ignored_residue else []
    )
    entry_examples = _collect_entry_point_example_gaps(repo_root)
    tool_budget = _collect_tool_budget_paths(repo_root)

    findings = [
        _finding(
            finding_id="LM-001",
            kind="package_root_loose_python",
            owner="team-scientist",
            package="scientist",
            paths=loose["paths"],
            suggested_target="src/polisyos/scientist/<domain>/",
            metadata={"by_package": loose["by_package"]},
        ),
        _finding(
            finding_id="LM-002",
            kind="single_file_shell_package",
            owner="team-fabric,team-ir",
            package="fabric,ir",
            paths=shells["paths"],
            suggested_target="package-local implementation module or dated facade exception",
            metadata={"by_package": shells["by_package"], "policy": shells["policy"]},
        ),
        _finding(
            finding_id="LM-003",
            kind="near_duplicate_sibling_package",
            owner="team-ir",
            package="ir",
            paths=_existing_paths(
                repo_root, ("src/polisyos/ir/references", "src/polisyos/ir/refs")
            ),
            suggested_target="src/polisyos/ir/references",
        ),
        _finding(
            finding_id="LM-004",
            kind="near_duplicate_sibling_package",
            owner="team-scientist",
            package="scientist",
            paths=_existing_paths(
                repo_root,
                ("src/polisyos/scientist/orchestration", "src/polisyos/scientist/orchestrator"),
            ),
            suggested_target="src/polisyos/scientist/orchestration",
        ),
        _finding(
            finding_id="LM-005",
            kind="semantic_duplicate_pair",
            owner="team-scientist",
            package="scientist",
            paths=[path for pair in semantic_pairs for path in pair["paths"]],
            suggested_target="scientist domain packages with root-file compatibility shims",
            metadata={"semantic_pairs": semantic_pairs},
        ),
        _finding(
            finding_id="LM-006",
            kind="compatibility_wrapper_sunset",
            owner="team-architecture",
            package="ddm_15_7,synthetic_world",
            paths=shims,
            suggested_target="src/polisyos/ddm and src/polisyos/foundry/agent_sim/world",
            sunset=_merge_sunsets(repo_root, shims),
        ),
        _finding(
            finding_id="LM-007",
            kind="large_module_ratchet",
            owner="owning-package-teams",
            package="foundry,data_forge,scientist,runtime",
            paths=large_modules["paths"],
            suggested_target="architecture/module_size_budget.toml extraction_sequence",
            metadata={"modules": large_modules["rows"]},
        ),
        _finding(
            finding_id="LM-008",
            kind="mirror_coverage_regression_baseline",
            owner="team-quality",
            package="scientist,fabric,foundry,ir,core,berl,lex,scholar",
            paths=mirror["paths"],
            suggested_target="architecture/tests/ratchets.toml",
            metadata={"packages": mirror["rows"]},
        ),
        _finding(
            finding_id="LM-009",
            kind="local_ignored_residue",
            owner="team-devx",
            package="repository",
            paths=local_residue,
            suggested_target="_build/.tmp or remove after evidence capture",
            metadata={"known_junk_names": sorted(LOCAL_JUNK_NAMES)},
        ),
        _finding(
            finding_id="LM-010",
            kind="redirect_only_directory",
            owner="team-quality",
            package="tests",
            paths=_existing_paths(repo_root, (REMOVED_ARCHITECTURE_TEST_ROOT,)),
            suggested_target=CANONICAL_ARCHITECTURE_TEST_ROOT,
            sunset=_merge_sunsets(
                repo_root,
                _existing_paths(repo_root, (REMOVED_ARCHITECTURE_TEST_ROOT,)),
            ),
        ),
        _finding(
            finding_id="LM-011",
            kind="integration_bridge_coverage_gap",
            owner="team-quality",
            package="tests",
            paths=sorted(
                path
                for path in _tracked_paths(repo_root)
                if path.startswith("tests/integration/") and path.endswith(".py")
            ),
            suggested_target="tests/integration/<package_bridge>/",
            current_status="needs_review",
        ),
        _finding(
            finding_id="LM-012",
            kind="redirect_only_directory",
            owner="team-frontend",
            package="frontend",
            paths=_existing_paths(repo_root, ("frontend",)),
            suggested_target="apps/ and packages/",
            sunset=_merge_sunsets(repo_root, _existing_paths(repo_root, ("frontend",))),
        ),
        _finding(
            finding_id="LM-013",
            kind="architecture_gate_split",
            owner="team-architecture",
            package="architecture",
            paths=_collect_architecture_gate_split(repo_root),
            suggested_target="architecture/gates/** or registered root-level exception",
        ),
        _finding(
            finding_id="LM-014",
            kind="directory_role_review",
            owner="team-data-forge",
            package="data_forge",
            paths=_existing_paths(repo_root, ("data/policy-engine-local",)),
            suggested_target="data/<documented-local-role>",
        ),
        _finding(
            finding_id="LM-015",
            kind="cross_cutting_concern_duplicate",
            owner="team-architecture",
            package="multiple",
            paths=[path for group in concern_groups for path in group["paths"]],
            suggested_target="architecture/contracts/cross_cutting_concerns.toml",
            metadata={"repeated_names": concern_groups},
        ),
        _finding(
            finding_id="LM-016",
            kind="scientist_parallel_family",
            owner="team-scientist",
            package="scientist",
            paths=[path for family in scientist_families for path in family["paths"]],
            suggested_target="src/polisyos/scientist/<canonical-family>/",
            metadata={"families": scientist_families},
        ),
        _finding(
            finding_id="LM-017",
            kind="repeated_cross_package_name",
            owner="team-architecture",
            package="multiple",
            paths=[path for group in repeated_groups for path in group["paths"]],
            suggested_target="architecture/name_registry.toml",
            metadata={"repeated_names": repeated_groups},
        ),
        _finding(
            finding_id="LM-018",
            kind="public_entrypoint_example_gap",
            owner="team-devx",
            package="examples",
            paths=entry_examples["paths"],
            suggested_target="examples/scientist_governance_passes/",
            current_status="needs_review",
            metadata=entry_examples,
        ),
        _finding(
            finding_id="LM-019",
            kind="adr_thematic_index_gap",
            owner="team-docs",
            package="docs",
            paths=_collect_adr_index_paths(repo_root),
            suggested_target="docs/adr/index.md generated from docs/adr/index.toml",
        ),
        _finding(
            finding_id="LM-020",
            kind="operability_bundle_completeness",
            owner="team-ops",
            package="ops",
            paths=_collect_operability_bundle_paths(repo_root),
            suggested_target="ops/components/<component>/ complete bundle",
            current_status="needs_review",
        ),
        _finding(
            finding_id="LM-021",
            kind="validation_tool_budget_gap",
            owner="team-devx",
            package="tools",
            paths=tool_budget["paths"],
            suggested_target="architecture/module_size_budget.toml",
            current_status="needs_review",
            metadata=tool_budget,
        ),
        _finding(
            finding_id="LM-022",
            kind="top_level_schema_python_cache_residue",
            owner="team-architecture",
            package="schemas",
            paths=_collect_schema_residue(repo_root),
            suggested_target="src/polisyos/schemas or generated schema artifacts",
        ),
        _finding(
            finding_id="LM-023",
            kind="test_helper_duplication_surface",
            owner="team-quality",
            package="tests",
            paths=_collect_test_helper_paths(repo_root),
            suggested_target="tests/_helpers contract and layer-local conftest policy",
            current_status="needs_review",
        ),
        _finding(
            finding_id="LM-024",
            kind="shim_sunset_caller_report_gap",
            owner="team-architecture",
            package="compatibility-shims",
            paths=shims + ["architecture/tests/ratchets.toml"],
            suggested_target="caller report for each sunset shim",
            current_status="needs_review",
            sunset=_merge_sunsets(repo_root, shims),
        ),
        _finding(
            finding_id="LM-025",
            kind="stale_frontend_path_reference",
            owner="team-frontend",
            package="frontend",
            paths=_collect_frontend_mentions(repo_root),
            suggested_target="apps/ and packages/ references",
            current_status="needs_review",
        ),
        _finding(
            finding_id="LM-026",
            kind="architecture_taxonomy_closure",
            owner="team-architecture",
            package="architecture",
            paths=_collect_taxonomy_paths(repo_root),
            suggested_target="architecture/conceptual_groups.toml and concern taxonomy closure",
            current_status="needs_review",
        ),
    ]

    return {
        "schema_version": SCHEMA_VERSION,
        "phase": PHASE,
        "generated_at": GENERATED_AT,
        "last_reviewed": LAST_REVIEWED,
        "mode": "read_only_inventory",
        "plan": PLAN_PATH.as_posix(),
        "name_collisions": _collect_phase0_4_name_collisions(repo_root),
        "cross_cutting_concerns": _collect_phase0_4_cross_cutting_concerns(repo_root),
        "scientist_parallel_implementations": _collect_phase0_4_scientist_parallel_implementations(
            repo_root
        ),
        "finding_ids": list(EXPECTED_FINDING_IDS),
        "findings": findings,
        "summary": {
            "finding_count": len(findings),
            "observed_count": sum(
                1 for finding in findings if finding["current_status"] == "observed"
            ),
            "needs_review_count": sum(
                1 for finding in findings if finding["current_status"] == "needs_review"
            ),
            "not_observed_count": sum(
                1 for finding in findings if finding["current_status"] == "not_observed"
            ),
            "path_count": sum(int(finding["count"]) for finding in findings),
        },
    }


def validate_inventory(inventory: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    for section in (
        "name_collisions",
        "cross_cutting_concerns",
        "scientist_parallel_implementations",
    ):
        if not isinstance(inventory.get(section), Mapping):
            errors.append(f"inventory.{section} must be an object")

    name_collisions = inventory.get("name_collisions")
    if isinstance(name_collisions, Mapping):
        for finding in name_collisions.get("findings", []):
            if isinstance(finding, Mapping):
                errors.append(f"name collision: {finding.get('name')}: {finding.get('message')}")

    concerns_payload = inventory.get("cross_cutting_concerns")
    if isinstance(concerns_payload, Mapping):
        for finding in concerns_payload.get("findings", []):
            if isinstance(finding, Mapping):
                errors.append(f"concern: {finding.get('name')}: {finding.get('message')}")
        concern_names = {
            row.get("name")
            for row in concerns_payload.get("concerns", [])
            if isinstance(row, Mapping)
        }
        missing_concerns = sorted(set(PHASE0_4_REQUIRED_CONCERNS) - concern_names)
        if missing_concerns:
            errors.append(f"missing Phase 0.4 concerns: {', '.join(missing_concerns)}")

    scientist_payload = inventory.get("scientist_parallel_implementations")
    if isinstance(scientist_payload, Mapping):
        for finding in scientist_payload.get("findings", []):
            if isinstance(finding, Mapping):
                errors.append(f"scientist: {finding.get('family_id')}: {finding.get('message')}")
        family_ids = {
            row.get("family_id")
            for row in scientist_payload.get("families", [])
            if isinstance(row, Mapping)
        }
        missing_families = sorted(PHASE0_4_REQUIRED_SCIENTIST_FAMILIES - family_ids)
        if missing_families:
            errors.append(f"missing Scientist families: {', '.join(missing_families)}")
        for row in scientist_payload.get("families", []):
            if (
                isinstance(row, Mapping)
                and row.get("action") not in PHASE0_4_ALLOWED_SCIENTIST_ACTIONS
            ):
                errors.append(f"unsupported Scientist action: {row.get('family_id')}")

    findings = inventory.get("findings")
    if not isinstance(findings, list):
        return ["inventory.findings must be a list"]
    observed_ids = [
        finding.get("finding_id") for finding in findings if isinstance(finding, Mapping)
    ]
    if set(observed_ids) != set(EXPECTED_FINDING_IDS):
        errors.append(f"inventory findings must report exactly {', '.join(EXPECTED_FINDING_IDS)}")
    if len(observed_ids) != len(set(observed_ids)):
        errors.append("inventory findings must not contain duplicate finding_id values")
    for finding in findings:
        if not isinstance(finding, Mapping):
            errors.append("inventory findings must be objects")
            continue
        finding_id = str(finding.get("finding_id", "<missing>"))
        missing = REQUIRED_FINDING_FIELDS - set(finding)
        if missing:
            errors.append(f"{finding_id}: missing fields {sorted(missing)}")
        paths = finding.get("paths")
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            errors.append(f"{finding_id}: paths must be a list of strings")
            continue
        if finding.get("count") != len(paths):
            errors.append(f"{finding_id}: count must equal len(paths)")
        if finding.get("current_status") not in {"observed", "not_observed", "needs_review"}:
            errors.append(f"{finding_id}: invalid current_status")
        if "sunset" in finding and not isinstance(finding["sunset"], Mapping):
            errors.append(f"{finding_id}: sunset must be an object when present")
    return errors


def dump_json(inventory: Mapping[str, Any]) -> str:
    return json.dumps(inventory, indent=2, sort_keys=True) + "\n"


def write_phase0_4_baselines(
    inventory: Mapping[str, Any],
    baseline_dir: Path = REPO_ROOT / DEFAULT_BASELINE_DIR,
) -> None:
    baseline_dir.mkdir(parents=True, exist_ok=True)
    snapshots = {
        "name_collisions.json": inventory["name_collisions"],
        "cross_cutting_concerns.json": inventory["cross_cutting_concerns"],
        "scientist_parallel_implementations.json": inventory["scientist_parallel_implementations"],
    }
    for filename, payload in snapshots.items():
        (baseline_dir / filename).write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


def check_artifacts(repo_root: Path = REPO_ROOT, baseline_path: Path | None = None) -> list[str]:
    repo_root = repo_root.resolve()
    if baseline_path is None:
        baseline_path = repo_root / DEFAULT_INVENTORY
        token = _ACTIVE_CENSUS.set(
            _RepositoryCensus.read(repo_root, tracked_names=_tracked_paths(repo_root))
        )
        try:
            if not _is_file(baseline_path):
                return [f"missing baseline: {_rel(baseline_path, repo_root)}"]
            current = dump_json(collect_inventory(repo_root))
            expected = _read_text(baseline_path)
        finally:
            _ACTIVE_CENSUS.reset(token)
    else:
        # An explicit comparison artifact is an input supplied by the operator,
        # including diagnostic baselines outside this repository's tracked set.
        baseline_path = baseline_path if baseline_path.is_absolute() else repo_root / baseline_path
        current = dump_json(collect_inventory(repo_root))
        if not baseline_path.exists():
            return [f"missing baseline: {_rel(baseline_path, repo_root)}"]
        expected = baseline_path.read_text(encoding="utf-8")
    if current != expected:
        return [f"baseline drift: {_rel(baseline_path, repo_root)}"]
    return []


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--json-output", type=Path)
    parser.add_argument(
        "--include-local-ignored-residue",
        action="store_true",
        help=(
            "Include ignored local residue in LM-009. The committed baseline omits "
            "this local-only state so clean checkouts remain stable."
        ),
    )
    parser.add_argument(
        "--write-phase0-4-baselines",
        action="store_true",
        help="Refresh committed Phase 0.4 section baseline JSON files.",
    )
    parser.add_argument(
        "--check", action="store_true", help="Fail if the committed baseline drifts"
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return _run(args)
    except (OSError, UnicodeError, ValueError, subprocess.CalledProcessError) as error:
        detail = str(error).replace(f"{args.repo_root.resolve()}/", "")
        print(f"ambiguous inventory input: {type(error).__name__}: {detail}", file=sys.stderr)
        return 1


def _run(args: argparse.Namespace) -> int:
    repo_root = args.repo_root.resolve()
    inventory = collect_inventory(
        repo_root,
        include_local_ignored_residue=args.include_local_ignored_residue,
    )
    errors = validate_inventory(inventory)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    payload = dump_json(inventory)
    if args.write_phase0_4_baselines:
        write_phase0_4_baselines(inventory, repo_root / DEFAULT_BASELINE_DIR)
        print(
            "Wrote Phase 0.4 last-mile baseline JSON files: "
            f"{_rel(repo_root / DEFAULT_BASELINE_DIR, repo_root)}"
        )
    if args.json_output:
        output = (
            args.json_output if args.json_output.is_absolute() else repo_root / args.json_output
        )
        write_scoped_report_text(output, payload, encoding="utf-8", atomic=False)
        print(f"Wrote last-mile inventory JSON: {_rel(output, repo_root)}")
    else:
        print(payload, end="")
    if args.check:
        drift = check_artifacts(repo_root)
        if drift:
            for error in drift:
                print(error, file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
