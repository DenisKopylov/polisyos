"""Opt-in races on a dedicated disposable PostgreSQL control store."""

from __future__ import annotations

import importlib
import os
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import polisyos.runtime.http.services.control_plane_store as control_plane_store_module
from polisyos.runtime.http.services.control import ControlPlaneService
from polisyos.runtime.http.services.control_plane_store import (
    ControlJobLeaseLostError,
    ControlPlaneStore,
)
from tests.unit.runtime.http.test_control_plane_store import (
    _cancellation_proof,
    _job_creation_event,
    _job_execution_scope,
    _sql_cancel,
)

_DSN = os.getenv("POLISYOS_TEST_C57_DISPOSABLE_PG_DSN")
pytestmark = pytest.mark.skipif(not _DSN, reason="disposable PostgreSQL DSN not supplied")


@pytest.fixture(autouse=True)
def _isolate_c57_postgres_schema(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    dsn = _DSN
    if not dsn:
        yield
        return

    from tests._helpers.runtime_http import isolated_postgres_schema_dsn

    with isolated_postgres_schema_dsn(dsn, schema_prefix="c57") as (_, scoped_dsn):
        monkeypatch.setitem(globals(), "_DSN", scoped_dsn)
        yield


def _await_postgres_lock_wait(pid: int) -> None:
    """Observe the contender's actual PostgreSQL lock wait, not elapsed time."""
    psycopg = importlib.import_module("psycopg")
    deadline = time.monotonic() + 10
    with psycopg.connect(_DSN, autocommit=True) as conn, conn.cursor() as cursor:
        while time.monotonic() < deadline:
            cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (pid,))
            row = cursor.fetchone()
            if row is not None and row[0] == "Lock":
                return
            time.sleep(0.01)
    raise AssertionError("PostgreSQL contender did not expose the expected lock wait")


def _capture_contender_pid(store, started, pid_list) -> None:
    """Observe the actual transaction-bound backend before the competing read."""
    original_fetchone = store._fetchone

    def fetchone(sql, params):
        if not started.is_set():
            cursor = getattr(store._human_decision_transaction, "postgres_cursor", None)
            if cursor is not None:
                cursor.execute("SELECT pg_backend_pid()")
                pid_list.append(int(cursor.fetchone()[0]))
                started.set()
        return original_fetchone(sql, params)

    store._fetchone = fetchone


def _hold_cancel_before_commit(store, entered, release) -> None:
    """Pause the real cancellation transaction without wrapping it in another."""
    original_emit = store._emit_job_outbox_event

    def emit(**kwargs):
        original_emit(**kwargs)
        if kwargs["event_type"] == "job_cancelled":
            entered.set()
            assert release.wait(10)

    store._emit_job_outbox_event = emit


def _hold_completion_before_commit(
    store: ControlPlaneStore, entered: threading.Event, release: threading.Event
) -> None:
    original_emit = store._emit_job_outbox_event

    def emit(**kwargs):
        original_emit(**kwargs)
        if kwargs["event_type"] == "job_completed":
            entered.set()
            assert release.wait(10)

    store._emit_job_outbox_event = emit


def _job(
    store: ControlPlaneStore,
    *,
    tenant_id: str = "tenant-b",
    cell_id: str = "cell-b",
    actor_subject: str = "denis",
    actor_roles: tuple[str, ...] | None = None,
    kind: str = "workflow_run",
    run_id: str | None = None,
    served_by: ControlPlaneService | None = None,
):
    suffix = uuid.uuid4().hex
    job_id = f"job_c57_{suffix}"
    job_run_id = run_id or f"run_c57_{suffix}"
    execution_scope = _job_execution_scope()
    execution_scope.update(
        {
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "actor_subject": actor_subject,
        }
    )
    if actor_roles is not None:
        execution_scope["actor_roles"] = list(actor_roles)
    creation = _job_creation_event(execution_scope=execution_scope)
    creation["job_id"] = job_id
    creation["job_kind"] = kind
    creation["run_id"] = job_run_id
    creation["submitted_by"] = actor_subject
    if served_by is not None:
        payload = served_by._put_json_artifact(
            {"run_id": job_run_id, "job_id": job_id, "kind": kind},
            kind="runtime.control_job_payload",
            schema_name="polisyos.runtime.ControlJobPayload",
        )
        policy = served_by.execution_policy_resolver.resolve(requested_profile="dev")
        creation["payload_ref"] = payload
        creation["capability_manifest_ref"] = served_by._persist_capability_manifest(
            policy=policy,
            job_id=job_id,
            run_id=job_run_id,
            pipeline_id=None,
            payload_ref=payload,
        )
    return store.create_job(
        job_id=job_id,
        kind=kind,
        run_id=job_run_id,
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={"candidate": True},
        capability_manifest_ref=str(creation["capability_manifest_ref"]),
        payload_ref=str(creation["payload_ref"]),
        submitted_by=actor_subject,
        creation_event_payload=creation,
    )


