from __future__ import annotations

import json
import time

import pytest

try:  # pragma: no cover - optional dependency guard
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
except ModuleNotFoundError:  # pragma: no cover
    FastAPI = None  # type: ignore[assignment]
    TestClient = None  # type: ignore[assignment]

from polisyos_tests_runtime_http_conftest import build_runtime_api_env

from polisyos.runtime.http import authz_middleware
from polisyos.runtime.http.errors import RuntimeDependencyTimeoutError
from polisyos.runtime.http.mutation_policy import (
    MutationProtectionMiddleware,
    RuntimeIdempotencyStore,
    RuntimeMutationAuditTrail,
    RuntimeRateLimiter,
)
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog


def _launch_payload(env: dict[str, object]) -> dict[str, object]:
    return {
        "data_source": {"data_snapshot_ref": env["root_artifact_id"]},
    }


def test_control_run_launch_replays_idempotent_post(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT", "10")
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
    )
    client = env["client"]
    headers = {"X-Idempotency-Key": "run-launch-idem-001"}

    first = client.post("/api/v1/control/runs", json=_launch_payload(env), headers=headers)
    second = client.post("/api/v1/control/runs", json=_launch_payload(env), headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.headers["X-Idempotent-Replay"] == "true"
    assert second.json()["run_id"] == first.json()["run_id"]
    assert second.json()["job_id"] == first.json()["job_id"]


def test_control_run_launch_replays_standard_route_intent(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT", "10")
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
    )
    client = env["client"]
    headers = {"Idempotency-Key": "run-launch-standard-intent-001"}
    payload = _launch_payload(env)

    first = client.post("/api/v1/control/runs", json=payload, headers=headers)
    replay = client.post("/api/v1/control/runs", json=payload, headers=headers)

    assert first.status_code == replay.status_code == 200
    assert replay.headers.get("X-Idempotent-Replay") == "true"
    assert replay.json()["run_id"] == first.json()["run_id"]
    assert replay.json()["job_id"] == first.json()["job_id"]


def test_control_run_launch_rate_limits_per_tenant(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT", "1")
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_WINDOW_SECONDS", "60")
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
    )
    client = env["client"]

    payload = _launch_payload(env)
    first = client.post(
        "/api/v1/control/runs",
        json=payload,
        headers={"Idempotency-Key": "run-launch-rate-001"},
    )
    second = client.post(
        "/api/v1/control/runs",
        json=payload,
        headers={"Idempotency-Key": "run-launch-rate-002"},
    )

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["code"] == "rate_limit_exceeded"


def test_control_mutations_append_audit_trail(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT", "10")
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
    )
    client = env["client"]

    response = client.post(
        "/api/v1/control/runs",
        json=_launch_payload(env),
        headers={"X-Idempotency-Key": "audit-run-launch-001"},
    )

    assert response.status_code == 200
    audit_path = env["cas_root"] / "runtime" / "audit" / "mutations.jsonl"
    lines = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    matching = [line for line in lines if line["endpoint"] == "/api/v1/control/runs"]

    assert matching
    assert matching[-1]["tenant_id"] == env["tenant_a"]
    assert matching[-1]["actor"] == "fixture-analyst"
    assert matching[-1]["outcome"] == "success"
    assert matching[-1]["resource_ids"]


def test_feedback_evaluate_mutation_is_audited(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT", "10")
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
    )
    client = env["client"]

    response = client.post(
        f"/api/v1/control/runs/{env['core_run_id']}/feedback/evaluate",
        headers={"X-Idempotency-Key": "audit-feedback-evaluate-001"},
    )

    assert response.status_code == 200
    audit_path = env["cas_root"] / "runtime" / "audit" / "mutations.jsonl"
    lines = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    matching = [
        line
        for line in lines
        if line["endpoint"] == f"/api/v1/control/runs/{env['core_run_id']}/feedback/evaluate"
    ]

    assert matching
    assert matching[-1]["outcome"] == "success"
    assert env["core_run_id"] in matching[-1]["resource_ids"]


def test_control_store_timeout_opens_circuit_and_returns_503_or_504(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT", "10")
    monkeypatch.setenv("POLISYOS_RUNTIME_CONTROL_STORE_TIMEOUT_SECONDS", "0.05")
    monkeypatch.setenv("POLISYOS_RUNTIME_CONTROL_STORE_BREAKER_FAILURE_THRESHOLD", "1")
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
    )
    client = env["client"]
    app = env["app"]

    launch = client.post(
        "/api/v1/control/runs",
        json=_launch_payload(env),
        headers={"Idempotency-Key": "control-store-timeout-launch"},
    )
    assert launch.status_code == 200
    job_id = launch.json()["job_id"]

    store_target = app.state._control_service._control_store._target
    original_get_job = store_target.get_job

    def _slow_get_job(job_id_value: str):
        time.sleep(0.2)
        return original_get_job(job_id_value)

    monkeypatch.setattr(store_target, "get_job", _slow_get_job)

    first = client.get(f"/api/v1/control/jobs/{job_id}")
    second = client.get(f"/api/v1/control/jobs/{job_id}")

    assert first.status_code in {503, 504}
    assert first.json()["code"] in {
        "control_plane_store_timeout",
        "control_plane_store_unavailable",
    }
    assert second.status_code == 503
    assert second.json()["code"] == "control_plane_store_unavailable"


def test_job_binding_timeout_matches_route_and_stops_job_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
    )
    client = env["client"]
    launch = client.post(
        "/api/v1/control/runs",
        json=_launch_payload(env),
        headers={"Idempotency-Key": "job-binding-timeout-launch"},
    )
    assert launch.status_code == 200
    path = f"/api/v1/control/jobs/{launch.json()['job_id']}"
    calls: list[str] = []

    def route_timeout(*args, **kwargs):
        calls.append("route")
        raise RuntimeDependencyTimeoutError("control_plane_store")

    def binding_timeout(*args, **kwargs):
        calls.append("binding")
        raise RuntimeDependencyTimeoutError("control_plane_store")

    monkeypatch.setattr(env["app"].state._control_service, "get_job_status", route_timeout)
    route = client.get(path)
    assert calls == ["route"]
    monkeypatch.setattr(authz_middleware, "bind_authorization_resource", binding_timeout)
    binding = client.get(path)
    assert calls == ["route", "binding"]
    assert route.status_code == binding.status_code == 504
    for response in (route, binding):
        problem = response.json()
        assert problem["code"] == "control_plane_store_timeout"
        assert problem["error"] == "gateway_timeout"
        assert problem["status"] == 504
        assert problem["context"]["dependency"] == "control_plane_store"


