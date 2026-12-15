"""Protocol validation for the isolated ruptures worker."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

WORKER_PATH = Path(__file__).resolve().parents[1] / "worker.py"
SPEC = importlib.util.spec_from_file_location("ruptures_worker_protocol_test", WORKER_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("worker module could not be loaded")
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)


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
        worker.validate_request(request(signal=[0.0] * (worker.MAX_SIGNAL_POINTS + 1)))


def test_excludes_only_terminal_endpoint() -> None:
    assert worker._breakpoints([3, 8], 8) == [3]
    with pytest.raises(worker.WorkerError):
        worker._breakpoints([3], 8)
    with pytest.raises(worker.WorkerError):
        worker._breakpoints([3, 3, 8], 8)
