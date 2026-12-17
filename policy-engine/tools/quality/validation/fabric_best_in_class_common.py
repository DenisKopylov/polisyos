"""Common responsibilities for the Fabric baseline inventory."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from tools.lib.fs import (
    FileReadMeasurement,  # noqa: F401
    measured_is_dir,
    measured_is_file,
    measured_read_text,
)

SCHEMA_VERSION = "fabric.best_in_class_manifest.v1"

GENERATED_AT = "2026-04-26T00:00:00Z"

PHASE = 0

OWNER = "@fabric-owners"

STATUS_VALUES = (
    "implemented",
    "partial",
    "missing",
    "not_applicable",
    "accepted_risk",
    "blocked_by_research",
)

PRIORITY_VALUES = ("P0", "P1", "P2", "P3")

PLANES = ("source", "evidence", "semantics", "world", "trust")

FOLLOW_UP_PLACEHOLDER = "Follow-up placeholder: create a tracked issue before ratchet mode."


def _path_exists(path: Path) -> bool:
    """Probe whether a repository path is a file or directory, with a receipt."""
    return measured_is_file(path) or measured_is_dir(path)


def _rel(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _read_text(path: Path) -> str:
    if not _path_exists(path):
        return ""
    return measured_read_text(path, encoding="utf-8")


def _load_json(path: Path) -> dict[str, Any]:
    if not _path_exists(path):
        return {}
    try:
        payload = json.loads(measured_read_text(path, encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _contract_ids(path: Path) -> list[str]:
    return sorted(_contract_records(path))


def _contract_records(path: Path) -> dict[str, dict[str, Any]]:
    contracts = _load_json(path).get("contracts", {})
    if not isinstance(contracts, dict):
        return {}
    return {
        str(contract_id): meta for contract_id, meta in contracts.items() if isinstance(meta, dict)
    }


def _snapshot_records(path: Path, key: str) -> dict[str, dict[str, Any]]:
    records = _load_json(path).get(key, {})
    if not isinstance(records, dict):
        return {}
    return {str(record_id): meta for record_id, meta in records.items() if isinstance(meta, dict)}


def _source_contract_field_ids(contract: Mapping[str, Any]) -> set[str]:
    schema = contract.get("schema", {})
    if not isinstance(schema, Mapping):
        return set()
    fields = schema.get("fields", [])
    if not isinstance(fields, list):
        return set()
    field_ids: set[str] = set()
    for field in fields:
        if not isinstance(field, Mapping):
            continue
        field_id = field.get("field_id") or field.get("name")
        if field_id:
            field_ids.add(str(field_id))
    return field_ids


def _source_contract_field_policy_ids(contract: Mapping[str, Any]) -> set[str]:
    security = contract.get("security", {})
    if not isinstance(security, Mapping):
        return set()
    policies = security.get("field_policies", [])
    if not isinstance(policies, list):
        return set()
    return {
        str(policy.get("field_id"))
        for policy in policies
        if isinstance(policy, Mapping) and policy.get("field_id")
    }


def _source_contract_has_complete_field_policy_coverage(
    contract: Mapping[str, Any],
) -> bool:
    policy_ids = _source_contract_field_policy_ids(contract)
    if not policy_ids:
        return False
    if "*" in policy_ids:
        return True
    field_ids = _source_contract_field_ids(contract)
    return bool(field_ids) and field_ids.issubset(policy_ids)


def _source_contract_files(contract_id: str, connector_id: str) -> list[str]:
    module_by_connector = {
        "eurostat.data": ("eurostat.py", "eurostat_contracts.py"),
        "sdmx.source": ("sdmx_source.py", "sdmx_contracts.py"),
        "ukons.datasets": ("ukons.py", "ukons_contracts.py"),
        "worldbank.wdi": ("world_bank.py", "world_bank_contracts.py"),
        "wvs.wave7": ("wvs.py", "wvs_contracts.py"),
    }
    source_module, contract_module = module_by_connector.get(
        connector_id, ("__init__.py", "__init__.py")
    )
    return [
        f"src/polisyos/fabric/connectors/sources/{source_module}",
        f"src/polisyos/fabric/connectors/sources/_contracts/{contract_module}",
        "schemas/snapshots/fabric/connector_contract_registry.json",
    ]


def _existing_paths(repo_root: Path, paths: Iterable[str]) -> list[str]:
    return [path for path in paths if _path_exists(repo_root / path)]


def _python_files(
    repo_root: Path,
    directory: str,
    *,
    reads: FileReadMeasurement,
) -> list[str]:
    root = repo_root / directory
    if not measured_is_dir(root):
        return []
    try:
        matches = sorted(root.glob("*.py"))
    except OSError as error:
        reads.record(
            root,
            "glob",
            status="unreadable",
            pattern="*.py",
            error=type(error).__name__,
        )
        raise
    selected = [path for path in matches if path.name != "__init__.py"]
    reads.record(
        root,
        "glob",
        status="read",
        pattern="*.py",
        matched_paths=[_rel(path, repo_root) for path in matches],
        excluded_paths=[_rel(path, repo_root) for path in matches if path.name == "__init__.py"],
        selected_paths=[_rel(path, repo_root) for path in selected],
    )
    return [_rel(path, repo_root) for path in selected]


def _python_files_recursive(
    repo_root: Path,
    directory: str,
    *,
    reads: FileReadMeasurement,
) -> list[str]:
    root = repo_root / directory
    if not measured_is_dir(root):
        return []
    try:
        matches = sorted(root.rglob("*.py"))
    except OSError as error:
        reads.record(
            root,
            "rglob",
            status="unreadable",
            pattern="**/*.py",
            error=type(error).__name__,
        )
        raise
    selected = [_rel(path, repo_root) for path in matches]
    reads.record(
        root,
        "rglob",
        status="read",
        pattern="**/*.py",
        matched_paths=selected,
        excluded_paths=[],
        selected_paths=selected,
    )
    return selected


def _has_token(path: Path, token: str) -> bool:
    return token in _read_text(path)


def _client_operation_token(operation_id: str) -> str:
    parts = operation_id.split("_")
    return "".join(
        part if index == 0 else part[:1].upper() + part[1:] for index, part in enumerate(parts)
    )


def _surface(
    *,
    surface_id: str,
    plane: str,
    status: str,
    priority: str,
    title: str,
    description: str,
    source_files: Iterable[str] = (),
    tests: Iterable[str] = (),
    docs: Iterable[str] = (),
    evidence: Mapping[str, Any] | None = None,
    follow_up: str | None = None,
    accepted_risk: Mapping[str, Any] | None = None,
    owner: str = OWNER,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": surface_id,
        "plane": plane,
        "status": status,
        "priority": priority,
        "severity": priority,
        "phase": PHASE,
        "owner": owner,
        "title": title,
        "description": description,
        "source_files": sorted(source_files),
        "tests": sorted(tests),
        "docs": sorted(docs),
        "evidence": dict(evidence or {}),
    }
    if status in {"partial", "missing", "blocked_by_research"}:
        row["follow_up"] = follow_up or FOLLOW_UP_PLACEHOLDER
    elif follow_up:
        row["follow_up"] = follow_up
    if status == "accepted_risk":
        row["accepted_risk"] = dict(accepted_risk or {})
    return row


def _status_if(condition: bool, *, partial_when_false: bool = False) -> str:
    if condition:
        return "implemented"
    return "partial" if partial_when_false else "missing"


def _status_counts(surfaces: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts = dict.fromkeys(STATUS_VALUES, 0)
    for surface in surfaces:
        status = str(surface.get("status", ""))
        if status in counts:
            counts[status] += 1
    return counts


def _plane_counts(surfaces: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts = dict.fromkeys(PLANES, 0)
    for surface in surfaces:
        plane = str(surface.get("plane", ""))
        if plane in counts:
            counts[plane] += 1
    return counts


def _input_receipt_digest(receipt: Mapping[str, Any]) -> str:
    canonical = json.dumps(receipt, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _input_receipt_summary(receipt: Mapping[str, Any]) -> str:
    inputs = receipt.get("inputs", [])
    input_rows = inputs if isinstance(inputs, list) else []
    return (
        f"sha256={_input_receipt_digest(receipt)}; explicit_operations={len(input_rows)}; "
        f"complete_verdict={str(receipt.get('complete_verdict', False)).lower()}"
    )


def _input_receipt_snapshot(
    reads: FileReadMeasurement,
    *,
    scope: str = "Manifest derivation records explicit filesystem reads, file/directory probes, "
    "and selected Python glob results.",
) -> dict[str, Any]:
    receipt = reads.snapshot(complete_verdict=False)
    receipt["scope"] = scope
    receipt["selector"] = (
        "Connector export inventory is bounded to literal names in "
        "src/polisyos/fabric/connectors/sources/__init__.py::__all__."
    )
    receipt["unresolved_by_construction"].extend(
        [
            "Runtime imports, plugin entry-point execution, Git/subprocess reads, and external "
            "services are not observed; the connector count is a static source declaration, "
            "not proof of installed or operational connectors.",
            "JSON, TOML, and Python AST readers consume only the structures and fields named "
            "by this inventory; unselected document semantics are not validated here.",
        ]
    )
    return receipt