def test_feedback_evaluate_returns_504_when_cas_is_slow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT", "10")
    monkeypatch.setenv("POLISYOS_RUNTIME_CAS_TIMEOUT_SECONDS", "0.05")
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
    )
    client = env["client"]
    app = env["app"]

    store_target = app.state.runtime_api_ctx.feedback._store._target
    original_get_bytes = store_target.get_bytes

    def _slow_get_bytes(artifact_id):
        time.sleep(0.2)
        return original_get_bytes(artifact_id)

    monkeypatch.setattr(store_target, "get_bytes", _slow_get_bytes)

    response = client.post(f"/api/v1/control/runs/{env['core_run_id']}/feedback/evaluate")

    assert response.status_code == 504
    assert response.json()["code"] == "content_addressed_storage_timeout"


@pytest.mark.skipif(TestClient is None, reason="fastapi is not installed")
def test_runtime_shutdown_cleans_up_worker_and_review_hub(tmp_path) -> None:
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=False,
        app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
    )
    app = env["app"]
    control_service = app.state._control_service

    with TestClient(app) as client:
        with client.websocket_connect(
            f"/api/v1/review/live?channel=review.presence&review_id=run:{env['core_run_id']}:governance"
        ) as websocket:
            assert websocket.receive_json()["type"] == "presence.snapshot"
        assert app.state.review_collaboration_hub._subscribers == {}

    assert control_service._worker is not None
    assert control_service._worker._thread is not None
    assert not control_service._worker._thread.is_alive()
    assert app.state.review_collaboration_hub._subscribers == {}


@pytest.mark.skipif(TestClient is None or FastAPI is None, reason="fastapi is not installed")
def test_route_owned_predictive_intent_bypasses_generic_replay_but_keeps_rate_and_audit(
    tmp_path,
) -> None:
    app = FastAPI()
    audit_path = tmp_path / "mutation-audit.jsonl"
    app.add_middleware(
        MutationProtectionMiddleware,
        rate_limiter=RuntimeRateLimiter(write_limit=8),
        idempotency_store=RuntimeIdempotencyStore(root=tmp_path / "idempotency"),
        audit_trail=RuntimeMutationAuditTrail(path=audit_path),
    )
    route_calls = {"owned": 0, "generic": 0}

    @app.post("/api/v1/runs/{run_id}/predictive-calibration")
    def route_owned(run_id: str) -> dict[str, object]:
        route_calls["owned"] += 1
        return {"run_id": run_id, "call": route_calls["owned"]}

    @app.post("/api/v1/control/cache-probe")
    def generic_mutation() -> dict[str, int]:
        route_calls["generic"] += 1
        return {"call": route_calls["generic"]}

    client = TestClient(app)
    cache_header = {"X-Idempotency-Key": "same-generic-cache-key"}
    owned_first = client.post(
        "/api/v1/runs/run-route-owned/predictive-calibration",
        headers=cache_header,
        json={"intent_id": "typed-owner"},
    )
    owned_second = client.post(
        "/api/v1/runs/run-route-owned/predictive-calibration",
        headers=cache_header,
        json={"intent_id": "typed-owner"},
    )
    assert owned_first.status_code == owned_second.status_code == 200
    assert owned_first.json()["call"] == 1
    assert owned_second.json()["call"] == 2
    assert owned_second.headers.get("X-Idempotent-Replay") is None

    generic_first = client.post(
        "/api/v1/control/cache-probe", headers=cache_header, json={"value": 1}
    )
    generic_second = client.post(
        "/api/v1/control/cache-probe", headers=cache_header, json={"value": 1}
    )
    assert generic_first.status_code == generic_second.status_code == 200
    assert generic_first.json()["call"] == generic_second.json()["call"] == 1
    assert generic_second.headers["X-Idempotent-Replay"] == "true"
    assert route_calls == {"owned": 2, "generic": 1}

    audit_rows = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    assert len(audit_rows) == 3
    assert (
        sum(
            row["endpoint"] == "/api/v1/runs/run-route-owned/predictive-calibration"
            for row in audit_rows
        )
        == 2
    )
    assert sum(row["endpoint"] == "/api/v1/control/cache-probe" for row in audit_rows) == 1
