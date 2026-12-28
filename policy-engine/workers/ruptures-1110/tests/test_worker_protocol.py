"""Protocol validation for the isolated ruptures worker."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

WORKER_PATH = Path(__file__).resolve().parents[1] / "worker.py"
SPEC = importlib.util.spec_from_file_location("ruptures_worker_protocol_test", WORKER_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("worker module could not be loaded")
worker = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = worker
SPEC.loader.exec_module(worker)


def profile_json(
    max_rows: int = 100_000,
    rbf_max_rows: int = 2_500,
    max_working_set_bytes: int = 256 * 1024 * 1024,
) -> str:
    """Build a child profile independently using the published v2 identity fields."""
    value: dict[str, object] = {
        "schema": "polisyos.ruptures.resource-profile.v2",
        "estimate_schema": "ruptures.memory-estimate.v1",
        "max_rows": max_rows,
        "rbf_max_rows": rbf_max_rows,
        "max_working_set_bytes": max_working_set_bytes,
        "max_request_bytes": 8 * 1024 * 1024,
        "max_response_bytes": 8 * 1024 * 1024,
        "max_runtime_ms": 60_000,
        "partition_strategy": "whole_input_only",
    }
    profile_id = (
        "ruptures-1110.resource.v2."
        + hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    return json.dumps({**value, "profile_id": profile_id}, sort_keys=True, separators=(",", ":"))


@pytest.fixture(autouse=True)
def _trusted_default_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(worker.RESOURCE_PROFILE_ENV, profile_json())


def request(**overrides: object) -> dict[str, Any]:
    """Create a valid small PELT request for mutation-based protocol tests."""
    value: dict[str, Any] = {
        "schema": "polisyos.ruptures.request.v1",
        "operation": "pelt",
        "signal": [0.0, 0.0, 4.0, 4.0],
        "model": "l2",
        "min_size": 2,
        "penalty": 1.0,
        "breaks": 0,
    }
    value.update(overrides)
    return value


def test_accepts_pelt_and_binseg_protocol_values() -> None:
    pelt = worker.validate_request(request())
    assert pelt["operation"] == "pelt"
    assert pelt["penalty"] == 1.0

    binseg = worker.validate_request(request(operation="binseg", breaks=1))
    assert binseg["operation"] == "binseg"
    assert binseg["breaks"] == 1


def test_probe_accepts_only_its_fixed_parameters() -> None:
    probe = worker.validate_request(
        request(operation="probe", signal=[], model="l2", min_size=2, penalty=1.0, breaks=0)
    )
    assert probe["operation"] == "probe"
    with pytest.raises(worker.WorkerError):
        worker.validate_request(request(operation="probe", signal=[0.0]))


def test_rejects_duplicate_keys_and_trailing_json() -> None:
    with pytest.raises(worker.WorkerError):
        worker.decode_request(b'{"schema":"first","schema":"second"}')
    valid = json.dumps(request(), separators=(",", ":")).encode()
    with pytest.raises(worker.WorkerError):
        worker.decode_request(valid + b" {}")


def test_rejects_unknown_fields_and_operations() -> None:
    with pytest.raises(worker.WorkerError):
        worker.validate_request(request(extra="no"))
    with pytest.raises(worker.WorkerError):
        worker.validate_request(request(operation="other"))
    with pytest.raises(worker.WorkerError):
        worker.validate_request(request(operation=[]))


def test_rejects_nonfinite_and_coerced_values() -> None:
    with pytest.raises(worker.WorkerError):
        worker.decode_request(b'{"value":NaN}')
    with pytest.raises(worker.WorkerError):
        worker.validate_request(request(signal=[float("inf")]))
    with pytest.raises(worker.WorkerError):
        worker.validate_request(request(signal=[True]))
    with pytest.raises(worker.WorkerError):
        worker.validate_request(request(min_size=True))


def test_rejects_unused_operation_controls() -> None:
    with pytest.raises(worker.WorkerError):
        worker.validate_request(request(operation="pelt", breaks=1))
    with pytest.raises(worker.WorkerError):
        worker.validate_request(request(operation="binseg", penalty=2.0))


def test_rejects_oversize_requests_and_signals() -> None:
    with pytest.raises(worker.WorkerError):
        worker.decode_request(b" " * (worker.MAX_BYTES + 1))
    with pytest.raises(worker.WorkerError):
        worker.validate_request(request(signal=[0.0] * (100_000 + 1)))


def test_operator_profile_changes_worker_row_bound_without_payload_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signal = [0.0] * 100_001
    with pytest.raises(worker.WorkerError, match="at most 100000"):
        worker.validate_request(request(signal=signal))

    monkeypatch.setenv(
        worker.RESOURCE_PROFILE_ENV,
        profile_json(max_rows=100_003, rbf_max_rows=3_200, max_working_set_bytes=384 * 1024 * 1024),
    )
    validated = worker.validate_request(request(signal=signal))
    assert validated["max_rows"] == 100_003
    assert validated["resource_profile"]["max_rows"] == 100_003
    assert validated["resource_profile"]["rbf_max_rows"] == 3_200

    rbf = worker.validate_request(request(signal=[0.0] * 3_200, model="rbf"))
    assert rbf["max_rows"] == 3_200
    with pytest.raises(worker.WorkerError, match="at most 3200"):
        worker.validate_request(request(signal=[0.0] * 3_201, model="rbf"))


def test_worker_rejects_missing_or_malformed_operator_resource_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(worker.RESOURCE_PROFILE_ENV, raising=False)
    with pytest.raises(worker.WorkerError, match="was not provided"):
        worker.validate_request(request())

    valid = json.loads(profile_json())
    malformed: list[dict[str, object]] = []
    bool_capacity = valid.copy()
    bool_capacity["max_rows"] = True
    malformed.append(bool_capacity)
    inconsistent_rbf = valid.copy()
    inconsistent_rbf["rbf_max_rows"] = 100_001
    malformed.append(inconsistent_rbf)
    insufficient_memory = valid.copy()
    insufficient_memory["max_working_set_bytes"] = 128 * 1024 * 1024
    malformed.append(insufficient_memory)
    wrong_byte_budget = valid.copy()
    wrong_byte_budget["max_request_bytes"] = worker.MAX_BYTES + 1
    malformed.append(wrong_byte_budget)
    wrong_response_budget = valid.copy()
    wrong_response_budget["max_response_bytes"] = worker.MAX_BYTES + 1
    malformed.append(wrong_response_budget)
    wrong_deadline = valid.copy()
    wrong_deadline["max_runtime_ms"] = worker.MAX_RUNTIME_MS + 1
    malformed.append(wrong_deadline)
    wrong_identity = valid.copy()
    wrong_identity["profile_id"] = "ruptures-1110.resource.v2.wrong"
    malformed.append(wrong_identity)
    unknown_field = valid.copy()
    unknown_field["operator_note"] = "task data cannot add controls"
    malformed.append(unknown_field)

    for value in malformed:
        monkeypatch.setenv(worker.RESOURCE_PROFILE_ENV, json.dumps(value))
        with pytest.raises(worker.WorkerError):
            worker.validate_request(request())

    duplicate = profile_json().replace('"max_rows":100000,', '"max_rows":100000,"max_rows":100000,')
    monkeypatch.setenv(worker.RESOURCE_PROFILE_ENV, duplicate)
    with pytest.raises(worker.WorkerError, match="duplicate JSON keys"):
        worker.validate_request(request())


def test_rbf_uses_the_negotiated_quadratic_row_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    rbf = worker.validate_request(request(signal=[0.0] * 2_500, model="rbf"))
    assert rbf["max_rows"] == 2_500
    with pytest.raises(worker.WorkerError, match="at most 2500"):
        worker.validate_request(request(signal=[0.0] * 2_501, model="rbf"))

    monkeypatch.setenv(
        worker.RESOURCE_PROFILE_ENV,
        profile_json(max_rows=100_003, rbf_max_rows=3_200, max_working_set_bytes=384 * 1024 * 1024),
    )
    rbf = worker.validate_request(request(signal=[0.0] * 3_200, model="rbf"))
    assert rbf["max_rows"] == 3_200


def test_excludes_only_terminal_endpoint() -> None:
    assert worker._breakpoints([3, 8], 8) == [3]
    with pytest.raises(worker.WorkerError):
        worker._breakpoints([3], 8)
    with pytest.raises(worker.WorkerError):
        worker._breakpoints([3, 3, 8], 8)