def _stores(tmp_path: Path) -> tuple[ControlPlaneStore, ControlPlaneStore]:
    assert _DSN
    # The explicit variable must identify a dedicated disposable test database.
    return (
        ControlPlaneStore(backend="postgres", sqlite_path=tmp_path / "unused", postgres_dsn=_DSN),
        ControlPlaneStore(backend="postgres", sqlite_path=tmp_path / "unused", postgres_dsn=_DSN),
    )


def test_pg_pending_cancel_persists_without_a_lease_owner(tmp_path: Path) -> None:
    store, _ = _stores(tmp_path)
    job = _job(store)
    proof = _cancellation_proof(job.job_id, operation_id="pg-pending-cancel")

    cancelled = _sql_cancel(
        store,
        job_id=job.job_id,
        authorization_proof=proof,
        operation_id="pg-pending-cancel",
    )

    assert cancelled.state == "cancelled"
    verified = store.get_cancelled_job_verified_record(job.job_id)
    assert verified.state == "cancelled"
    assert verified.lease_owner is None
    assert verified.progress["cancellation"]["expected_lease_owner"] is None
    late_lease = store.lease_next_job(worker_id="late-worker")
    assert late_lease is None or late_lease.job_id != job.job_id


@pytest.mark.parametrize("first", ["progress", "cancel"])
def test_pg_progress_cancel_serializes_without_losing_cancellation_or_prior_progress(
    tmp_path: Path, first: str
) -> None:
    owner, contender = _stores(tmp_path)
    job = _job(owner)
    leased = owner.lease_next_job(worker_id="race-owner", lease_seconds=60)
    assert leased is not None and leased.job_id == job.job_id
    proof = _cancellation_proof(
        job.job_id,
        operation_id="pg-cancel",
        expected_lease_owner="race-owner",
        expected_attempt=leased.attempt,
    )
    first_holds_row = threading.Event()
    second_started = threading.Event()
    second_pid: list[int] = []
    release = threading.Event()

    def cancel(store: ControlPlaneStore):
        return _sql_cancel(
            store,
            job_id=job.job_id,
            authorization_proof=proof,
            operation_id="pg-cancel",
            expected_lease_owner="race-owner",
            expected_attempt=leased.attempt,
        )

    if first == "cancel":
        _hold_cancel_before_commit(owner, first_holds_row, release)
    _capture_contender_pid(contender, second_started, second_pid)

    def run_first():
        if first == "cancel":
            return cancel(owner)
        with owner._job_transaction():  # noqa: SLF001
            owner.upsert_progress(job_id=job.job_id, progress={"marker": "before-cancel"})
            first_holds_row.set()
            assert release.wait(10)
        return None

    def run_second():
        if first == "progress":
            return cancel(contender)
        with pytest.raises(ControlJobLeaseLostError):
            contender.upsert_progress(job_id=job.job_id, progress={"marker": "after-cancel"})
        return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(run_first)
        assert first_holds_row.wait(10)
        second_future = pool.submit(run_second)
        try:
            assert second_started.wait(10)
            _await_postgres_lock_wait(second_pid[0])
        finally:
            release.set()
        first_future.result(timeout=10)
        second_future.result(timeout=10)

    result = contender.get_cancelled_job_verified_record(job.job_id)
    assert result.state == "cancelled"
    assert result.progress["cancellation"]["operation_id"] == "pg-cancel"
    if first == "progress":
        assert result.progress["marker"] == "before-cancel"
    else:
        assert result.progress.get("marker") != "after-cancel"


