"""Internal generated-contract output-root inventory and data loading."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

from tools.quality.validation.lifecycle_path_inventory import _iter_repo_relative_output_files
from tools.quality.validation.lifecycle_registry_support import _validated_declared_output_paths


def _derive_gy_output_root_directories(
    repo_root: Path,
    gy_families: list[dict[str, Any]],
    family_output_paths: dict[int, list[str]],
    producer_declared_outputs: set[str],
    source_committed_outputs: set[str],
    issues: list[dict[str, Any]],
) -> set[str]:
    output_paths = set(producer_declared_outputs) | set(source_committed_outputs)
    for family in gy_families:
        output_paths.update(family_output_paths[id(family)])
    output_paths.update(
        _public_surface_gy_generated_artifact_outputs(
            repo_root,
            gy_family_ids={str(family.get("id") or "") for family in gy_families},
            issues=issues,
        )
    )
    return {
        PurePosixPath(output).parent.as_posix()
        for output in output_paths
        if PurePosixPath(output).parent.as_posix() != "."
    }


def _public_surface_gy_generated_artifact_outputs(
    repo_root: Path,
    *,
    gy_family_ids: set[str],
    issues: list[dict[str, Any]] | None = None,
) -> set[str]:
    contract_path = repo_root / "architecture/public_surface/contract.toml"
    if not contract_path.is_file():
        return set()
    try:
        contract = tomllib.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    issue_sink = issues if issues is not None else []
    outputs: set[str] = set()
    for family in contract.get("generated_artifact_family", []):
        if not isinstance(family, dict):
            continue
        family_id = str(family.get("id") or "")
        if family_id not in gy_family_ids and not family_id.startswith(
            "policy-design-case-layer3-gy"
        ):
            continue
        outputs.update(
            _validated_declared_output_paths(
                family.get("outputs"),
                issue_sink,
                source="public_surface.generated_artifact_family.outputs",
                present="outputs" in family,
                family_id=family_id,
            )
        )
    return outputs


def _iter_contract_derived_output_root_files(
    repo_root: Path,
    output_root_directories: set[str],
    *,
    issues: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Return the complete member inventory beneath selected output roots."""
    return _iter_repo_relative_output_files(
        repo_root,
        output_root_directories,
        issues=issues,
    )


def _load_toml(path: Path) -> dict[str, Any]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
