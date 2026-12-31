"""Bound whole-response bootstrap admission without dropping fitted draws."""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest

from polisyos.foundry.methods.catalog.causal import _dowhy_worker as bridge


def _request(rows: int, refits: int) -> dict[str, Any]:
    identifiers = [f"sha256:{'f' * 64}:{index}" for index in range(rows)]
    return {
        "operation": "gcm_fit",
        "source": {"content_sha256": "f" * 64},
        "basis": {
            "columns": ["X", "Y"],
            "row_ids": identifiers,
            "rows": [[1.0, 2.0]] * rows,
        },
        "graph": {"payload": {"nodes": ["X", "Y"], "edges": [["X", "Y"]]}},
        "parameters": {"bootstrap_indices": [[rows - 1] * rows] * refits},
    }


def _preflight(request: dict[str, Any]) -> int:
    raw_bytes = len(bridge._json_bytes(request))
    response, peak, rows, columns = bridge._resource_estimates(request, raw_bytes)
    return bridge._worker_process.preflight_worker_invocation(
        profile=bridge._RESOURCE_PROFILE,
        operation="gcm_fit",
        request_bytes=raw_bytes,
        response_bytes_estimate=response,
        runtime_ms=1000,
        rows=rows,
        columns=columns,
        estimated_peak_bytes=peak,
        observed_capacity=(2 * peak, "test_available"),
    ).response_bytes_estimate


def test_full_80_refits_fit_but_a_larger_wire_response_is_refused() -> None:
    assert _preflight(_request(800, 80)) <= bridge._RESOURCE_PROFILE.max_response_bytes
    with pytest.raises(bridge._worker_process.WorkerCapacityUnavailableError, match="response"):
        _preflight(_request(800, 81))


def test_layout_counts_escaped_identifiers_and_longest_finite_samples() -> None:
    request = _request(12, 80)
    ids = request["basis"]["row_ids"]
    ids[-1] = 'рядок"\\' * 50
    largest = -sys.float_info.max
    numbers = [largest] * len(ids)
    model = {
        "mechanisms": {
            "X": {"parents": [], "family": "empirical", "observed_samples": numbers},
            "Y": {
                "parents": ["X"],
                "family": "linear_additive_noise",
                "intercept": largest,
                "coefficients": {"X": largest},
                "residual_samples": numbers,
                "noise_std": largest,
            },
        },
        "fit_function": "dowhy.gcm.fit",
        "row_ids": [ids[-1]] * len(ids),
    }
    data = {"result": {**model, "row_ids": ids, "bootstrap_models": [model] * 80}}
    actual = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    assert bridge._gcm_response_layout_bytes(request) >= len(actual)


def test_previous_admissible_receipt_keeps_the_same_estimate() -> None:
    request = _request(400, 80)
    legacy = 65536 + 81 * (
        3 * len(bridge._json_bytes(request["graph"]["payload"]))
        + len(bridge._json_bytes(request["basis"]["row_ids"]))
        + 400 * 2 * 32
    )
    assert _preflight(request) == legacy
