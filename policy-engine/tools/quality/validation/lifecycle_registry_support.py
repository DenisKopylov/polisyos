"""Internal family and declared-output contracts."""

from __future__ import annotations

from typing import Any

from tools.quality.validation.lifecycle_audit_constants import (
    FAMILY_LIFECYCLE_SCHEMA_PREFIX_LAYER3_FLOOR,
    FAMILY_LIFECYCLE_SCHEMA_PREFIX_MIN_SEGMENTS,
    FAMILY_LIFECYCLE_SCHEMA_PREFIX_NAMESPACE,
    GY_LIFECYCLE_ALLOWED_CLASSIFICATIONS,
    GY_SCHEMA_PREFIXES,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _has_task_scoped_gy_namespace,
    _normalize_repo_relative_path,
)


def _is_gy_lifecycle_family(family: dict[str, Any]) -> bool:
    return family.get("gy_lifecycle_family") is True


def _validate_gy_family_metadata(
    family: dict[str, Any],
    issues: list[dict[str, Any]],
) -> None:
    family_id = str(family.get("id") or "")
    for field in ("id", "owner"):
        if not str(family.get(field) or "").strip():
            issues.append(
                {
                    "code": "layer3_gy_family_lifecycle_metadata_missing",
                    "family_id": family_id,
                    "field": field,
                }
            )
    lifecycle = str(family.get("lifecycle") or "")
    if lifecycle not in GY_LIFECYCLE_ALLOWED_CLASSIFICATIONS:
        issues.append(
            {
                "code": "layer3_gy_family_bad_lifecycle_classification",
                "family_id": family_id,
                "lifecycle": lifecycle,
            }
        )
    if lifecycle == "surface_out_of_scope":
        rationale = str(family.get("surface_out_of_scope_rationale") or "")
        if not rationale.strip():
            issues.append(
                {
                    "code": "layer3_gy_surface_out_of_scope_rationale_missing",
                    "family_id": family_id,
                }
            )
    if lifecycle == "source_committed":
        if not str(family.get("source_committed_rationale") or "").strip():
            issues.append(
                {
                    "code": "layer3_gy_source_committed_rationale_missing",
                    "family_id": family_id,
                }
            )
        if not isinstance(family.get("source_integrity_sha256"), dict):
            issues.append(
                {
                    "code": "layer3_gy_source_integrity_manifest_missing",
                    "family_id": family_id,
                }
            )
    for field, expected in (
        ("gy_lifecycle_family", True),
        ("stale_output_behavior", "fail"),
        ("drift_gate", "automated"),
    ):
        if family.get(field) != expected:
            issues.append(
                {
                    "code": "layer3_gy_family_lifecycle_metadata_bad_value",
                    "family_id": family_id,
                    "field": field,
                    "expected": expected,
                    "actual": str(family.get(field)),
                }
            )
    _family_lifecycle_schema_prefixes(family, issues)
    if not family.get("regenerate_commands"):
        issues.append({"code": "layer3_gy_regenerate_command_missing", "family_id": family_id})
    if not family.get("check_command"):
        issues.append({"code": "layer3_gy_check_command_missing", "family_id": family_id})


def _validate_declared_output_path(
    value: object,
    issues: list[dict[str, Any]],
    *,
    source: str,
    family_id: str | None = None,
    bad_path_code: str = "layer3_gy_output_path_bad_path",
    bad_type_code: str = "layer3_gy_output_path_bad_type",
    workflow: str | None = None,
) -> str | None:
    """Validate one exact POSIX repo-relative output path before root derivation."""
    if not isinstance(value, str):
        issue: dict[str, Any] = {
            "code": bad_type_code,
            "source": source,
            "value_type": type(value).__name__,
        }
        if family_id is not None:
            issue["family_id"] = family_id
        if workflow is not None:
            issue["workflow"] = workflow
        issues.append(issue)
        return None

    normalized = _normalize_repo_relative_path(value)
    if normalized:
        return normalized
    issue = {
        "code": bad_path_code,
        "source": source,
        "path": value,
    }
    if family_id is not None:
        issue["family_id"] = family_id
    if workflow is not None:
        issue["workflow"] = workflow
    issues.append(issue)
    return None


