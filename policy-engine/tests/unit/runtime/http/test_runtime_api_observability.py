from __future__ import annotations

import json
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from polisyos_tests_runtime_http_conftest import build_runtime_api_env

from polisyos.core.contracts.control import WorkflowDataSourceBinding, WorkflowRunRequest
from polisyos.core.observability import get_tracer
from polisyos.core.security.access_scope import AccessScope
from polisyos.runtime.http import container as runtime_container
from polisyos.runtime.http.security import build_fixture_identity_claims
from polisyos.runtime.http.services.control import ControlPlaneService
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker


class _FakeTracer:
    class _Span:
        def set_attribute(self, _name: str, _value: object) -> None:
            return None

    @contextmanager
    def start_as_current_span(self, _name: str, attributes=None):
        _ = attributes
        yield self._Span()


class _CaptureMetrics:
    def __init__(self) -> None:
        self.runtime_calls: list[dict[str, object]] = []
        self.control_calls: list[dict[str, object]] = []
        self.data_access_calls: list[dict[str, object]] = []
        self.cache_events: list[dict[str, object]] = []
        self.cache_rebuilds: list[dict[str, object]] = []
        self.cache_staleness: list[dict[str, object]] = []
        self.rate_limit_events: list[dict[str, object]] = []
        self.live_streams: list[dict[str, object]] = []
        self.audit_events: list[dict[str, object]] = []
        self.control_execution_calls: list[dict[str, object]] = []
        self.ensure_initialized_calls = 0
        self.exporter_health = {"metrics": {"status": "ok", "failures": []}}
        self.artifact_cache_hits_total = None
        self.artifact_cache_misses_total = None
        self.artifact_io_bytes = None
        self.artifact_io_duration_seconds = None
        self.artifact_operations_total = None

    def record_runtime_api_request(
        self,
        *,
        route: str,
        method: str,
        status: str,
        duration_seconds: float,
    ) -> None:
        self.runtime_calls.append(
            {
                "route": route,
                "method": method,
                "status": status,
                "duration_seconds": duration_seconds,
            }
        )

    def record_runtime_data_access(
        self,
        *,
        resource_kind: str,
        endpoint: str,
        outcome: str,
        tenant_scoped: bool,
    ) -> None:
        self.data_access_calls.append(
            {
                "resource_kind": resource_kind,
                "endpoint": endpoint,
                "outcome": outcome,
                "tenant_scoped": tenant_scoped,
            }
        )

    def record_runtime_cache_event(
        self,
        *,
        cache_name: str,
        operation: str,
        outcome: str,
    ) -> None:
        self.cache_events.append(
            {
                "cache_name": cache_name,
                "operation": operation,
                "outcome": outcome,
            }
        )

    def record_runtime_cache_rebuild(
        self,
        *,
        cache_name: str,
        duration_seconds: float,
        item_count: int,
    ) -> None:
        self.cache_rebuilds.append(
            {
                "cache_name": cache_name,
                "duration_seconds": duration_seconds,
                "item_count": item_count,
            }
        )

    def set_runtime_cache_staleness(
        self,
        *,
        cache_name: str,
        staleness_seconds: float,
    ) -> None:
        self.cache_staleness.append(
            {
                "cache_name": cache_name,
                "staleness_seconds": staleness_seconds,
            }
        )

    def record_runtime_rate_limit_event(
        self,
        *,
        endpoint: str,
        mode: str,
        outcome: str,
    ) -> None:
        self.rate_limit_events.append(
            {
                "endpoint": endpoint,
                "mode": mode,
                "outcome": outcome,
            }
        )

    def set_runtime_live_streams(
        self,
        *,
        endpoint: str,
        active_streams: int,
    ) -> None:
        self.live_streams.append(
            {
                "endpoint": endpoint,
                "active_streams": active_streams,
            }
        )

    def record_control_plane_job_admission(
        self,
        *,
        job_kind: str,
        effective_profile: str,
        status: str,
        duration_seconds: float,
    ) -> None:
        self.control_calls.append(
            {
                "job_kind": job_kind,
                "effective_profile": effective_profile,
                "status": status,
                "duration_seconds": duration_seconds,
            }
        )

    def record_control_plane_job_execution(
        self,
        *,
        job_kind: str,
        status: str,
        duration_seconds: float,
        queue_lag_seconds: float,
    ) -> None:
        self.control_execution_calls.append(
            {
                "job_kind": job_kind,
                "status": status,
                "duration_seconds": duration_seconds,
                "queue_lag_seconds": queue_lag_seconds,
            }
        )

    def record_audit_entry(self, *, chain_id: str, event_type: str) -> None:
        self.audit_events.append({"chain_id": chain_id, "event_type": event_type})

    def ensure_initialized(self) -> None:
        self.ensure_initialized_calls += 1

    def get_exporter_health(self) -> dict[str, object]:
        return self.exporter_health


