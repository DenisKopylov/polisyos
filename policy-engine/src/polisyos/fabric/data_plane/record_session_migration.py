"""Deterministic offline migration for captured Fabric record sessions."""

from __future__ import annotations

import base64
import binascii
import copy
import json
from datetime import datetime
from typing import Any, Literal

from polisyos.core.contracts.migration import MigrationStatus
from polisyos.fabric.data_plane.replay_store import RecordSession

_SESSION_KEYS = frozenset({"session_id", "recorded_at", "connector_datasets", "fixtures"})
_FIXTURE_V1_KEYS = frozenset(
    {
        "status_code",
        "headers",
        "body",
        "captured_at",
        "request_url",
        "request_method",
        "request_hash",
        "connector_id",
        "dataset_id",
    }
)
_FIXTURE_V2_KEYS = _FIXTURE_V1_KEYS | {"request_body_kind", "request_body"}


class _DuplicateJSONKeyError(ValueError):
    """Identify a repeated property in a captured JSON response."""


class _InvalidJSONConstantError(ValueError):
    """Reject non-standard constants accepted by the standard JSON decoder."""


def _require_nonempty_text(value: object, field: str) -> str:
    """Return a nonempty string without normalizing the captured value."""
    if type(value) is not str or not value.strip():
        raise ValueError(f"record_session_{field}_invalid")
    return value


def _require_aware_timestamp(value: object, field: str) -> str:
    """Validate an ISO timestamp with an explicit offset and retain its source spelling."""
    if type(value) is not str or not value.strip():
        raise ValueError(f"record_session_{field}_invalid")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"record_session_{field}_invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"record_session_{field}_must_be_aware")
    return value


def _fixture_version(fixture: object) -> Literal["1.0", "2.0"]:
    """Recognize only the evidenced v1 and v2 fixture field sets."""
    if type(fixture) is not dict:
        raise ValueError("record_session_fixture_invalid")
    keys = set(fixture)
    if keys - _FIXTURE_V2_KEYS:
        raise ValueError("record_session_fixture_unknown_fields")
    missing_base = _FIXTURE_V1_KEYS - keys
    if missing_base:
        raise ValueError("record_session_fixture_incomplete")
    has_kind = "request_body_kind" in keys
    has_body = "request_body" in keys
    if has_kind != has_body:
        raise ValueError("record_session_fixture_request_body_incomplete")
    return "2.0" if has_kind else "1.0"


def _decode_base64(value: object) -> bytes:
    """Decode an exact captured base64 string without discarding invalid characters."""
    if type(value) is not str:
        raise ValueError("record_session_response_body_invalid")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("record_session_response_body_invalid") from exc


