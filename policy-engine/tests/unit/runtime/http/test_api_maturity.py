from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import httpx
import pytest
from opentelemetry.trace import INVALID_SPAN

import polisyos.runtime.http.routes.runs as runs_routes
from polisyos.common.job_execution_interrupt import require_current_job_execution_owner
from polisyos.core.contracts import ArtifactManifestResponse
from polisyos.core.security.cell import CellSpec, CellTier, TenantSpec
from polisyos.core.security.registry import CellRegistry
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.container import RuntimeContainerOverrides
from polisyos.runtime.http.errors import (
    RuntimeDependencyTimeoutError,
    RuntimeDependencyUnavailableError,
)
from polisyos.runtime.http.resilience import GuardedDependencyProxy, guard_runtime_control_store
from polisyos.runtime.http.services import control_plane_store as store_module
from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
from polisyos.runtime.http.services.control_plane_store import (
    ControlJobLeaseLostError,
    ControlJobRecord,
    ControlPlaneStore,
)
from tests._helpers.runtime_http import build_runtime_api_env_with_fixture_catalog

try:
    from fastapi.testclient import TestClient
except ModuleNotFoundError:  # pragma: no cover
    TestClient = None


class _CounterStub:
    def __init__(self) -> None:
        self.measurements: list[tuple[int, dict[str, str]]] = []

    def add(self, value: int, attributes: dict[str, str]) -> None:
        self.measurements.append((value, attributes))


class _MetricsStub:
    def __init__(self) -> None:
        self.artifact_operations_total = _CounterStub()
        self.artifact_cache_hits_total = _CounterStub()
        self.artifact_cache_misses_total = _CounterStub()
        self.artifact_io_bytes = None
        self.artifact_io_duration_seconds = None

    def ensure_initialized(self) -> None:
        return None


class _TracerStub:
    @contextmanager
    def start_as_current_span(self, _name: str, attributes=None):
        _ = attributes
        yield INVALID_SPAN


class _IdentityProviderStub:
    def extract_user_claims(self, jwt_token: str, *, expected_cell_id: str | None = None):
        del jwt_token
        del expected_cell_id
        raise RuntimeError("not used in construction-only test")


class _OpaStub:
    async def check(self, authz_input):
        del authz_input
        raise RuntimeError("not used in construction-only test")