def _launch_payload(env: dict[str, object]) -> dict[str, object]:
    return {
        "data_source": {"data_snapshot_ref": env["root_artifact_id"]},
    }


@pytest.fixture(scope="module")
def runtime_catalog_selection(tmp_path_factory: pytest.TempPathFactory):
    """Provide one explicitly selected test-owned catalog for direct app builds."""
    return build_isolated_candidate_catalog(
        tmp_path_factory.mktemp("runtime-api-observability-catalog")
    )


def test_runtime_api_request_metrics_use_templated_route_labels(
    runtime_api_env,
) -> None:
    metrics = _CaptureMetrics()
    tracer = _FakeTracer()
    runtime_api_env["app"].state.runtime_metrics = metrics
    runtime_api_env["app"].state.runtime_tracer = tracer
    runtime_api_env["app"].state.runtime_container.runtime_metrics = metrics
    runtime_api_env["app"].state.runtime_container.runtime_tracer = tracer

    client = runtime_api_env["client"]
    response = client.get(f"/api/v1/runs/{runtime_api_env['core_run_id']}")

    assert response.status_code == 200
    assert metrics.runtime_calls
    assert metrics.runtime_calls[-1]["route"] == "/api/v1/runs/{run_id}"
    assert metrics.runtime_calls[-1]["method"] == "GET"
    assert metrics.runtime_calls[-1]["status"] == "200"
    assert isinstance(metrics.runtime_calls[-1]["duration_seconds"], float)


def test_control_plane_admission_metrics_record_success(
    runtime_api_env,
) -> None:
    metrics = _CaptureMetrics()
    service = runtime_api_env["app"].state._control_service
    service._metrics = metrics
    response = service.launch_workflow_run(
        WorkflowRunRequest(
            data_source=WorkflowDataSourceBinding(
                data_snapshot_ref=runtime_api_env["root_artifact_id"],
            )
        )
    )

    assert response.status == "accepted"
    assert metrics.control_calls
    assert metrics.control_calls[-1]["job_kind"] == "workflow_run"
    assert metrics.control_calls[-1]["effective_profile"] == "dev"
    assert metrics.control_calls[-1]["status"] == "success"
    assert isinstance(metrics.control_calls[-1]["duration_seconds"], float)


def test_control_plane_admission_metrics_record_errors(
    monkeypatch,
    runtime_api_env,
) -> None:
    metrics = _CaptureMetrics()
    service = runtime_api_env["app"].state._control_service
    service._metrics = metrics

    def _fail_create_job(**_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(service._control_store, "create_job", _fail_create_job)

    with pytest.raises(RuntimeError, match="boom"):
        service.launch_workflow_run(
            WorkflowRunRequest(
                data_source=WorkflowDataSourceBinding(
                    data_snapshot_ref=runtime_api_env["root_artifact_id"],
                )
            )
        )

    assert metrics.control_calls
    assert metrics.control_calls[-1]["job_kind"] == "workflow_run"
    assert metrics.control_calls[-1]["effective_profile"] == "dev"
    assert metrics.control_calls[-1]["status"] == "error"
    assert isinstance(metrics.control_calls[-1]["duration_seconds"], float)


def test_runtime_app_supports_observability_provider_injection(
    tmp_path, runtime_catalog_selection
) -> None:
    metrics = _CaptureMetrics()
    tracer = _FakeTracer()
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "catalog_source_selection": runtime_catalog_selection,
            "metrics_factory": lambda: metrics,
            "tracer_factory": lambda: tracer,
        },
    )

    response = env["client"].get(f"/api/v1/runs/{env['core_run_id']}")

    assert response.status_code == 200
    assert env["app"].state.runtime_metrics is metrics
    assert env["app"].state.runtime_tracer is tracer
    assert metrics.ensure_initialized_calls == 1
    assert metrics.runtime_calls


