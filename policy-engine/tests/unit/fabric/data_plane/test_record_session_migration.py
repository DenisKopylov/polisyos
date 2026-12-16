"""Pure tests for the offline Fabric record-session converter."""

from __future__ import annotations

import base64
import copy
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.contracts.migration import MigrationStatus
from polisyos.fabric.data_plane.record_session_migration import (
    migrate_record_session_1_to_2,
    record_session_statuses,
)
from polisyos.fabric.data_plane.replay_store import RecordSession

ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "tests/_data/fabric/migrations/record_session_v1.json"
GOLDEN = ROOT / "tests/_golden/contract/migrations/record_session_v2.json"

_EXPECTED = ("stale", "partial", "contested", "revoked", "reissued", "superseded")


def _source() -> dict[str, Any]:
    return json.loads(SOURCE.read_bytes())


def _replace_response(data: dict[str, Any], raw: bytes) -> None:
    data["fixtures"][0]["body"] = base64.b64encode(raw).decode("ascii")


def test_v1_converter_matches_golden_and_proves_no_body_identity() -> None:
    source = _source()
    original = copy.deepcopy(source)
    response_before = base64.b64decode(source["fixtures"][0]["body"], validate=True)

    converted = migrate_record_session_1_to_2(source)

    assert isinstance(converted, RecordSession)
    assert converted.to_dict() == json.loads(GOLDEN.read_bytes())
    assert source == original
    fixture = converted.fixtures[0]
    assert fixture["request_body_kind"] == "none"
    assert fixture["request_body"] == ""
    assert base64.b64decode(fixture["body"], validate=True) == response_before
    assert fixture["body"] == source["fixtures"][0]["body"]
    fixture["headers"]["Content-Type"] = "text/plain"
    assert source == original


def test_statuses_come_from_body_with_distinct_stable_locations_for_v1_and_v2() -> None:
    source = _source()
    converted = migrate_record_session_1_to_2(source)

    v1_statuses = record_session_statuses(source)
    v2_statuses = record_session_statuses(converted.to_dict())

    assert v1_statuses == v2_statuses
    assert all(isinstance(item, MigrationStatus) for item in v1_statuses)
    assert tuple(item.status for item in v1_statuses) == _EXPECTED
    assert tuple(item.location for item in v1_statuses) == tuple(
        f"fixtures[0].body#/records/{index}/status" for index in range(6)
    )


def test_repeated_status_observations_are_not_deduplicated() -> None:
    source = _source()
    response = json.loads(base64.b64decode(source["fixtures"][0]["body"], validate=True))
    response["records"].append(copy.deepcopy(response["records"][0]))
    _replace_response(source, json.dumps(response, separators=(",", ":")).encode())

    statuses = record_session_statuses(source)

    assert tuple(item.status for item in statuses) == (*_EXPECTED, "stale")
    assert statuses[0].location == "fixtures[0].body#/records/0/status"
    assert statuses[-1].location == "fixtures[0].body#/records/6/status"


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (
            b'{"records":[{"record_id":"x","role":"evidence","observed_at":"2025-01-01T00:00:00Z","status":"stale","status":"partial"}]}',
            "duplicate_key",
        ),
        (
            b'{"records":[{"record_id":"x","role":"evidence","observed_at":"2025-01-01T00:00:00Z","status":"invented"}]}',
            "status_unknown",
        ),
    ],
)
def test_duplicate_keys_and_unknown_statuses_refuse_conversion(body: bytes, reason: str) -> None:
    source = _source()
    _replace_response(source, body)

    with pytest.raises(ValueError, match=reason):
        migrate_record_session_1_to_2(source)


def test_unknown_fixture_shape_and_unbound_request_refuse_conversion() -> None:
    unknown = _source()
    unknown["fixtures"][0]["url"] = unknown["fixtures"][0]["request_url"]
    with pytest.raises(ValueError, match="unknown_fields"):
        migrate_record_session_1_to_2(unknown)

    unbound = _source()
    unbound["fixtures"][0]["request_hash"] = "0" * 64
    with pytest.raises(ValueError, match="request_identity_invalid"):
        migrate_record_session_1_to_2(unbound)


def test_incomplete_timestamp_and_partial_v2_request_body_refuse_status_read() -> None:
    missing_time = _source()
    del missing_time["fixtures"][0]["captured_at"]
    with pytest.raises(ValueError, match="incomplete"):
        record_session_statuses(missing_time)

    partial_v2 = _source()
    partial_v2["fixtures"][0]["request_body_kind"] = "none"
    with pytest.raises(ValueError, match="request_body_incomplete"):
        record_session_statuses(partial_v2)


def test_offline_record_session_does_not_require_a_test_runner() -> None:
    script = """
import json,sys
from pathlib import Path
sys.path.insert(0,str(Path("src").resolve()))
sys.modules["pytest"] = None
from polisyos.fabric.data_plane.record_session_migration import migrate_record_session_1_to_2
session = migrate_record_session_1_to_2(json.loads(Path(sys.argv[1]).read_bytes()))
assert session.to_dict() == json.loads(Path(sys.argv[2]).read_bytes())
"""
    subprocess.run(
        [sys.executable, "-IB", "-c", script, str(SOURCE), str(GOLDEN)], cwd=ROOT, check=True
    )


def test_transport_and_nested_statuses_are_not_record_observations() -> None:
    source = _source()
    body = b'{"status":"ok","records":[{"record_id":"x","role":"evidence","observed_at":"2025-01-01T00:00:00Z","status":"partial","metadata":{"status":"active"}}]}'
    _replace_response(source, body)
    target = migrate_record_session_1_to_2(source)
    assert record_session_statuses(target.to_dict()) == (
        MigrationStatus(location="fixtures[0].body#/records/0/status", status="partial"),
    )
    assert base64.b64decode(target.fixtures[0]["body"]) == body


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (
            b'{"records":[{"record_id":"x","role":"evidence","observed_at":"2025-01-01T00:00:00Z","status":"stale"},{}]}',
            "status_missing",
        ),
        (
            b'{"records":[{"record_id":"x","role":"evidence","observed_at":"2025-01-01T00:00:00Z","status":null}]}',
            "status_invalid",
        ),
        (
            b'{"records":[{"record_id":"x","role":"evidence","observed_at":"2025-01-01T00:00:00Z"}]}',
            "status_missing",
        ),
    ],
)
def test_refuse_incomplete_record_statuses(body: bytes, reason: str) -> None:
    source = _source()
    _replace_response(source, body)
    with pytest.raises(ValueError, match=reason):
        migrate_record_session_1_to_2(source)


@pytest.mark.parametrize("value", ["active", "not_a_policy_status"])
def test_generic_api_row_does_not_become_an_evidence_observation(value: str) -> None:
    source = _source()
    _replace_response(source, json.dumps({"records": [{"status": value}]}).encode())
    assert record_session_statuses(source) == ()
    assert record_session_statuses(migrate_record_session_1_to_2(source).to_dict()) == ()


def test_require_complete_identity_across_all_observed_records() -> None:
    source = _source()
    payload = json.loads(base64.b64decode(source["fixtures"][0]["body"]))
    del payload["records"][3]["role"]
    _replace_response(source, json.dumps(payload).encode())
    with pytest.raises(ValueError, match="status_identity_missing"):
        migrate_record_session_1_to_2(source)