def test_pg_identical_cancel_retry_reconciles_the_committed_winner(tmp_path: Path) -> None:
    owner, contender = _stores(tmp_path)
    job = _job(owner)
    leased = owner.lease_next_job(worker_id="retry-owner", lease_seconds=60)
    assert leased is not None and leased.job_id == job.job_id
    proof = _cancellation_proof(
        job.job_id,
        operation_id="pg-retry",
        expected_lease_owner="retry-owner",
        expected_attempt=leased.attempt,
    )
    written = threading.Event()
    second_started = threading.Event()
    second_pid: list[int] = []
    release = threading.Event()

    def cancel(store: ControlPlaneStore):
        return _sql_cancel(
            store,
            job_id=job.job_id,
            authorization_proof=proof,
            operation_id="pg-retry",
            expected_lease_owner="retry-owner",
            expected_attempt=leased.attempt,
        )

    _hold_cancel_before_commit(owner, written, release)
    _capture_contender_pid(contender, second_started, second_pid)

    def first():
        return cancel(owner)

    def second():
        return cancel(contender)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(first)
        assert written.wait(10)
        second_future = pool.submit(second)
        try:
            assert second_started.wait(10)
            _await_postgres_lock_wait(second_pid[0])
        finally:
            release.set()
        assert first_future.result(timeout=10).state == "cancelled"
        assert second_future.result(timeout=10).state == "cancelled"
    assert contender.get_cancelled_job_verified_record(job.job_id).state == "cancelled"