def test_runtime_request_telemetry_keeps_working_without_legacy_state_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    runtime_catalog_selection,
) -> None:
    metrics = _CaptureMetrics()
    tracer = _FakeTracer()

    def _explode() -> object:
        raise AssertionError("global observability fallback should not be used")

    monkeypatch.setattr(runtime_container, "get_metrics", _explode)
    monkeypatch.setattr(runtime_container, "get_tracer", _explode)

    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "catalog_source_selection": runtime_catalog_selection,
            "metrics_factory": lambda: metrics,
            "tracer_factory": lambda: tracer,
        },
    )
    env["app"].state.runtime_metrics = None
    env["app"].state.runtime_tracer = None
    env["app"].state.runtime_container.runtime_metrics = None
    env["app"].state.runtime_container.runtime_tracer = None

    response = env["client"].get(f"/api/v1/runs/{env['core_run_id']}")

    assert response.status_code == 200
    assert metrics.runtime_calls


def test_runtime_data_access_audit_trail_records_reads(tmp_path, runtime_catalog_selection) -> None:
    metrics = _CaptureMetrics()
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "catalog_source_selection": runtime_catalog_selection,
            "metrics_factory": lambda: metrics,
            "tracer_factory": lambda: _FakeTracer(),
        },
    )

    client = env["client"]
    run_response = client.get(f"/api/v1/runs/{env['core_run_id']}")
    artifact_response = client.get(f"/api/v1/artifacts/{env['workflow_report_artifact_id']}")

    assert run_response.status_code == 200
    assert artifact_response.status_code == 200, artifact_response.text

    service = env["app"].state._control_service
    job = service._control_store.get_job("job_ctrl_fixture_001")
    assert job is not None and job.run_id == env["core_run_id"]
    assert job.capability_manifest_ref == env["capability_manifest_artifact_id"]
    reader = AccessScope.from_user_claims(build_fixture_identity_claims())
    for other in (replace(reader, tenant_id=env["tenant_b"]), replace(reader, cell_id="cell-b")):
        with pytest.raises(KeyError), service.hold_job_output(job.job_id, reader_scope=other):
            pytest.fail("Another tenant or cell must not acquire this job's output")

    audit_path = env["cas_root"] / "runtime" / "audit" / "access.jsonl"
    entries = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]

    assert any(
        entry["resource_kind"] == "runtime.run" and entry["resource_id"] == env["core_run_id"]
        for entry in entries
    )
    assert any(
        entry["resource_kind"] == "runtime.artifact_manifest"
        and entry["resource_id"] == env["workflow_report_artifact_id"]
        for entry in entries
    )
    assert metrics.data_access_calls
    assert any(
        call["resource_kind"] == "runtime.run"
        and call["endpoint"] == f"/api/v1/runs/{env['core_run_id']}"
        for call in metrics.data_access_calls
    )
    assert {"chain_id": "runtime.data_access", "event_type": "read"} in metrics.audit_events

    from tests._helpers.runtime_http import (
        build_runtime_api_env_from_fixture_seed,
        close_runtime_api_env,
    )

    close_runtime_api_env(env)
    reopened = build_runtime_api_env_from_fixture_seed(
        env, app_kwargs={"catalog_source_selection": runtime_catalog_selection}
    )
    try:
        restarted = reopened["app"].state._control_service
        assert restarted is not service
        assert restarted._control_store.get_job(job.job_id) == job
        response = reopened["client"].get(f"/api/v1/artifacts/{env['workflow_report_artifact_id']}")
        assert response.status_code == 200, response.text
        assert response.json()["artifact"]["artifact_id"] == env["workflow_report_artifact_id"]
    finally:
        close_runtime_api_env(reopened)


