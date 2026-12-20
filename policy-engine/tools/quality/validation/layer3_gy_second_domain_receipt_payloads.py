"""Wire projections and canonical payload helpers for N10A receipts."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from polisyos.pdc import gy_content_hash


def _n7_owner_response_hash(response: Mapping[str, Any]) -> str:
    """Recompute N7's raw-owner-response hash without trusting the receipt field."""

    encoded = json.dumps(dict(response), sort_keys=True, separators=(",", ":"), default=str).encode(
        "utf-8"
    )
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _n7_owner_evidence_projection(receipt_payload: Mapping[str, Any]) -> dict[str, Any]:
    """Project an N7 receipt into content-bound owner facts without run timing."""

    projection = copy.deepcopy(_json_value(dict(receipt_payload)))
    projection.pop("content_hash", None)
    projection.pop("generated_at", None)
    planner_report = _mapping(projection.get("planner_report"))
    planner_report.pop("generated_at", None)
    projection["planner_report"] = planner_report
    owner_artifacts = _list_of_mappings(projection.get("owner_artifacts"))
    for artifact in owner_artifacts:
        capture_provenance = _mapping(artifact.get("capture_provenance"))
        capture_provenance.pop("captured_at", None)
        artifact["capture_provenance"] = capture_provenance
    projection["owner_artifacts"] = owner_artifacts
    return projection


def _n7_owner_evidence_hash(receipt_payload: Mapping[str, Any]) -> str:
    """Hash the time-free N7 owner-evidence projection used by the pack."""

    return _hash(_n7_owner_evidence_projection(receipt_payload))


def _n7_content_time_paths(value: Mapping[str, Any]) -> list[str]:
    """Return known N7 operational receipt paths that leaked into content evidence."""

    paths: list[str] = []
    if "generated_at" in value:
        paths.append("generated_at")
    planner_report = _mapping(value.get("planner_report"))
    if "generated_at" in planner_report:
        paths.append("planner_report.generated_at")
    for index, artifact in enumerate(_list_of_mappings(value.get("owner_artifacts"))):
        capture_provenance = _mapping(artifact.get("capture_provenance"))
        if "captured_at" in capture_provenance:
            paths.append(f"owner_artifacts[{index}].capture_provenance.captured_at")
    return paths


def _n7_operational_metadata(receipt_payload: Mapping[str, Any]) -> dict[str, Any]:
    """Retain only N7 timing fields, never a second unhashed receipt copy."""

    artifacts = _list_of_mappings(receipt_payload.get("owner_artifacts"))
    return {
        "receipt_generated_at": receipt_payload.get("generated_at"),
        "planner_report_generated_at": _mapping(receipt_payload.get("planner_report")).get(
            "generated_at"
        ),
        "owner_capture_times": [
            _mapping(artifact.get("capture_provenance")).get("captured_at")
            for artifact in artifacts
        ],
    }


def _reconstruct_n7_receipt_payload(
    receipt_content: Mapping[str, Any], operational: Mapping[str, Any]
) -> dict[str, Any]:
    """Rejoin static owner evidence and run timing for transient engine validation."""

    payload = copy.deepcopy(_json_value(dict(receipt_content)))
    generated_at = operational.get("receipt_generated_at")
    planner_generated_at = operational.get("planner_report_generated_at")
    capture_times = operational.get("owner_capture_times")
    if not generated_at or not planner_generated_at or not isinstance(capture_times, list):
        raise ValueError("n7_operational_capture_metadata_missing")
    artifacts = _list_of_mappings(payload.get("owner_artifacts"))
    if len(capture_times) != len(artifacts) or any(not value for value in capture_times):
        raise ValueError("n7_operational_capture_metadata_missing")
    payload["generated_at"] = generated_at
    planner_report = _mapping(payload.get("planner_report"))
    planner_report["generated_at"] = planner_generated_at
    payload["planner_report"] = planner_report
    for artifact, captured_at in zip(artifacts, capture_times, strict=True):
        capture_provenance = _mapping(artifact.get("capture_provenance"))
        capture_provenance["captured_at"] = captured_at
        artifact["capture_provenance"] = capture_provenance
    payload["owner_artifacts"] = artifacts
    payload.pop("content_hash", None)
    return payload


def _n7_pack_entry_rejection_reason(owner_artifacts: Sequence[Mapping[str, Any]]) -> str:
    """Derive why a real N7 receipt still cannot become a pack registration."""

    registrations = [
        registration
        for artifact in owner_artifacts
        for registration in _list_of_mappings(
            _mapping(artifact.get("payload")).get("acquired_substrate_registrations")
        )
    ]
    if not registrations:
        return "n7_owner_response_has_no_owner_derived_registration"
    if any(str(item.get("source_id", "")).startswith("fabric.") for item in registrations):
        return "n7_registration_projection_not_owner_measure_derived"
    return "n7_registration_owner_measure_rederivation_unproven"


def _hash(value: Any) -> str:
    return gy_content_hash(_json_value(value))


def _canonical_json(value: Any) -> str:
    return json.dumps(_json_value(value), indent=2, sort_keys=True, ensure_ascii=True)


def _json_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): _json_value(value) for key, value in row.items()}


def _json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_value(item) for item in value]
    if isinstance(value, Decimal):
        return float(value)
    if hasattr(value, "item") and not isinstance(value, str):
        try:
            return _json_value(value.item())
        except (AttributeError, ValueError):
            pass
    return value


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _list_of_mappings(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _list_of_strings(value: Any) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    return [str(item) for item in value]