def test_artifact_endpoints_emit_immutable_cache_headers(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    artifact_id = runtime_api_env["workflow_report_artifact_id"]
    unqualified = client.get(f"/api/v1/artifacts/{artifact_id}")
    assert unqualified.status_code == 200
    artifact_view = ArtifactManifestResponse.model_validate(unqualified.json()).artifact
    selected_profile = artifact_view.manifest_profile_sha256
    assert selected_profile is not None

    response = client.get(
        f"/api/v1/artifacts/{artifact_id}",
        params={"manifest_profile_sha256": selected_profile},
    )

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, max-age=31536000, immutable"
    assert response.headers["ETag"].startswith("W/")
    assert "GMT" in response.headers["Last-Modified"]
    assert 'rel="download"' in response.headers["Link"]
    assert response.headers["X-API-Version"] == "1"


def test_artifact_content_negotiates_raw_representation(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    artifact_id = runtime_api_env["binary_artifact_id"]

    response = client.get(
        f"/api/v1/artifacts/{artifact_id}/content",
        headers={"Accept": "application/octet-stream"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/octet-stream")
    assert response.headers["Content-Disposition"].startswith("inline;")
    assert response.content == b"x" * 5000


def test_artifact_download_endpoint_returns_attachment(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    artifact_id = runtime_api_env["binary_artifact_id"]

    response = client.get(
        f"/api/v1/artifacts/{artifact_id}/download",
        headers={"Accept": "application/octet-stream"},
    )

    assert response.status_code == 200
    assert response.headers["Content-Disposition"].startswith("attachment;")
    assert response.content == b"x" * 5000


def test_artifact_batch_endpoint_avoids_n_plus_one_fetches(runtime_api_env) -> None:
    client = runtime_api_env["client"]

    response = client.post(
        "/api/v1/artifacts/batch",
        json={
            "artifact_ids": [
                runtime_api_env["workflow_report_artifact_id"],
                runtime_api_env["decision_packet_artifact_id"],
                runtime_api_env["workflow_report_artifact_id"],
            ]
        },
    )

    assert response.status_code == 200
    payload = response.json()["artifacts"]
    assert [item["artifact_id"] for item in payload] == [
        runtime_api_env["workflow_report_artifact_id"],
        runtime_api_env["decision_packet_artifact_id"],
        runtime_api_env["workflow_report_artifact_id"],
    ]


def test_runs_batch_endpoint_returns_multiple_run_details(runtime_api_env) -> None:
    client = runtime_api_env["client"]

    response = client.post(
        "/api/v1/runs/batch",
        json={
            "run_ids": [
                runtime_api_env["core_run_id"],
                runtime_api_env["core_run_id_secondary"],
            ]
        },
    )

    assert response.status_code == 200
    payload = response.json()["runs"]
    assert [item["run_id"] for item in payload] == [
        runtime_api_env["core_run_id"],
        runtime_api_env["core_run_id_secondary"],
    ]
    assert '</api/v1/runs>; rel="collection"' in response.headers["Link"]


def test_run_detail_endpoint_emits_link_relations(runtime_api_env) -> None:
    client = runtime_api_env["client"]

    response = client.get(f"/api/v1/runs/{runtime_api_env['core_run_id']}")

    assert response.status_code == 200
    links = response.headers["Link"]
    assert 'rel="collection"' in links
    assert f'</api/v1/runs/{runtime_api_env["core_run_id"]}>; rel="self"' in links
    assert f'</api/v1/runs/{runtime_api_env["core_run_id"]}/timeline>; rel="related"' in links
    assert (
        f"</api/v1/runs/{runtime_api_env['core_run_id']}/evidence-context>; "
        'rel="describedby"' in links
    )


def test_runtime_container_accepts_typed_test_overrides(tmp_path) -> None:
    metrics = _MetricsStub()
    tracer = _TracerStub()

    app = create_runtime_api_app(
        cas_root=tmp_path / ".polisyos",
        allow_fixture_identity=True,
        container_overrides=RuntimeContainerOverrides(
            runtime_metrics=metrics,
            runtime_tracer=tracer,
        ),
    )

    assert app.state.runtime_container.runtime_metrics is metrics
    assert app.state.runtime_container.runtime_tracer is tracer
    assert (
        1,
        {"operation": "write", "kind": "chronology.open_world_risk_verifier"},
    ) in metrics.artifact_operations_total.measurements


def test_runtime_security_middlewares_receive_injected_metrics_provider(tmp_path) -> None:
    metrics = _MetricsStub()
    tracer = _TracerStub()
    registry = CellRegistry()
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50)
    registry.register_cell(cell)
    registry.register_tenant(
        TenantSpec(
            tenant_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            name="tenant-a",
            region="us-gov-west-1",
        ),
        cell.cell_id,
    )

    app = create_runtime_api_app(
        cas_root=tmp_path / ".polisyos",
        enable_security_middlewares=True,
        identity_provider=_IdentityProviderStub(),
        cell_registry=registry,
        opa_client=_OpaStub(),
        container_overrides=RuntimeContainerOverrides(
            runtime_metrics=metrics,
            runtime_tracer=tracer,
        ),
    )

    middleware_kwargs = {
        middleware.cls.__name__: getattr(middleware, "kwargs", {})
        for middleware in app.user_middleware
    }
    assert middleware_kwargs["JWTAuthMiddleware"]["metrics"] is metrics
    assert middleware_kwargs["CellRouterMiddleware"]["metrics"] is metrics
    assert (
        1,
        {"operation": "write", "kind": "chronology.open_world_risk_verifier"},
    ) in metrics.artifact_operations_total.measurements


def test_runtime_lifecycle_health_tracks_startup_and_shutdown(
    tmp_path, pytestconfig, runtime_api_env
) -> None:
    if TestClient is None:  # pragma: no cover
        pytest.skip("fastapi test client is not installed")

    catalog_selection = (
        runtime_api_env["app"].state.runtime_container.config.catalog_source_selection
    )
    assert catalog_selection is not None
    app = create_runtime_api_app(
        cas_root=tmp_path / "cas",
        core_runs_root=tmp_path / "runs",
        repo_root=Path(pytestconfig.rootpath).resolve(strict=True),
        allow_fixture_identity=True,
        catalog_run_profile=catalog_selection.catalog_run_profile,
        catalog_source_selection=catalog_selection,
    )

    with TestClient(app) as client:
        response = client.get("/api/v1/health")
        assert response.status_code == 200
        assert response.json()["lifecycle"]["status"] == "ready"
        assert app.state.runtime_container.lifecycle.status == "ready"

    assert app.state.runtime_container.lifecycle.status == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown_path", ["direct", "lifespan", "cancel_lifespan"])
async def test_runtime_shutdown_keeps_live_worker_dependencies_until_drain(
    tmp_path, monkeypatch, pytestconfig, runtime_api_env, shutdown_path: str
) -> None:
    control_database = tmp_path / "control.sqlite3"
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "embedded")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(control_database))
    monkeypatch.delenv("POLISYOS_CONTROL_SQLITE_LEASE_RENEWAL_MAX_SECONDS", raising=False)
    handler_entered = Event()
    release_handler = Event()
    job_id = "job-active-during-shutdown"
    absent_artifact = "sha256:" + "0" * 64

    def complete_after_release(service: ControlPlaneService, job: ControlJobRecord) -> None:
        handler_entered.set()
        if not release_handler.wait(20):
            raise AssertionError("the test did not release the worker handler")
        require_current_job_execution_owner(job.job_id)
        service._control_store.complete_job(job_id=job.job_id)

    monkeypatch.setattr(ControlPlaneService, "_process_control_job", complete_after_release)
    catalog_selection = (
        runtime_api_env["app"].state.runtime_container.config.catalog_source_selection
    )
    assert catalog_selection is not None
    app = create_runtime_api_app(
        cas_root=tmp_path / "cas",
        core_runs_root=tmp_path / "runs",
        repo_root=Path(pytestconfig.rootpath),
        allow_fixture_identity=True,
        catalog_run_profile=catalog_selection.catalog_run_profile,
        catalog_source_selection=catalog_selection,
    )
    container = app.state.runtime_container
    worker = None
    lifespan = AsyncExitStack()
    shutdown_task: asyncio.Task[None] | None = None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runtime.test"
        ) as client:
            await lifespan.enter_async_context(app.router.lifespan_context(app))
            ready = await client.get("/api/v1/health")
            assert ready.json()["lifecycle"]["status"] == "ready"
            service = container.control_service
            assert service is not None and service._owns_control_store
            assert service._artifact_store is container.runtime_api_context.store
            worker = service._worker
            assert worker is not None
            store = service._control_store
            store.create_job(
                job_id=job_id,
                kind="workflow_run",
                run_id="run-active-during-shutdown",
                pipeline_id=None,
                requested_execution_profile=None,
                effective_execution_profile="dev",
                policy_flags={},
                capability_manifest_ref=None,
                payload_ref=None,
                submitted_by="fixture",
            )
            worker.wake()
            assert await asyncio.to_thread(handler_entered.wait, 5)

            if shutdown_path == "direct":
                with pytest.raises(RuntimeDependencyTimeoutError) as pending:
                    await container.shutdown(app)
                assert pending.value.code == "embedded_control_worker_timeout"
            else:
                shutdown_task = asyncio.create_task(lifespan.aclose())
                async with asyncio.timeout(5):
                    while not worker._stop.is_set():
                        await asyncio.sleep(0.01)
                assert not shutdown_task.done()
                if shutdown_path == "lifespan":
                    await asyncio.sleep(4.1)
                    assert not shutdown_task.done()
                else:
                    shutdown_task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await shutdown_task

            waiting = await client.get("/ready")
            assert waiting.status_code == 200
            assert waiting.json()["status"] == "degraded"
            assert waiting.json()["lifecycle"]["status"] == "stopping"
            assert waiting.json()["lifecycle"]["stopped_at"] is None
            thread = worker._thread
            assert thread is not None and thread.is_alive()
            leased = store.get_job(job_id)
            assert leased is not None
            assert (leased.state, leased.attempt, leased.lease_owner) == (
                "running",
                1,
                worker.worker_id,
            )
            [worker_row] = store.list_worker_leases(active_only=False)
            assert (worker_row.state, worker_row.active_job_id) == ("running", job_id)
            assert service._artifact_store.has(absent_artifact) is False
            assert worker.dispatch_once() is False

            release_handler.set()
            if shutdown_path == "lifespan":
                assert shutdown_task is not None
                await asyncio.wait_for(shutdown_task, timeout=5)
            else:
                await asyncio.to_thread(thread.join, 5)
                assert container.lifecycle.status == "stopping"
                if shutdown_path == "direct":
                    await lifespan.aclose()
                else:
                    await container.shutdown(app)
            assert not thread.is_alive()
            fresh = ControlPlaneStore(
                backend="sqlite", sqlite_path=control_database, _bootstrap_schema=False
            )
            try:
                completed = fresh.get_job(job_id)
                assert completed is not None
                assert (completed.state, completed.attempt, completed.lease_owner) == (
                    "completed",
                    1,
                    None,
                )
                [worker_row] = fresh.list_worker_leases(active_only=False)
                assert (worker_row.state, worker_row.active_job_id) == ("stopped", None)
            finally:
                fresh.close()
            stopped = await client.get("/api/v1/health")
            assert stopped.json()["lifecycle"]["status"] == "stopped"
            assert stopped.json()["lifecycle"]["stopped_at"] is not None
            with pytest.raises(RuntimeDependencyUnavailableError):
                store.get_job(job_id)
            with pytest.raises(RuntimeDependencyUnavailableError):
                service._artifact_store.has(absent_artifact)
    finally:
        release_handler.set()
        if worker is not None:
            await asyncio.to_thread(worker.stop, timeout=5)
        if shutdown_task is None:
            await lifespan.aclose()
        else:
            await asyncio.gather(shutdown_task, return_exceptions=True)
        if container.lifecycle.status == "stopping":
            await container.shutdown(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["owned", "takeover", "direct", "cancel", "borrowed"])
async def test_runtime_shutdown_accounts_for_a_started_guard_operation_after_timeout(
    tmp_path, monkeypatch, pytestconfig, runtime_api_env, case: str
) -> None:
    database = tmp_path / "control.sqlite3"
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "embedded")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(database))
    monkeypatch.setenv("POLISYOS_RUNTIME_CONTROL_STORE_TIMEOUT_SECONDS", "0.5")
    monkeypatch.delenv("POLISYOS_CONTROL_SQLITE_LEASE_RENEWAL_MAX_SECONDS", raising=False)
    observed_at = datetime(2026, 12, 1, tzinfo=UTC)
    monkeypatch.setattr(store_module, "_utc_now", lambda: observed_at)
    if case == "borrowed":
        borrowed = guard_runtime_control_store(
            ControlPlaneStore(backend="sqlite", sqlite_path=database)
        )
        init = ControlPlaneService.__init__

        def compose_with_borrowed_control(service, **kwargs) -> None:
            init(service, control_store=borrowed, **kwargs)

        monkeypatch.setattr(ControlPlaneService, "__init__", compose_with_borrowed_control)
    else:
        borrowed = None

    producer_entered = Event()
    release_producer = Event()
    producer_finished = Event()
    handler_returned = Event()
    dispositions: list[str] = []
    effects: list[str] = []
    job_id = "job-guarded-dependency-during-shutdown"

    def handle(service: ControlPlaneService, job: ControlJobRecord) -> None:
        try:
            service._control_store.upsert_progress(job_id=job.job_id, progress={"late_value": 17})
        except RuntimeDependencyTimeoutError as timeout:
            dispositions.append(timeout.diagnostic()["wait_disposition"])  # type: ignore[attr-defined]
        finally:
            handler_returned.set()

    monkeypatch.setattr(ControlPlaneService, "_process_control_job", handle)
    catalog_selection = (
        runtime_api_env["app"].state.runtime_container.config.catalog_source_selection
    )
    assert catalog_selection is not None
    app = create_runtime_api_app(
        cas_root=tmp_path / "cas",
        core_runs_root=tmp_path / "runs",
        repo_root=Path(pytestconfig.rootpath).resolve(strict=True),
        allow_fixture_identity=True,
        catalog_run_profile=catalog_selection.catalog_run_profile,
        catalog_source_selection=catalog_selection,
    )
    container = app.state.runtime_container
    lifespan = AsyncExitStack()
    task: asyncio.Task[None] | None = None
    reader = None
    worker = None
    try:
        await lifespan.enter_async_context(app.router.lifespan_context(app))
        service = container.control_service
        assert service is not None and service._owns_control_store is (borrowed is None)
        worker = service._worker
        guard = service._control_store
        cas = container.runtime_api_context.store
        assert worker is not None and isinstance(guard, GuardedDependencyProxy)
        assert isinstance(cas, GuardedDependencyProxy)
        assert service._artifact_store is cas and not service._owns_artifact_store
        write_progress = guard._target.upsert_progress

        def finish_late(*, job_id: str, progress: dict) -> None:
            if progress.get("late_value") != 17:
                write_progress(job_id=job_id, progress=progress)
                return
            producer_entered.set()
            try:
                assert release_producer.wait(15)
                write_progress(job_id=job_id, progress=progress)
            except ControlJobLeaseLostError:
                effects.append("stale_refused")
                raise
            else:
                effects.append("committed")
            finally:
                producer_finished.set()

        monkeypatch.setattr(guard._target, "upsert_progress", finish_late)
        guard.create_job(
            job_id=job_id,
            kind="workflow_run",
            run_id="run-guarded-dependency-during-shutdown",
            pipeline_id=None,
            requested_execution_profile=None,
            effective_execution_profile="dev",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=None,
            submitted_by="fixture",
        )
        worker.wake()
        assert await asyncio.to_thread(producer_entered.wait, 5)
        assert await asyncio.to_thread(handler_returned.wait, 5)
        assert dispositions == ["running_at_observation"]

        if case == "direct":
            with pytest.raises(RuntimeDependencyTimeoutError) as pending:
                await container.shutdown(app)
            assert pending.value.code == "runtime_dependencies_timeout"
        else:
            task = asyncio.create_task(lifespan.aclose())
            if case == "borrowed":
                await asyncio.wait_for(task, timeout=5)
            else:
                async with asyncio.timeout(5):
                    while not guard._guard._sealed_for_shutdown and not task.done():
                        await asyncio.sleep(0.01)
                assert not task.done()

        assert worker._thread is not None and not worker._thread.is_alive()
        assert not producer_finished.is_set() and not guard._guard._closed
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runtime.test"
        ) as client:
            lifecycle = (await client.get("/api/v1/health")).json()["lifecycle"]
        if case == "borrowed":
            assert lifecycle["status"] == "stopped" and lifecycle["stopped_at"] is not None
            assert guard.get_job(job_id) is not None
        else:
            assert lifecycle["status"] == "stopping" and lifecycle["stopped_at"] is None
            assert not cas._guard._closed
            with pytest.raises(RuntimeDependencyUnavailableError, match="guard is draining"):
                guard.get_job(job_id)
            with pytest.raises(RuntimeDependencyUnavailableError, match="guard is draining"):
                cas.has("sha256:" + "0" * 64)

        reader = ControlPlaneStore(backend="sqlite", sqlite_path=database, _bootstrap_schema=False)
        before = reader.get_job(job_id)
        assert before is not None
        assert (before.state, before.attempt, before.lease_owner) == (
            "running",
            1,
            worker.worker_id,
        )
        assert "late_value" not in before.progress
        if case == "takeover":
            observed_at += timedelta(seconds=61)
            replacement = reader.lease_next_job(worker_id="replacement", lease_seconds=60)
            assert replacement is not None and replacement.attempt == 2
            with reader.job_execution_fence(job_id=job_id, worker_id="replacement", attempt=2):
                reader.upsert_progress(job_id=job_id, progress={"winner": 21})
        if case == "cancel":
            assert task is not None
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert container.lifecycle.status == "stopping" and not guard._guard._closed
            assert not producer_finished.is_set()

        release_producer.set()
        assert await asyncio.to_thread(producer_finished.wait, 5)
        if case == "direct":
            await lifespan.aclose()
        elif case == "cancel":
            await container.shutdown(app, await_worker_drain=True)
        else:
            assert task is not None
            await asyncio.wait_for(task, timeout=5)

        result = reader.get_job(job_id)
        assert result is not None
        if case == "takeover":
            assert effects == ["stale_refused"]
            assert (result.attempt, result.lease_owner, result.progress.get("winner")) == (
                2,
                "replacement",
                21,
            )
            assert "late_value" not in result.progress
        else:
            assert effects == ["committed"]
            assert (result.attempt, result.lease_owner, result.progress.get("late_value")) == (
                1,
                worker.worker_id,
                17,
            )
        assert container.lifecycle.status == "stopped"
        assert guard._guard._closed is (borrowed is None)
        assert cas._guard._closed
    finally:
        release_producer.set()
        if worker is not None:
            await asyncio.to_thread(worker.stop, timeout=5)
        if producer_entered.is_set():
            await asyncio.to_thread(producer_finished.wait, 5)
        if task is None:
            await lifespan.aclose()
        else:
            await asyncio.gather(task, return_exceptions=True)
        if container.lifecycle.status == "stopping":
            await container.shutdown(app, await_worker_drain=True)
        if reader is not None:
            reader.close()
        if borrowed is not None:
            borrowed.close()