def test_run_index_metrics_capture_rebuild_and_lookup_events(
    tmp_path, runtime_catalog_selection
) -> None:
    metrics = _CaptureMetrics()
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=False,
        app_kwargs={
            "catalog_source_selection": runtime_catalog_selection,
            "metrics_factory": lambda: metrics,
            "tracer_factory": lambda: _FakeTracer(),
        },
    )
    run_index = env["app"].state.runtime_api_ctx.run_index

    run_index.refresh(force=True)
    _ = run_index.get_run(env["core_run_id"])
    _ = run_index.get_artifact_tenant(env["workflow_report_artifact_id"])

    assert any(
        event["operation"] == "refresh" and event["outcome"] == "incremental_rebuild"
        for event in metrics.cache_events
    )
    assert any(
        event["operation"] == "lookup_run" and event["outcome"] == "hit"
        for event in metrics.cache_events
    )
    assert any(
        event["operation"] == "lookup_artifact_tenant" and event["outcome"] == "hit"
        for event in metrics.cache_events
    )
    assert metrics.cache_rebuilds
    assert metrics.cache_rebuilds[-1]["cache_name"] == "run_index"
    assert metrics.cache_rebuilds[-1]["item_count"] >= 1


def test_ready_endpoint_reports_observability_degradation(
    tmp_path, runtime_catalog_selection
) -> None:
    metrics = _CaptureMetrics()
    metrics.exporter_health = {
        "metrics": {
            "status": "degraded",
            "failures": ["prometheus exporter dependency missing"],
        }
    }
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "catalog_source_selection": runtime_catalog_selection,
            "metrics_factory": lambda: metrics,
            "tracer_factory": lambda: _FakeTracer(),
        },
    )

    response = env["client"].get("/ready")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["observability"]["metrics"]["status"] == "degraded"
    assert payload["observability"]["metrics"]["failures"] == [
        "prometheus exporter dependency missing"
    ]


def test_runtime_live_stream_rate_limit_metrics_capture_acquire_and_release(
    tmp_path, runtime_catalog_selection
) -> None:
    metrics = _CaptureMetrics()
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "catalog_source_selection": runtime_catalog_selection,
            "metrics_factory": lambda: metrics,
            "tracer_factory": lambda: _FakeTracer(),
        },
    )

    with env["client"].websocket_connect(
        f"/api/v1/review/live?channel=review.presence&review_id=run:{env['core_run_id']}:governance"
    ) as websocket:
        assert websocket.receive_json()["type"] == "presence.snapshot"
        assert {
            "endpoint": "live:/api/v1/review/live",
            "mode": "request",
            "outcome": "allowed",
        } in metrics.rate_limit_events
        assert {
            "endpoint": "live:/api/v1/review/live",
            "mode": "concurrency",
            "outcome": "acquired",
        } in metrics.rate_limit_events
        assert any(
            entry["endpoint"] == "live:/api/v1/review/live" and entry["active_streams"] == 1
            for entry in metrics.live_streams
        )

    assert any(
        entry["endpoint"] == "live:/api/v1/review/live" and entry["active_streams"] == 0
        for entry in metrics.live_streams
    )


def test_runs_sse_live_stream_updates_flow_control_metrics(
    monkeypatch, tmp_path, runtime_catalog_selection
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_LIVE_MIN_INTERVAL_SECONDS", "0.05")
    monkeypatch.setenv("POLISYOS_RUNTIME_LIVE_MAX_INTERVAL_SECONDS", "0.05")
    monkeypatch.setenv("POLISYOS_RUNTIME_LIVE_KEEPALIVE_SECONDS", "10")
    monkeypatch.setenv("POLISYOS_RUNTIME_LIVE_MAX_DURATION_SECONDS", "0.15")
    metrics = _CaptureMetrics()
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "catalog_source_selection": runtime_catalog_selection,
            "metrics_factory": lambda: metrics,
            "tracer_factory": lambda: _FakeTracer(),
        },
    )

    with env["client"].stream("GET", "/api/v1/runs/live") as response:
        assert response.status_code == 200
        iterator = response.iter_text()
        first_chunk = next(iterator)
        assert "event: snapshot" in first_chunk
        assert {
            "endpoint": "live:/api/v1/runs/live",
            "mode": "request",
            "outcome": "allowed",
        } in metrics.rate_limit_events
        assert {
            "endpoint": "live:/api/v1/runs/live",
            "mode": "concurrency",
            "outcome": "acquired",
        } in metrics.rate_limit_events
        assert any(
            entry["endpoint"] == "live:/api/v1/runs/live" and entry["active_streams"] == 1
            for entry in metrics.live_streams
        )

    assert any(
        entry["endpoint"] == "live:/api/v1/runs/live" and entry["active_streams"] == 0
        for entry in metrics.live_streams
    )