@pytest.mark.parametrize("first", ["complete", "cancel"])
def test_pg_completion_and_cancellation_use_one_row_first_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    pg_catalog_runtime_api_env: dict[str, Any],
) -> None:
    import json

    from polisyos.core.artifacts import artifact_manifest_profile_sha256
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.security.identity import PolicyOSRole
    from polisyos.runtime.http.authorization import DeploymentPrincipalGrantResolver
    from polisyos.runtime.http.permissions import RuntimePermission
    from polisyos.runtime.http.services.control_plane_store import (
        GenericModelInputEvaluationFrontierValue,
    )
    from polisyos.runtime.http.services.control_worker import ControlWorker
    from polisyos.runtime.quality.acquisition_evaluation import (
        GenericModelInputEvaluationBasisV1,
    )
    from tests.unit.runtime.http import (
        test_control_plane_store_evaluation_frontier as frontier_helpers,
    )
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _AllowOPA,
        _build_secure_client,
        _claims,
        _fixture_bearer,
    )

    assert _DSN is not None
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "postgres")
    monkeypatch.setenv("POLISYOS_CONTROL_POSTGRES_DSN", _DSN)
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "unused.sqlite3"))

    api_inputs = pg_catalog_runtime_api_env
    tenant_id = api_inputs["tenant_a"]
    other_tenant_id = api_inputs["tenant_b"]
    client, cell, provider = _build_secure_client(
        api_inputs,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=False,
    )
    bearer = _fixture_bearer(f"pg-terminal-race-{uuid.uuid4().hex}")
    claims = _claims(
        tenant_id=tenant_id,
        cell_id=cell.cell_id,
        jti=f"jwt-pg-terminal-race-{uuid.uuid4().hex}",
        roles=frozenset({PolicyOSRole.ADMIN}),
    )
    provider.put_claim(bearer, claims)
    client.app.state.runtime_deployment_principal_grants = DeploymentPrincipalGrantResolver(
        (
            (
                (claims.iss, claims.aud, claims.sub, tenant_id, cell.cell_id),
                (RuntimePermission.JOBS_CANCEL, RuntimePermission.RUNS_VIEW),
            ),
        )
    )
    base_headers = {
        "Authorization": f"Bearer {bearer}",
        "X-Tenant-ID": tenant_id,
    }
    cancel_request_id = f"c57-cancel-{uuid.uuid4().hex}"
    status_request_id = f"c57-status-{uuid.uuid4().hex}"
    operation_id = f"pg-terminal-race-{uuid.uuid4().hex}"
    lease_owner = "terminal-race-owner"

    with client:
        service = client.app.state.runtime_container.control_service
        assert service is not None
        maintenance_worker = service._worker
        assert isinstance(maintenance_worker, ControlWorker)
        assert maintenance_worker._handler is None
        assert maintenance_worker._maintenance_callback == (
            service._run_external_control_worker_maintenance
        )
        assert maintenance_worker._thread is not None and maintenance_worker._thread.is_alive()
        assert service.execution_policy_resolver.default_profile == "dev"
        assert service.execution_policy_resolver.worker_backend == "external"
        assert service.execution_policy_resolver.state_store_backend == "postgres"
        assert service.execution_policy_resolver.postgres_dsn == _DSN
        client.app.state.control_job_cancellation_rollout_enabled = True

        guarded_store = service._control_store
        owner = guarded_store._target
        assert isinstance(owner, ControlPlaneStore)
        assert owner.backend == "postgres"
        assert (
            client.app.state.runtime_container.runtime_api_context.debug._producer_control_job_store
            is guarded_store
        )
        contender = ControlPlaneStore(
            backend="postgres",
            sqlite_path=tmp_path / "unused-contender.sqlite3",
            postgres_dsn=_DSN,
        )

        cas_run_id = f"run_c57_frontier_{uuid.uuid4().hex}"
        actor_roles = tuple(role.value for role in claims.roles)
        source_job = _job(
            owner,
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
            actor_subject=claims.sub,
            actor_roles=actor_roles,
            kind="natural_language_run",
            run_id=cas_run_id,
        )
        queued_source = owner.get_job(source_job.job_id)
        assert queued_source is not None
        assert (queued_source.state, queued_source.attempt, queued_source.lease_owner) == (
            "pending",
            0,
            None,
        )
        assert maintenance_worker.dispatch_once() is False
        assert owner.get_job(source_job.job_id) == queued_source
        assert owner.list_worker_leases(active_only=True) == []
        source_worker = f"terminal-race-source-{uuid.uuid4().hex}"
        source_lease = owner.lease_next_job(worker_id=source_worker, lease_seconds=60)
        assert source_lease is not None and source_lease.job_id == source_job.job_id
        with owner.job_execution_fence(
            job_id=source_job.job_id,
            worker_id=source_worker,
            attempt=source_lease.attempt,
        ):
            owner.complete_job(job_id=source_job.job_id, run_id=cas_run_id, progress={})

        frontier_key_type = frontier_helpers.store_module.GenericModelInputEvaluationFrontierKey
        frontier_key = frontier_key_type(
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
            source_job_id=source_job.job_id,
            design_problem_ref=frontier_helpers._sha("design"),
            candidate_id="candidate-a",
        )

        def persist_scoped_basis(basis):
            fields = basis.model_dump(mode="python", exclude={"content_hash"})
            fields.update(tenant_id=tenant_id, cell_id=cell.cell_id, run_id=cas_run_id)
            scoped_basis = frontier_helpers._rehash_generic_model_record(type(basis), fields)
            return scoped_basis, frontier_helpers._generic_persist_record(tmp_path, scoped_basis)

        def persist_scoped_decision(decision):
            fields = decision.model_dump(mode="python", exclude={"content_hash"})
            fields["run_id"] = cas_run_id
            scoped_decision = frontier_helpers._rehash_generic_model_record(type(decision), fields)
            return scoped_decision, frontier_helpers._generic_persist_record(
                tmp_path, scoped_decision
            )

        seed_job = _job(
            owner,
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
            actor_subject=claims.sub,
            actor_roles=actor_roles,
            kind="acquisition",
            run_id=cas_run_id,
        )
        seed_worker = f"terminal-race-seed-{uuid.uuid4().hex}"
        seed_lease = owner.lease_next_job(worker_id=seed_worker, lease_seconds=60)
        assert seed_lease is not None and seed_lease.job_id == seed_job.job_id
        seed_evaluation = frontier_helpers._generic_selected_evaluation(
            tmp_path, action_job_id=seed_job.job_id, suffix="terminal-race-seed"
        )
        raw_seed_basis, _ = frontier_helpers._generic_basis(
            tmp_path,
            source_job_id=source_job.job_id,
            action_job_id=seed_job.job_id,
            selected_evaluation=seed_evaluation,
            role="evaluated",
        )
        seed_basis, seed_basis_ref = persist_scoped_basis(raw_seed_basis)
        raw_seed_decision, _ = frontier_helpers._generic_decision(
            tmp_path,
            key=frontier_key,
            action_job_id=seed_job.job_id,
            current_basis=seed_basis,
            current_basis_ref=seed_basis_ref,
            decision_kind="initial",
            comparison_result=None,
            expected_revision=0,
            expected_ref=None,
        )
        seed_decision, seed_decision_ref = persist_scoped_decision(raw_seed_decision)
        seed_value = GenericModelInputEvaluationFrontierValue(
            basis_ref=seed_basis_ref,
            basis_content_hash=seed_basis.content_hash,
            selected_evaluation=seed_evaluation,
            selection_decision_ref=seed_decision_ref,
        )
        seed_frontier_cas = frontier_helpers._generic_cas(
            key=frontier_key,
            action_job_id=seed_job.job_id,
            decision=seed_decision,
            decision_ref=seed_decision_ref,
            current_basis=seed_basis,
            replacement_basis=seed_basis,
            replacement=seed_value,
            expected_revision=0,
            expected_ref=None,
        )
        with owner.job_execution_fence(
            job_id=seed_job.job_id,
            worker_id=seed_worker,
            attempt=seed_lease.attempt,
        ):
            owner.complete_job(
                job_id=seed_job.job_id,
                run_id=cas_run_id,
                progress={},
                generic_model_input_frontier_cas=seed_frontier_cas,
            )
        frontier_before = owner.read_generic_model_input_frontier(frontier_key)
        assert frontier_before is not None and frontier_before.revision == 1

        psycopg = importlib.import_module("psycopg")
        frontier_sql_key = (
            tenant_id,
            cell.cell_id,
            source_job.job_id,
            frontier_key.design_problem_ref,
            frontier_key.candidate_id,
            frontier_key.family,
        )

        def persisted_frontier_sql_snapshot():
            with psycopg.connect(_DSN, autocommit=True) as conn, conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT revision, frontier_ref
                    FROM runtime_generic_model_input_evaluation_frontier_heads
                    WHERE tenant_id = %s AND cell_id = %s AND source_job_id = %s
                      AND design_problem_ref = %s AND candidate_id = %s AND family = %s
                    """,
                    frontier_sql_key,
                )
                head = cursor.fetchone()
                cursor.execute(
                    """
                    SELECT revision, frontier_ref, basis_ref_json, basis_content_hash,
                           selected_evaluation_json, selected_evaluation_content_hash,
                           selection_decision_ref_json
                    FROM runtime_generic_model_input_evaluation_frontier_versions
                    WHERE tenant_id = %s AND cell_id = %s AND source_job_id = %s
                      AND design_problem_ref = %s AND candidate_id = %s AND family = %s
                    ORDER BY revision
                    """,
                    frontier_sql_key,
                )
                versions = tuple(cursor.fetchall())
                cursor.execute(
                    """
                    SELECT action_job_id, run_id, attempt, decision_content_hash,
                           frontier_revision, frontier_ref
                    FROM runtime_generic_model_input_evaluation_uses
                    WHERE tenant_id = %s AND cell_id = %s AND source_job_id = %s
                      AND design_problem_ref = %s AND candidate_id = %s AND family = %s
                    ORDER BY action_job_id
                    """,
                    frontier_sql_key,
                )
                uses = tuple(cursor.fetchall())
            return {"head": head, "versions": versions, "uses": uses}

        sql_frontier_before = persisted_frontier_sql_snapshot()
        assert sql_frontier_before["head"] == (1, frontier_before.frontier_ref)
        assert tuple(row[0] for row in sql_frontier_before["versions"]) == (1,)
        assert {row[0] for row in sql_frontier_before["uses"]} == {seed_job.job_id}

        cas_readback = FileSystemCAS(tmp_path / "generic-frontier-artifacts")
        selected_basis_bytes_before = cas_readback.get_bytes(frontier_before.basis_ref)
        selected_basis_manifest_before = cas_readback.get_manifest(frontier_before.basis_ref)
        assert (
            artifact_manifest_profile_sha256(selected_basis_manifest_before)
            == frontier_before.basis_ref.manifest_profile_sha256
        )
        assert (
            GenericModelInputEvaluationBasisV1.model_validate_json(selected_basis_bytes_before)
            == seed_basis
        )

        job = _job(
            owner,
            tenant_id=tenant_id,
            cell_id=cell.cell_id,
            actor_subject=claims.sub,
            actor_roles=actor_roles,
            kind="acquisition",
            run_id=cas_run_id,
            served_by=service,
        )
        leased = owner.lease_next_job(worker_id=lease_owner, lease_seconds=60)
        assert leased is not None and leased.job_id == job.job_id
        assert leased.lease_owner == lease_owner
        lease_attempt = leased.attempt

        target_evaluation = frontier_helpers._generic_selected_evaluation(
            tmp_path, action_job_id=job.job_id, suffix="terminal-race-target"
        )
        raw_current_basis, _ = frontier_helpers._generic_basis(
            tmp_path,
            source_job_id=source_job.job_id,
            action_job_id=job.job_id,
            selected_evaluation=target_evaluation,
            role="prospective",
        )
        current_basis, current_basis_ref = persist_scoped_basis(raw_current_basis)
        raw_decision, _ = frontier_helpers._generic_decision(
            tmp_path,
            key=frontier_key,
            action_job_id=job.job_id,
            current_basis=current_basis,
            current_basis_ref=current_basis_ref,
            decision_kind="comparison",
            comparison_result="different",
            expected_revision=frontier_before.revision,
            expected_ref=frontier_before.frontier_ref,
            prior_basis_ref=frontier_before.basis_ref,
            prior_evaluation=frontier_before.selected_evaluation,
        )
        decision, decision_ref = persist_scoped_decision(raw_decision)
        raw_replacement_basis, _ = frontier_helpers._generic_basis(
            tmp_path,
            source_job_id=source_job.job_id,
            action_job_id=job.job_id,
            selected_evaluation=target_evaluation,
            role="evaluated",
            prospective_basis_ref=current_basis_ref,
            comparison_decision_ref=decision_ref,
        )
        replacement_basis, replacement_basis_ref = persist_scoped_basis(raw_replacement_basis)
        replacement_value = GenericModelInputEvaluationFrontierValue(
            basis_ref=replacement_basis_ref,
            basis_content_hash=replacement_basis.content_hash,
            selected_evaluation=target_evaluation,
            selection_decision_ref=decision_ref,
        )
        late_frontier_cas = frontier_helpers._generic_cas(
            key=frontier_key,
            action_job_id=job.job_id,
            decision=decision,
            decision_ref=decision_ref,
            current_basis=current_basis,
            replacement_basis=replacement_basis,
            replacement=replacement_value,
            expected_revision=frontier_before.revision,
            expected_ref=frontier_before.frontier_ref,
        )
        url = f"/api/v1/control/jobs/{job.job_id}"
        cancel_url = f"{url}/cancel"
        cancel_headers = {**base_headers, "X-Request-ID": cancel_request_id}
        status_headers = {**base_headers, "X-Request-ID": status_request_id}
        cancel_body = {
            "operation_id": operation_id,
            "expected_lease_owner": lease_owner,
            "expected_attempt": lease_attempt,
        }

        written = threading.Event()
        second_started = threading.Event()
        second_pid: list[int] = []
        release = threading.Event()
        if first == "cancel":
            _hold_cancel_before_commit(owner, written, release)
            _capture_contender_pid(contender, second_started, second_pid)
        else:
            _hold_completion_before_commit(contender, written, release)
            _capture_contender_pid(owner, second_started, second_pid)

        def post_cancel():
            return client.post(cancel_url, headers=cancel_headers, json=cancel_body)

        def winner():
            if first == "cancel":
                return post_cancel()
            with contender.job_execution_fence(
                job_id=job.job_id,
                worker_id=lease_owner,
                attempt=lease_attempt,
            ):
                return contender.complete_job(
                    job_id=job.job_id,
                    run_id=cas_run_id,
                    progress={"attempt_result": "synthetic-worker-result"},
                    generic_model_input_frontier_cas=late_frontier_cas,
                    expected_lease_owner=lease_owner,
                    expected_attempt=lease_attempt,
                )

        def loser():
            if first == "cancel":
                with (
                    contender.job_execution_fence(
                        job_id=job.job_id,
                        worker_id=lease_owner,
                        attempt=lease_attempt,
                    ),
                    pytest.raises(ControlJobLeaseLostError),
                ):
                    contender.complete_job(
                        job_id=job.job_id,
                        run_id=cas_run_id,
                        progress={"attempt_result": "late-worker-result"},
                        generic_model_input_frontier_cas=late_frontier_cas,
                        expected_lease_owner=lease_owner,
                        expected_attempt=lease_attempt,
                    )
                return "stale_attempt_rejected"
            return post_cancel()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_future = pool.submit(winner)
            assert written.wait(10)
            second_future = pool.submit(loser)
            try:
                assert second_started.wait(10)
                _await_postgres_lock_wait(second_pid[0])
            finally:
                release.set()
            first_result = first_future.result(timeout=10)
            second_result = second_future.result(timeout=10)

        if first == "cancel":
            cancel_response = first_result
            stale_attempt_outcome = second_result
            assert stale_attempt_outcome == "stale_attempt_rejected"
            assert cancel_response.status_code == 200, cancel_response.text
            assert cancel_response.json()["state"] == "cancelled"
        else:
            cancel_response = second_result
            stale_attempt_outcome = "cancel_conflict_after_completion"
            assert first_result is None
            assert cancel_response.status_code == 409, cancel_response.text
            assert cancel_response.json()["code"] == "control_job_cancellation_conflict"
        cancel_response_body = cancel_response.json()
        if cancel_response.status_code == 200:
            assert cancel_response_body["meta"]["request_id"] == cancel_request_id
            assert cancel_response_body["physical_stop_status"] == "not_established"
        else:
            assert cancel_response_body["request_id"] == cancel_request_id

        status_response = client.get(url, headers=status_headers)
        assert status_response.status_code == 200, status_response.text
        status_payload = status_response.json()
        assert status_payload["meta"]["request_id"] == status_request_id

        readback_store = contender
        frontier_after = readback_store.read_generic_model_input_frontier(frontier_key)
        assert frontier_after is not None
        sql_frontier_after = persisted_frontier_sql_snapshot()
        cas_readback_after = FileSystemCAS(tmp_path / "generic-frontier-artifacts")
        selected_basis_bytes_after = cas_readback_after.get_bytes(frontier_after.basis_ref)
        selected_basis_manifest_after = cas_readback_after.get_manifest(frontier_after.basis_ref)
        assert (
            artifact_manifest_profile_sha256(selected_basis_manifest_after)
            == frontier_after.basis_ref.manifest_profile_sha256
        )
        readback_basis = GenericModelInputEvaluationBasisV1.model_validate_json(
            selected_basis_bytes_after
        )
        readback_use = readback_store.get_generic_model_input_use(
            key=frontier_key, action_job_id=job.job_id
        )
        if first == "cancel":
            assert frontier_after == frontier_before
            assert sql_frontier_after == sql_frontier_before
            assert readback_use is None
            assert frontier_after.basis_ref == frontier_before.basis_ref
            assert selected_basis_bytes_after == selected_basis_bytes_before
            assert readback_basis == seed_basis
        else:
            assert frontier_after.revision == 2
            assert frontier_after.frontier_ref != frontier_before.frontier_ref
            assert frontier_after.selected_evaluation == target_evaluation
            assert sql_frontier_after["head"] == (2, frontier_after.frontier_ref)
            assert tuple(row[0] for row in sql_frontier_after["versions"]) == (1, 2)
            assert {row[0] for row in sql_frontier_after["uses"]} == {
                seed_job.job_id,
                job.job_id,
            }
            assert readback_use is not None
            assert readback_use.frontier_ref == frontier_after.frontier_ref
            assert readback_use.decision_ref == decision_ref
            assert readback_use.attempt == lease_attempt
            assert readback_basis == replacement_basis
            assert selected_basis_bytes_after != selected_basis_bytes_before
        with psycopg.connect(_DSN, autocommit=True) as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT event_id, event_type, payload_json
                FROM control_job_events
                WHERE job_id = %s AND event_type IN (%s, %s)
                ORDER BY event_id
                """,
                (job.job_id, "job_completed", "job_cancelled"),
            )
            terminal_event_rows = tuple(cursor.fetchall())
            cursor.execute(
                """
                SELECT event_id, topic, event_key, payload_json
                FROM control_outbox_events
                WHERE job_id = %s AND topic IN (%s, %s)
                ORDER BY created_at, event_id
                """,
                (job.job_id, "control.job.completed", "control.job.cancelled"),
            )
            terminal_outbox_rows = tuple(cursor.fetchall())
            cursor.execute(
                "SELECT state, lease_owner, attempt FROM control_jobs WHERE job_id = %s",
                (job.job_id,),
            )
            sql_job_row = cursor.fetchone()
            cursor.execute(
                "SELECT progress_json FROM control_job_progress WHERE job_id = %s",
                (job.job_id,),
            )
            sql_progress_row = cursor.fetchone()

        assert len(terminal_event_rows) == 1
        assert len(terminal_outbox_rows) == 1
        assert sql_job_row is not None and sql_progress_row is not None
        terminal_event_type = terminal_event_rows[0][1]
        terminal_event_payload = json.loads(terminal_event_rows[0][2])
        terminal_outbox_topic = terminal_outbox_rows[0][1]
        terminal_outbox_payload = json.loads(terminal_outbox_rows[0][3])
        sql_job_state, sql_lease_owner, sql_attempt = sql_job_row
        sql_progress = json.loads(sql_progress_row[0])

        expected_state = "cancelled" if first == "cancel" else "completed"
        expected_event_type = "job_cancelled" if first == "cancel" else "job_completed"
        expected_outbox_topic = (
            "control.job.cancelled" if first == "cancel" else "control.job.completed"
        )
        assert status_payload["state"] == expected_state
        assert sql_job_state == expected_state
        assert sql_attempt == lease_attempt
        assert sql_lease_owner is None
        assert terminal_event_type == expected_event_type
        assert terminal_outbox_topic == expected_outbox_topic
        if first == "cancel":
            assert terminal_event_payload["cancelled_lease_owner"] == lease_owner
            assert terminal_event_payload["cancelled_attempt"] == lease_attempt
            assert terminal_outbox_payload["physical_stop_status"] == "not_established"
            assert sql_progress["cancellation"]["physical_stop_status"] == "not_established"
            assert "generic_model_input_current_use" not in terminal_event_payload
            assert "progress" not in terminal_outbox_payload
            assert "generic_model_input_current_use" not in terminal_outbox_payload
            assert "generic_model_input_current_use" not in sql_progress
            physical_stop_status = status_payload["physical_stop_status"]
            assert physical_stop_status == "not_established"
            assert status_payload["cancellation_disposition"] == "publication_fenced"
            completion_result_marker = sql_progress.get("attempt_result")
            assert completion_result_marker is None
            for observed in (
                sql_progress,
                status_payload,
                terminal_event_payload,
                terminal_outbox_payload,
            ):
                serialized = json.dumps(observed)
                assert '"attempt_result"' not in serialized
                assert "synthetic-worker-result" not in serialized
                assert "late-worker-result" not in serialized
        else:
            assert terminal_event_payload["lease_owner"] == lease_owner
            assert terminal_event_payload["attempt"] == lease_attempt
            assert terminal_outbox_payload["lease_owner"] == lease_owner
            assert terminal_outbox_payload["attempt"] == lease_attempt
            assert terminal_event_payload["generic_model_input_current_use"]["frontier_ref"] == (
                frontier_after.frontier_ref
            )
            assert (
                terminal_outbox_payload["progress"]["generic_model_input_current_use"][
                    "frontier_ref"
                ]
                == frontier_after.frontier_ref
            )
            completion_result_marker = terminal_outbox_payload["progress"]["attempt_result"]
            assert completion_result_marker == "synthetic-worker-result"
            assert sql_progress["attempt_result"] == completion_result_marker
            physical_stop_status = status_payload.get("physical_stop_status")
            assert physical_stop_status is None

        cancel_http_status = cancel_response.status_code
        status_http_status = status_response.status_code
        captured_timeline = {
            "job_id": job.job_id,
            "first_terminal_writer": first,
            "request_ids": {
                "cancel": cancel_request_id,
                "status": status_request_id,
            },
            "lease_owner": lease_owner,
            "lease_attempt": lease_attempt,
            "cancel_http_status": cancel_http_status,
            "status_http_status": status_http_status,
            "status_state": status_payload["state"],
            "physical_stop_status": physical_stop_status,
            "sql_state": sql_job_state,
            "sql_lease_owner": sql_lease_owner,
            "sql_attempt": sql_attempt,
            "terminal_event_type": terminal_event_type,
            "terminal_outbox_topic": terminal_outbox_topic,
            "completion_result_marker": completion_result_marker,
            "late_attempt_outcome": stale_attempt_outcome,
            "frontier_revision_before": frontier_before.revision,
            "frontier_revision_after": frontier_after.revision,
            "frontier_ref_before": frontier_before.frontier_ref,
            "frontier_ref_after": frontier_after.frontier_ref,
            "frontier_sql_unchanged": sql_frontier_before == sql_frontier_after,
            "frontier_use_action_job_id": (
                readback_use.action_job_id if readback_use is not None else None
            ),
        }
        assert captured_timeline["job_id"] == job.job_id
        assert captured_timeline["frontier_revision_after"] == (1 if first == "cancel" else 2)
        assert captured_timeline["frontier_sql_unchanged"] is (first == "cancel")