def test_api_version_headers_surface_deprecation_policy(
    monkeypatch, tmp_path, pytestconfig
) -> None:
    monkeypatch.setenv("POLISYOS_RUNTIME_API_DEPRECATED", "1")
    monkeypatch.setenv("POLISYOS_RUNTIME_API_SUNSET", "Wed, 31 Dec 2026 23:59:59 GMT")
    env = build_runtime_api_env_with_fixture_catalog(
        tmp_path,
        include_test_client=True,
        app_kwargs={"repo_root": Path(pytestconfig.rootpath).resolve(strict=True)},
        monkeypatch=monkeypatch,
    )

    response = env["client"].get(f"/api/v1/runs/{env['core_run_id']}")

    assert response.status_code == 200
    assert response.headers["X-API-Version"] == "1"
    assert response.headers["Deprecation"] == "true"
    assert response.headers["Sunset"] == "Wed, 31 Dec 2026 23:59:59 GMT"


def test_runs_live_endpoint_advertises_sse_flow_control(
    monkeypatch, tmp_path, pytestconfig
) -> None:
    monkeypatch.setattr(
        runs_routes.LiveStreamPolicy,
        "from_env",
        classmethod(
            lambda cls: cls(
                min_interval_seconds=0.1,
                max_interval_seconds=0.1,
                keepalive_seconds=10.0,
                max_duration_seconds=0.15,
            )
        ),
    )
    env = build_runtime_api_env_with_fixture_catalog(
        tmp_path,
        include_test_client=True,
        app_kwargs={"repo_root": Path(pytestconfig.rootpath).resolve(strict=True)},
        monkeypatch=monkeypatch,
    )

    with env["client"].stream("GET", "/api/v1/runs/live") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["Cache-Control"] == "no-cache, no-transform"
        assert response.headers["Connection"] == "keep-alive"
        assert response.headers["X-Accel-Buffering"] == "no"
        assert "adaptive;" in response.headers["X-SSE-Flow-Control"]
        assert "budget=0.15" in response.headers["X-SSE-Flow-Control"]

        chunks: list[str] = []
        for chunk in response.iter_text():
            if chunk:
                chunks.append(chunk)
            if "event: stream.timeout" in "".join(chunks):
                break

    payload = "".join(chunks)
    assert "event: snapshot" in payload
    assert "event: stream.timeout" in payload
    assert "stream_timeout_budget_exhausted" in payload