def test_runtime_rate_limit_metrics_capture_throttle(
    monkeypatch, tmp_path, runtime_catalog_selection
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_WRITE_RATE_LIMIT", "1")
    metrics = _CaptureMetrics()
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "catalog_source_selection": runtime_catalog_selection,
            "metrics_factory": lambda: metrics,
            "tracer_factory": lambda: _FakeTracer(),
        },
    )

    payload = _launch_payload(env)
    first = env["client"].post(
        "/api/v1/control/runs",
        json=payload,
        headers={"Idempotency-Key": "runtime-rate-first"},
    )
    second = env["client"].post(
        "/api/v1/control/runs",
        json=payload,
        headers={"Idempotency-Key": "runtime-rate-second"},
    )

    assert first.status_code == 200
    assert second.status_code == 429
    assert {
        "endpoint": "POST:/api/v1/control/runs",
        "mode": "request",
        "outcome": "throttled",
    } in metrics.rate_limit_events


def test_control_job_execution_metrics_preserve_trace_context(
    monkeypatch: pytest.MonkeyPatch,
    test_tracer_provider,
    tmp_path,
    runtime_catalog_selection,
) -> None:
    metrics = _CaptureMetrics()
    tracer = get_tracer()
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=False,
        app_kwargs={
            "catalog_source_selection": runtime_catalog_selection,
            "metrics_factory": lambda: metrics,
            "tracer_factory": lambda: tracer,
        },
    )
    service = env["app"].state._control_service
    stop_embedded_control_worker(service)
    seen: dict[str, str | None] = {"trace_id": None}

    def _capture_workflow(_state_payload, _checkpoint_policy):
        seen["trace_id"] = tracer.get_current_trace_id()

    monkeypatch.setattr(
        ControlPlaneService,
        "_execute_workflow",
        staticmethod(_capture_workflow),
    )

    try:
        with tracer.start_as_current_span("runtime.http.test.request"):
            parent_trace_id = tracer.get_current_trace_id()
            response = service.launch_workflow_run(
                WorkflowRunRequest(
                    data_source=WorkflowDataSourceBinding(
                        data_snapshot_ref=env["root_artifact_id"],
                    )
                ),
                request_id="req-trace-001",
            )

        dispatch_one_control_job(
            store=service._control_store,
            handler=service._process_control_job,
            expected_job_id=response.job_id,
        )

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            record = service.get_job_status(response.job_id)
            if record.state == "completed":
                break
            time.sleep(0.05)
        else:
            pytest.fail("control job did not complete within timeout")

        assert seen["trace_id"] == parent_trace_id
        assert metrics.control_execution_calls
        assert metrics.control_execution_calls[-1]["job_kind"] == "workflow_run"
        assert metrics.control_execution_calls[-1]["status"] == "success"
        assert metrics.control_execution_calls[-1]["queue_lag_seconds"] >= 0.0
    finally:
        service.close()


def test_human_decision_gate_records_distinct_data_access_resource(
    tmp_path, runtime_catalog_selection
) -> None:
    metrics = _CaptureMetrics()
    env = build_runtime_api_env(
        tmp_path,
        include_test_client=True,
        app_kwargs={
            "catalog_source_selection": runtime_catalog_selection,
            "metrics_factory": lambda: metrics,
            "tracer_factory": lambda: _FakeTracer(),
        },
    )

    response = env["client"].get(
        f"/api/v1/runs/{env['core_run_id']}/human-decision-gate",
        params={"source_kind": "production_approval"},
    )

    assert response.status_code == 200, response.text
    assert any(
        call["resource_kind"] == "runtime.run.human_decision_gate"
        for call in metrics.data_access_calls
    )