def _validated_declared_output_paths(
    value: object,
    issues: list[dict[str, Any]],
    *,
    source: str,
    present: bool,
    family_id: str | None = None,
    workflow: str | None = None,
    bad_collection_code: str = "layer3_gy_output_paths_bad_type",
    bad_path_code: str = "layer3_gy_output_path_bad_path",
    bad_item_type_code: str = "layer3_gy_output_path_bad_type",
) -> list[str]:
    """Validate one declared output collection and every path before root derivation."""
    if not present:
        return []
    if not isinstance(value, (list, tuple, set)):
        issue: dict[str, Any] = {
            "code": bad_collection_code,
            "source": source,
            "value_type": type(value).__name__,
        }
        if family_id is not None:
            issue["family_id"] = family_id
        if workflow is not None:
            issue["workflow"] = workflow
        issues.append(issue)
        return []

    outputs: list[str] = []
    for item in value:
        output = _validate_declared_output_path(
            item,
            issues,
            source=source,
            family_id=family_id,
            workflow=workflow,
            bad_path_code=bad_path_code,
            bad_type_code=bad_item_type_code,
        )
        if output is not None:
            outputs.append(output)
    return outputs


def _validated_gy_family_output_paths(
    gy_families: list[dict[str, Any]],
    issues: list[dict[str, Any]],
) -> dict[int, list[str]]:
    """Validate family outputs once so every consumer shares the same path set."""
    validated: dict[int, list[str]] = {}
    for family in gy_families:
        family_id = str(family.get("id") or "")
        validated[id(family)] = _validated_declared_output_paths(
            family.get("outputs"),
            issues,
            source="generated_artifacts.family.outputs",
            present="outputs" in family,
            family_id=family_id,
        )
    return validated


def _family_lifecycle_schema_prefixes(
    family: dict[str, Any],
    issues: list[dict[str, Any]] | None = None,
) -> tuple[str, ...]:
    family_id = str(family.get("id") or "")
    raw_prefixes = family.get("lifecycle_schema_prefixes")
    if raw_prefixes is None:
        return GY_SCHEMA_PREFIXES
    if not isinstance(raw_prefixes, list):
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_family_lifecycle_schema_prefixes_bad_type",
                    "family_id": family_id,
                }
            )
        return ()
    prefixes: list[str] = []
    for raw_prefix in raw_prefixes:
        prefix = str(raw_prefix).strip()
        if not _is_bounded_family_lifecycle_schema_prefix(prefix):
            if issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_family_lifecycle_schema_prefix_unbounded",
                        "family_id": family_id,
                        "prefix": prefix,
                    }
                )
            continue
        prefixes.append(prefix)
    return tuple(dict.fromkeys(prefixes))


def _is_bounded_family_lifecycle_schema_prefix(prefix: str) -> bool:
    if not prefix or prefix.endswith(".") or ".." in prefix:
        return False
    segments = prefix.split(".")
    if len(segments) < FAMILY_LIFECYCLE_SCHEMA_PREFIX_MIN_SEGMENTS:
        return False
    if _has_task_scoped_gy_namespace(prefix):
        return True
    namespace = tuple(segments[: len(FAMILY_LIFECYCLE_SCHEMA_PREFIX_NAMESPACE)])
    if namespace != FAMILY_LIFECYCLE_SCHEMA_PREFIX_NAMESPACE:
        return False
    layer3_segment = segments[len(FAMILY_LIFECYCLE_SCHEMA_PREFIX_NAMESPACE)]
    return (
        layer3_segment.startswith(FAMILY_LIFECYCLE_SCHEMA_PREFIX_LAYER3_FLOOR)
        and layer3_segment != FAMILY_LIFECYCLE_SCHEMA_PREFIX_LAYER3_FLOOR
    )