def _validate_fixture_fields(fixture: dict[str, Any], version: str) -> None:
    """Validate the captured fixture shape and every field used by offline replay."""
    if version == "1.0" and set(fixture) != _FIXTURE_V1_KEYS:
        raise ValueError("record_session_fixture_v1_shape_mismatch")
    if version == "2.0" and set(fixture) != _FIXTURE_V2_KEYS:
        raise ValueError("record_session_fixture_v2_shape_mismatch")

    status_code = fixture["status_code"]
    if type(status_code) is not int or not 100 <= status_code <= 599:
        raise ValueError("record_session_http_status_invalid")

    headers = fixture["headers"]
    if type(headers) is not dict or any(
        type(name) is not str or type(value) is not str for name, value in headers.items()
    ):
        raise ValueError("record_session_headers_invalid")

    _decode_base64(fixture["body"])
    _require_aware_timestamp(fixture["captured_at"], "captured_at")
    _require_nonempty_text(fixture["request_url"], "request_url")
    _require_nonempty_text(fixture["request_method"], "request_method")
    _require_nonempty_text(fixture["request_hash"], "request_hash")
    _require_nonempty_text(fixture["connector_id"], "connector_id")
    _require_nonempty_text(fixture["dataset_id"], "dataset_id")

    if version == "2.0":
        body_kind = fixture["request_body_kind"]
        if type(body_kind) is not str or body_kind not in {"none", "json", "data"}:
            raise ValueError("record_session_request_body_kind_invalid")
        if type(fixture["request_body"]) is not str:
            raise ValueError("record_session_request_body_invalid")
        try:
            base64.b64decode(fixture["request_body"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("record_session_request_body_invalid") from exc


def _upgrade_no_body_request(fixture: dict[str, Any]) -> dict[str, Any]:
    """Bind a v1 capture to explicit empty request bytes, only on the offline path."""
    return {**copy.deepcopy(fixture), "request_body_kind": "none", "request_body": ""}


def _validate_session(
    data: dict[str, Any], *, expected_version: Literal["1.0", "2.0"] | None
) -> list[dict[str, Any]]:
    """Validate a JSON-decoded v1 or v2 session without dropping unknown fields."""
    if type(data) is not dict:
        raise ValueError("record_session_payload_invalid")
    keys = set(data)
    if keys != _SESSION_KEYS:
        if keys - _SESSION_KEYS:
            raise ValueError("record_session_unknown_fields")
        raise ValueError("record_session_incomplete")

    _require_nonempty_text(data["session_id"], "session_id")
    _require_aware_timestamp(data["recorded_at"], "recorded_at")

    declared: set[tuple[str, str]] = set()
    connector_datasets = data["connector_datasets"]
    if type(connector_datasets) is not list:
        raise ValueError("record_session_connector_datasets_invalid")
    for entry in connector_datasets:
        if type(entry) is not dict or set(entry) != {"connector_id", "dataset_id"}:
            raise ValueError("record_session_connector_dataset_shape_invalid")
        connector_id = _require_nonempty_text(entry["connector_id"], "connector_id")
        dataset_id = _require_nonempty_text(entry["dataset_id"], "dataset_id")
        namespace = (connector_id, dataset_id)
        if namespace in declared:
            raise ValueError("record_session_connector_dataset_duplicate")
        declared.add(namespace)

    fixtures = data["fixtures"]
    if type(fixtures) is not list:
        raise ValueError("record_session_fixtures_invalid")

    from polisyos.fabric.connectors.testing.simulator import SimulatorFixture

    versions: set[str] = set()
    request_hashes: set[str] = set()
    for fixture in fixtures:
        version = _fixture_version(fixture)
        versions.add(version)
        if len(versions) > 1:
            raise ValueError("record_session_mixed_fixture_versions")
        if expected_version is not None and version != expected_version:
            raise ValueError("record_session_schema_version_mismatch")
        _validate_fixture_fields(fixture, version)

        namespace = (fixture["connector_id"], fixture["dataset_id"])
        if declared and namespace not in declared:
            raise ValueError("record_session_fixture_namespace_undeclared")
        # A refusal can still attest the captured response. Only conversion
        # can establish that a legacy capture really had no request body.
        if version == "1.0" and expected_version is None:
            continue
        try:
            current = _upgrade_no_body_request(fixture) if version == "1.0" else fixture
            identity = SimulatorFixture.from_dict(current).request_hash
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("record_session_request_identity_invalid") from exc
        if identity in request_hashes:
            raise ValueError("record_session_request_hash_ambiguous")
        request_hashes.add(identity)

    return fixtures


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build an object while refusing repeated JSON property names."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJSONKeyError
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    """Reject NaN and Infinity, which are not JSON values."""
    raise _InvalidJSONConstantError(value)


def _declares_json(headers: dict[str, str]) -> bool:
    """Return whether the unique Content-Type header declares a JSON media type."""
    content_types = [value for name, value in headers.items() if name.casefold() == "content-type"]
    if len(content_types) > 1:
        raise ValueError("record_session_content_type_ambiguous")
    if not content_types:
        return False
    media_type = content_types[0].split(";", 1)[0].strip().casefold()
    return media_type == "application/json" or media_type.endswith("+json")


def _parse_response_json(body: bytes, *, declared_json: bool) -> object:
    """Parse a captured JSON body strictly, or ignore an untyped non-JSON response."""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        if declared_json:
            raise ValueError("record_session_response_json_invalid") from exc
        return None
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except _DuplicateJSONKeyError as exc:
        raise ValueError("record_session_response_json_duplicate_key") from exc
    except (json.JSONDecodeError, _InvalidJSONConstantError, RecursionError) as exc:
        if declared_json:
            raise ValueError("record_session_response_json_invalid") from exc
        return None


def record_session_statuses(data: dict[str, Any]) -> tuple[MigrationStatus, ...]:
    """Read status observations from the record envelope of a captured response.

    Rule request-identity/1 projects /records/{index}/status only for rows
    identified by record_id, role and observed_at. HTTP codes,
    transport envelopes and arbitrary nested objects remain opaque source data.
    A status-bearing row set must be complete. Every occurrence retains its
    fixture index and JSON Pointer and carries no authority of its own.

    Args:
        data: JSON-decoded record-session payload in the evidenced v1 or v2 shape.

    Returns:
        The source statuses in fixture order and stable response-body traversal order.

    Raises:
        ValueError: If the session is incomplete, the capture is ambiguous, or a
            response contains duplicate JSON keys or an unknown semantic status.
    """
    return _captured_statuses(_validate_session(data, expected_version=None))


def _captured_statuses(fixtures: list[dict[str, Any]]) -> tuple[MigrationStatus, ...]:
    statuses: list[MigrationStatus] = []
    for fixture_index, fixture in enumerate(fixtures):
        response = _decode_base64(fixture["body"])
        declared_json = _declares_json(fixture["headers"])
        payload = _parse_response_json(response, declared_json=declared_json)
        if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
            continue
        rows = payload["records"]
        identity = {"record_id", "role", "observed_at"}
        if not any(isinstance(row, dict) and identity <= row.keys() for row in rows):
            continue
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or "status" not in row:
                raise ValueError("record_session_status_missing")
            if not identity <= row.keys():
                raise ValueError("record_session_status_identity_missing")
            _require_nonempty_text(row["record_id"], "record_id")
            _require_nonempty_text(row["role"], "role")
            _require_aware_timestamp(row["observed_at"], "observed_at")
            value = row["status"]
            if type(value) is not str:
                raise ValueError("record_session_status_invalid")
            location = f"fixtures[{fixture_index}].body#/records/{index}/status"
            try:
                statuses.append(MigrationStatus(location=location, status=value))
            except ValueError as exc:
                raise ValueError("record_session_status_unknown") from exc

    return tuple(statuses)


def migrate_record_session_1_to_2(data: dict[str, Any]) -> RecordSession:
    """Upgrade a complete v1 record session to request-bound v2 without changing captures.

    The only v1-to-v2 addition is an explicit empty request body for a request
    whose original hash independently recomputes as no-body. Response bytes,
    headers, namespace, request identity, and timestamp strings are preserved.

    Args:
        data: JSON-decoded v1 record-session payload.

    Returns:
        A v2 RecordSession with every fixture bound to the same no-body request.

    Raises:
        ValueError: If the payload is incomplete, mixed, unknown, ambiguous, or any
            request cannot be reconstructed losslessly.
    """
    fixtures = _validate_session(data, expected_version="1.0")
    _captured_statuses(fixtures)

    from polisyos.fabric.connectors.testing.simulator import SimulatorFixture

    upgraded: list[dict[str, Any]] = []
    for fixture_data in fixtures:
        source_body = _decode_base64(fixture_data["body"])
        source_identity = fixture_data["request_hash"]
        upgraded_data = _upgrade_no_body_request(fixture_data)
        try:
            target_identity = SimulatorFixture.from_dict(upgraded_data).request_hash
        except ValueError as exc:
            raise ValueError("record_session_request_identity_invalid") from exc
        target_body = _decode_base64(upgraded_data["body"])
        if (
            source_identity != target_identity
            or source_body != target_body
            or fixture_data["body"] != upgraded_data["body"]
        ):
            raise ValueError("record_session_capture_identity_changed")
        upgraded.append(upgraded_data)

    return RecordSession(
        session_id=data["session_id"],
        fixtures=upgraded,
        connector_datasets=[dict(entry) for entry in data["connector_datasets"]],
        recorded_at=data["recorded_at"],
    )


__all__ = ["migrate_record_session_1_to_2", "record_session_statuses"]