@pytest.fixture
def real_runtime_metrics(monkeypatch: pytest.MonkeyPatch):
    from opentelemetry import metrics as otel_metrics
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.resources import Resource

    from polisyos.core.observability import _metrics_registry_base as registry_base
    from polisyos.core.observability.config import (
        MetricsExporterType,
        OTelConfig,
        ResourceConfig,
    )
    from polisyos.core.observability.metrics_parts import MetricsRegistry

    reader = InMemoryMetricReader()
    provider = MeterProvider(
        resource=Resource.create({"service.name": "polisyos-runtime-api-slo-test"}),
        metric_readers=[reader],
    )
    config = OTelConfig(
        enabled=True,
        metrics_exporter=MetricsExporterType.NONE,
        environment="test",
    )
    monkeypatch.setattr(registry_base, "get_default_config", lambda: config)
    monkeypatch.setattr(
        registry_base,
        "get_resource_config",
        lambda _: ResourceConfig(
            service_name="polisyos-runtime-api-slo-test",
            service_version="test",
        ),
    )
    monkeypatch.setattr(otel_metrics, "get_meter", provider.get_meter)
    monkeypatch.setattr(otel_metrics, "set_meter_provider", lambda _: None)
    monkeypatch.setattr(registry_base.MetricsRegistryBase, "_instance", None)
    monkeypatch.setattr(registry_base.MetricsRegistryBase, "_initialized", False)

    metrics = MetricsRegistry()
    metrics.ensure_initialized()
    try:
        yield metrics, reader
    finally:
        provider.shutdown()


def test_runtime_slo_producer_emits_get_and_post_to_real_otel_metrics(
    runtime_api_env,
    real_runtime_metrics,
) -> None:
    metrics, reader = real_runtime_metrics
    app = runtime_api_env["app"]
    app.state.runtime_metrics = metrics
    app.state.runtime_container.runtime_metrics = metrics

    client = runtime_api_env["client"]
    get_response = client.get(f"/api/v1/runs/{runtime_api_env['core_run_id']}")
    post_response = client.post(
        "/api/v1/control/runs",
        headers={"Idempotency-Key": "runtime-slo-launch"},
        json=_launch_payload(runtime_api_env),
    )
    assert get_response.status_code == 200
    assert post_response.status_code == 200

    request_counts: dict[tuple[tuple[str, str], ...], int] = {}
    duration_counts: dict[tuple[tuple[str, str], ...], int] = {}
    observed_names: set[str] = set()
    for resource_metrics in reader.get_metrics_data().resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if metric.name not in {
                    "polisyos_runtime_api_requests_total",
                    "polisyos_runtime_api_duration_seconds",
                }:
                    continue
                observed_names.add(metric.name)
                for point in metric.data.data_points:
                    labels = tuple(
                        sorted((str(key), str(value)) for key, value in point.attributes.items())
                    )
                    if metric.name == "polisyos_runtime_api_requests_total":
                        request_counts[labels] = int(point.value)
                    else:
                        duration_counts[labels] = int(point.count)

    expected = (
        {
            "env": "test",
            "method": "GET",
            "route": "/api/v1/runs/{run_id}",
            "status": "200",
        },
        {
            "env": "test",
            "method": "POST",
            "route": "/api/v1/control/runs",
            "status": "200",
        },
    )
    assert observed_names == {
        "polisyos_runtime_api_requests_total",
        "polisyos_runtime_api_duration_seconds",
    }
    for labels in expected:
        key = tuple(sorted(labels.items()))
        assert request_counts.get(key, 0) >= 1
        assert duration_counts.get(key, 0) >= 1


