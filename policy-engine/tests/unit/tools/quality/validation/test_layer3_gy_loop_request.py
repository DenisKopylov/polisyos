from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tools.quality.validation.check_layer3_gy_loop_artifacts import (
    CanonicalLoopRequest,
    _post_durable_loop_run,
)


class _RecordingClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Mapping[str, Any], Mapping[str, str]]] = []

    def post(
        self,
        path: str,
        *,
        json: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> object:
        self.calls.append((path, json, headers))
        return object()


def test_durable_loop_launch_binds_retries_to_the_exact_operation_body() -> None:
    request = CanonicalLoopRequest(
        fixture_id="ua_msme_credit_worldbank_measurement",
        catalog_mode="slice0_fixture",
    )
    body: dict[str, Any] = {
        "data_source": {
            "data_snapshot_ref": {
                "artifact_id": "sha256:" + "a" * 64,
                "kind": "data.snapshot",
                "media_type": "application/json",
                "manifest_profile_sha256": "sha256:" + "b" * 64,
            }
        },
        "params": {"slice0_fixture_id": request.fixture_id},
    }

    first_client = _RecordingClient()
    _post_durable_loop_run(first_client, request, body)
    retry_client = _RecordingClient()
    _post_durable_loop_run(retry_client, request, body)

    first_path, first_body, first_headers = first_client.calls[0]
    retry_path, retry_body, retry_headers = retry_client.calls[0]
    assert first_path == retry_path == "/api/v1/control/runs"
    assert first_body == retry_body == body
    assert first_headers["X-Request-ID"] == request.http_request_id()
    assert retry_headers["X-Request-ID"] == first_headers["X-Request-ID"]
    assert first_headers["Idempotency-Key"] == retry_headers["Idempotency-Key"]
    assert first_headers["Idempotency-Key"].startswith("gy-loop-")
    assert len(first_headers["Idempotency-Key"]) <= 128

    changed_body = {**body, "params": {"slice0_fixture_id": "different-operation"}}
    changed_client = _RecordingClient()
    _post_durable_loop_run(changed_client, request, changed_body)
    changed_key = changed_client.calls[0][2]["Idempotency-Key"]
    assert changed_key != first_headers["Idempotency-Key"]

    other = CanonicalLoopRequest(fixture_id=request.fixture_id, catalog_mode="production")
    other_client = _RecordingClient()
    _post_durable_loop_run(other_client, other, body)
    assert other_client.calls[0][2]["Idempotency-Key"] != first_headers["Idempotency-Key"]
