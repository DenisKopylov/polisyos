"""Internal marker provenance and path-scope rules."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tools.quality.validation.lifecycle_audit_constants import (
    GY_LIFECYCLE_MARKER_KEY,
    GY_SCHEMA_PREFIXES,
    ScanExclusions,
)

_G3_ANALYTICS_SEARCH_SCHEMA = "policyos.policy_design_case.layer3_g3_analytics_search.v1"


def _load_marker_scan_exclusions(
    repo_root: Path,
    issues: list[dict[str, Any]] | None = None,
) -> ScanExclusions:
    generated_path = repo_root / "architecture/generated_artifacts.toml"
    if not generated_path.is_file():
        return set(), set()
    try:
        generated = tomllib.loads(generated_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set(), set()
    return _marker_scan_exclusions_from_generated(generated, issues)


def _marker_scan_exclusions_from_generated(
    generated: dict[str, Any],
    issues: list[dict[str, Any]] | None = None,
) -> ScanExclusions:
    excluded_paths: set[str] = set()
    excluded_directories: set[str] = set()
    for entry in generated.get("gy_marker_scan_exclusion", []):
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("id") or "")
        for field in ("id", "owner", "rationale"):
            if not str(entry.get(field) or "").strip() and issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_marker_scan_exclusion_metadata_missing",
                        "entry_id": entry_id,
                        "field": field,
                    }
                )
        raw_paths = entry.get("paths") or []
        raw_directories = entry.get("directories") or []
        paths = _normalize_exclusion_values(
            raw_paths,
            entry_id=entry_id,
            field="paths",
            issues=issues,
        )
        directories = _normalize_exclusion_values(
            raw_directories,
            entry_id=entry_id,
            field="directories",
            issues=issues,
        )
        if not paths and not directories and issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_marker_scan_exclusion_empty",
                    "entry_id": entry_id,
                }
            )
        excluded_paths.update(paths)
        excluded_directories.update(directories)
    return excluded_paths, excluded_directories


def _normalize_exclusion_values(
    values: object,
    *,
    entry_id: str,
    field: str,
    issues: list[dict[str, Any]] | None,
) -> set[str]:
    if not isinstance(values, list):
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_marker_scan_exclusion_bad_type",
                    "entry_id": entry_id,
                    "field": field,
                }
            )
        return set()
    normalized: set[str] = set()
    for value in values:
        path = _normalize_repo_relative_path(str(value))
        if not path:
            if issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_marker_scan_exclusion_bad_path",
                        "entry_id": entry_id,
                        "field": field,
                        "path": str(value),
                    }
                )
            continue
        normalized.add(path)
    return normalized


def _normalize_repo_relative_path(value: str) -> str:
    """Accept only exact, canonical POSIX repository-relative contract paths."""
    if (
        not value
        or value != value.strip()
        or "\\" in value
        or value.startswith("/")
        or Path(value).is_absolute()
        or re.match(r"^[A-Za-z]:", value)
    ):
        return ""
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return ""
    return value


def _normalize_discovered_repo_relative_path(value: str) -> str:
    """Validate a path obtained from the POSIX worktree without rewriting names."""
    if not value or value.startswith("/") or Path(value).is_absolute():
        return ""
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return ""
    return value


def _path_is_marker_scan_excluded(
    relative: str,
    scope_exclusions: ScanExclusions,
) -> bool:
    excluded_paths, excluded_directories = scope_exclusions
    if relative in excluded_paths:
        return True
    return any(
        relative == directory or relative.startswith(f"{directory}/")
        for directory in excluded_directories
    )


def _is_committed_artifact_scope_path(
    relative: str,
    *,
    scope_exclusions: ScanExclusions,
) -> bool:
    normalized = _normalize_repo_relative_path(relative)
    if not normalized:
        return False
    if _path_is_marker_scan_excluded(normalized, scope_exclusions):
        return False
    return True


def _is_discovered_artifact_scope_path(
    relative: str,
    *,
    scope_exclusions: ScanExclusions,
) -> bool:
    normalized = _normalize_discovered_repo_relative_path(relative)
    if not normalized or _path_is_marker_scan_excluded(normalized, scope_exclusions):
        return False
    return True


def _artifact_has_gy_provenance(
    path: Path,
    *,
    schema_prefixes: Sequence[str] = GY_SCHEMA_PREFIXES,
) -> bool:
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return False
        if _is_g3_analytics_catalog(path, payload):
            payload = _without_g3_catalog_schema_references(payload)
        return _contains_gy_provenance(payload, schema_prefixes=schema_prefixes)
    if suffix == ".md":
        return _markdown_has_gy_lifecycle_marker(path)
    if suffix == ".toml":
        return _toml_has_gy_lifecycle_marker(path)
    return False


def _is_g3_analytics_catalog(path: Path, value: object) -> bool:
    """Return whether the JSON is the registered G3 catalog artifact."""
    return (
        tuple(path.parts[-3:])
        == ("architecture", "policy_design_case", "layer3_g3_ir_catalog_coverage.json")
        and isinstance(value, dict)
        and value.get("schema_version") == _G3_ANALYTICS_SEARCH_SCHEMA
    )


def _is_g3_catalog_row(value: object) -> bool:
    """Recognize a catalog row whose schema version describes a registered entry."""
    return (
        isinstance(value, dict)
        and isinstance(value.get("entry_id"), str)
        and value["entry_id"].startswith("ir-analytics-catalog-entry:")
        and isinstance(value.get("fqn"), str)
        and bool(value["fqn"])
        and isinstance(value.get("module"), str)
        and bool(value["module"])
    )


def _without_g3_catalog_schema_references(value: dict[str, Any]) -> dict[str, Any]:
    """Remove row-level schema references from a G3 inventory before marker discovery.

    The catalog rows describe registered IR schemas, including GY schemas. Those
    references do not change the G3 file's producer or lifecycle owner. Other
    provenance fields in the file remain available to recursive marker discovery.
    """
    coverage = value.get("ir_catalog_coverage")
    if not isinstance(coverage, dict):
        return value
    rows = coverage.get("catalog_rows")
    if not isinstance(rows, list):
        return value

    filtered_coverage = dict(coverage)
    filtered_coverage["catalog_rows"] = [
        {key: item for key, item in row.items() if key != "schema_version"}
        if _is_g3_catalog_row(row)
        else row
        for row in rows
    ]
    filtered = dict(value)
    filtered["ir_catalog_coverage"] = filtered_coverage
    return filtered


def _contains_gy_provenance(
    value: object,
    *,
    schema_prefixes: Sequence[str] = GY_SCHEMA_PREFIXES,
) -> bool:
    return _contains_gy_provenance_field(
        value,
        provenance_field=False,
        schema_prefixes=schema_prefixes,
    )


def _contains_gy_provenance_field(
    value: object,
    *,
    provenance_field: bool,
    schema_prefixes: Sequence[str],
) -> bool:
    if isinstance(value, str):
        return provenance_field and _is_lifecycle_marker_value(value, schema_prefixes)
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            if key_text in {
                "schema_version",
                "rule_version",
                "producer",
                "generator",
                "proof_source",
                "benchmark_id",
            } and _contains_gy_provenance_field(
                item,
                provenance_field=True,
                schema_prefixes=schema_prefixes,
            ):
                return True
            if _contains_gy_provenance_field(
                item,
                provenance_field=False,
                schema_prefixes=schema_prefixes,
            ):
                return True
    if isinstance(value, list):
        return any(
            _contains_gy_provenance_field(
                item,
                provenance_field=provenance_field,
                schema_prefixes=schema_prefixes,
            )
            for item in value
        )
    return False


def _markdown_has_gy_lifecycle_marker(path: Path) -> bool:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    if not lines or lines[0].strip() != "---":
        return False
    for line in lines[1:]:
        stripped = line.strip()
        if stripped == "---":
            return False
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition(":")
        if separator and key.strip() == GY_LIFECYCLE_MARKER_KEY:
            return _is_gy_marker_value(value.strip().strip("'\""))
    return False


def _toml_has_gy_lifecycle_marker(path: Path) -> bool:
    try:
        payload = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return False
    marker = payload.get(GY_LIFECYCLE_MARKER_KEY)
    return isinstance(marker, str) and _is_gy_marker_value(marker)


def _is_gy_marker_value(value: str) -> bool:
    return _is_lifecycle_marker_value(value, GY_SCHEMA_PREFIXES)


def _is_lifecycle_marker_value(value: str, schema_prefixes: Sequence[str]) -> bool:
    if tuple(schema_prefixes) == GY_SCHEMA_PREFIXES and _has_task_scoped_gy_namespace(value):
        # Discovery must survive removal of the entire family's registration.
        return True
    return any(value.startswith(prefix) for prefix in schema_prefixes)


def _has_task_scoped_gy_namespace(value: str) -> bool:
    """Recognize the existing GY producer grammar without a registry dependency."""
    segments = value.split(".")
    if segments[:3] == ["policyos", "layer3", "gy"]:
        return len(segments) >= 4 and re.fullmatch(r"[a-z][a-z0-9]*", segments[3]) is not None
    if len(segments) < 3 or segments[0] != "policyos":
        return False
    if re.fullmatch(r"gy_[a-z][a-z0-9]*", segments[1]):
        return True
    return (
        segments[1] == "policy_design_case"
        and re.fullmatch(r"gy_[a-z][a-z0-9]*", segments[2]) is not None
    )