def test_live_control_queue_age_uses_dispatch_eligibility_before_completion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    real_runtime_metrics,
    runtime_catalog_selection,
) -> None:
    from polisyos.runtime.http.services import control_plane_store
    from tests._helpers.runtime_http import close_runtime_api_env

    metrics, reader = real_runtime_metrics
    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(control_plane_store, "_utc_now", lambda: now)
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "queue.sqlite3"))

    def queue_age():
        data = reader.get_metrics_data()
        if data is None:
            return []
        return [
            (point.value, dict(point.attributes))
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == "polisyos_control_plane_queue_oldest_age_seconds"
            for point in metric.data.data_points
        ]

    env = build_runtime_api_env(
        tmp_path,
        app_kwargs={
            "catalog_source_selection": runtime_catalog_selection,
            "metrics_factory": lambda: metrics,
        },
    )
    try:
        with env["client"] as client:
            assert queue_age() == [(0, {"env": "test"})]
            launch = client.post(
                "/api/v1/control/runs",
                headers={"Idempotency-Key": "queue-age-launch"},
                json=_launch_payload(env),
            )
            assert launch.status_code == 200
            job_id = launch.json()["job_id"]
            store = env["app"].state._control_service._control_store

            now += timedelta(seconds=31)
            assert client.get("/ready").json()["status"] == "ready"
            assert queue_age() == [(31, {"env": "test"})]
            leased = store.lease_next_job(worker_id="interrupted-test-worker", lease_seconds=2)
            assert leased is not None and leased.job_id == job_id and leased.attempt == 1
            assert queue_age() == [(0, {"env": "test"})]

            now += timedelta(seconds=2)
            assert queue_age() == [(33, {"env": "test"})]
            retry = store.lease_next_job(worker_id="replacement-test-worker", lease_seconds=2)
            assert retry is not None and retry.job_id == job_id and retry.attempt == 2
            store.complete_job(job_id=job_id, progress={})
            assert queue_age() == [(0, {"env": "test"})]
            assert client.get(f"/api/v1/control/jobs/{job_id}").json()["state"] == "completed"

            store.seal_for_shutdown()
            assert queue_age() == []
    finally:
        close_runtime_api_env(env)
    assert queue_age() == []


def test_operability_dashboard_labels_disclose_metric_scope() -> None:
    product_root = Path(__file__).resolve().parents[4]
    runtime_path = product_root / "ops/observability/grafana/dashboards/runtime-operability.json"
    foundry_path = product_root / "ops/observability/grafana/dashboards/foundry-hpc.json"
    runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
    foundry = json.loads(foundry_path.read_text(encoding="utf-8"))
    runtime_panels = {panel["id"]: panel for panel in runtime["panels"]}
    foundry_panels = {panel["id"]: panel for panel in foundry["panels"]}

    errors = runtime_panels[2]
    assert errors["title"] == "HTTP 4xx/5xx error responses per second"
    assert "5xx responses divided by all API requests" in errors["description"]
    assert errors["targets"][0]["expr"] == (
        'sum by (route) (rate(polisyos_runtime_api_errors_total{env="$environment"}[5m]))'
    )

    streams = runtime_panels[6]
    assert streams["title"] == "Maximum of last-reported stream counts by endpoint"
    assert "another tenant replaces that count" in streams["description"]
    assert "tenant maximum and a cross-tenant total cannot be derived" in streams["description"]
    assert streams["targets"][0]["expr"] == (
        'max by (endpoint) (polisyos_runtime_live_streams_current{env="$environment"})'
    )

    queue = runtime_panels[7]
    assert queue["title"] == "Queue dispatch lag and oldest eligible job age"
    assert queue["fieldConfig"]["defaults"]["unit"] == "s"
    assert "creation to worker execution" in queue["targets"][0]["legendFormat"]
    assert "Oldest eligible job age" in queue["targets"][1]["legendFormat"]
    assert "polisyos_control_plane_job_queue_lag_seconds_bucket" in (queue["targets"][0]["expr"])
    assert "polisyos_control_plane_queue_oldest_age_seconds" in queue["targets"][1]["expr"]

    calibration = foundry_panels[7]
    assert calibration["title"] == "Calibration loss and gradient L2 norm"
    assert "does not determine convergence" in calibration["description"]
    assert calibration["targets"][0]["expr"] == "polisyos_calibration_loss"
    assert calibration["targets"][1]["expr"] == "polisyos_calibration_grad_norm"