@pytest.mark.parametrize("advance_seconds", [1, 3])
def test_pg_renewal_uses_time_after_contended_row_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, advance_seconds: int
) -> None:
    owner, contender = _stores(tmp_path)
    job = _job(owner)
    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(control_plane_store_module, "_utc_now", lambda: now)
    worker_id = f"pg-renew-{job.job_id}"
    leased = owner.lease_next_job(worker_id=worker_id, lease_seconds=2)
    assert leased is not None and leased.job_id == job.job_id
    assert leased.lease_expires_at == now + timedelta(seconds=2)

    started = threading.Event()
    pids: list[int] = []
    _capture_contender_pid(contender, started, pids)
    psycopg = importlib.import_module("psycopg")
    with psycopg.connect(_DSN) as blocker, blocker.cursor() as cursor:
        cursor.execute(
            "SELECT job_id FROM control_jobs WHERE job_id = %s FOR UPDATE", (job.job_id,)
        )
        assert cursor.fetchone() == (job.job_id,)
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(
                contender.renew_job_lease,
                job_id=job.job_id,
                worker_id=worker_id,
                expected_attempt=leased.attempt,
                lease_seconds=10,
            )
            try:
                assert started.wait(5)
                _await_postgres_lock_wait(pids[0])
                now += timedelta(seconds=advance_seconds)
            finally:
                blocker.rollback()
            assert pending.result(timeout=5) is (advance_seconds == 1)

    current = owner.get_job(job.job_id)
    assert current is not None
    assert current.lease_expires_at == (
        now + timedelta(seconds=10) if advance_seconds == 1 else leased.lease_expires_at
    )
