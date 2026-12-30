"""Opt-in PostgreSQL mixed worker and cancellation rehearsal."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import stat
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tools.devx.workspace import core_runtime_control_rehearsal as rehearsal

DISPOSABLE_POSTGRES_DSN_ENV = "POLISYOS_TEST_C57_DISPOSABLE_PG_DSN"
SOURCE_REVISION_ENV = "POLISYOS_TEST_C57_SOURCE_REVISION"
RUNTIME_MANIFEST_DIGEST_ENV = "POLISYOS_TEST_1011_RUNTIME_MANIFEST_DIGEST"
RUNTIME_PROFILE_ROOT_ENV = "POLISYOS_TEST_1011_RUNTIME_PROFILE_ROOT"
_SCHEMA_PROFILE = "rehearsal10"
_RUN_IDENTITY = "block10-local-profile"
_SEED = 1015
_RESTART_LOCK_ENV = "POLISYOS_TEST_1011_RESTART_LOCK_PID"

pytestmark = pytest.mark.skipif(
    not os.getenv(DISPOSABLE_POSTGRES_DSN_ENV),
    reason=f"{DISPOSABLE_POSTGRES_DSN_ENV} is not set",
)


def _cas_tree_snapshot(root: Path) -> tuple[frozenset[str], dict[str, tuple[int, int, str]]]:
    """Read the complete regular-file and directory shape below one CAS root."""

    directories: set[str] = set()
    files: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise AssertionError(f"symlink found under CAS root: {relative}")
        if stat.S_ISDIR(info.st_mode):
            directories.add(relative)
            continue
        if not stat.S_ISREG(info.st_mode):
            raise AssertionError(f"non-regular member found under CAS root: {relative}")
        payload = path.read_bytes()
        files[relative] = (
            stat.S_IMODE(info.st_mode),
            info.st_size,
            hashlib.sha256(payload).hexdigest(),
        )
    return frozenset(directories), files


def _job_publication_snapshot(store: Any, job_id: str) -> dict[str, Any]:
    """Read one job, its lifecycle events, its outbox rows, and selected result."""

    job = store.get_job(job_id)
    assert job is not None
    event_rows = store._fetchall(
        """
        SELECT event_type, payload_json
        FROM control_job_events
        WHERE job_id = ?
        ORDER BY event_id ASC
        """,
        (job_id,),
    )
    outbox_rows = store._fetchall(
        """
        SELECT topic, event_key, payload_json
        FROM control_outbox_events
        WHERE job_id = ?
        ORDER BY created_at ASC, event_id ASC
        """,
        (job_id,),
    )
    return {
        "state": job.state,
        "lease_owner": job.lease_owner,
        "attempt": job.attempt,
        "progress": dict(job.progress),
        "receipt": job.progress.get("runtime_control_rehearsal_receipt"),
        "event_types": [str(row["event_type"]) for row in event_rows],
        "event_payloads": [json.loads(str(row["payload_json"])) for row in event_rows],
        "outbox_topics": [str(row["topic"]) for row in outbox_rows],
        "outbox_event_keys": [row["event_key"] for row in outbox_rows],
        "outbox_payloads": [json.loads(str(row["payload_json"])) for row in outbox_rows],
    }


def _interrupt_cancelled_readback(store: Any, job_id: str, blocker_pid: int) -> None:
    """Hold a real cancelled-job read at the disposable cluster's restart barrier."""
    import psycopg

    before = store._fetchone(
        """
        SELECT pg_postmaster_start_time() AS started, current_database() AS db
        FROM pg_locks
        WHERE locktype = 'advisory' AND granted AND mode = 'ExclusiveLock'
          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND classid = 0 AND objid = 101101 AND objsubid = 1 AND pid = ?
        """,
        (blocker_pid,),
    )
    assert before is not None, "restart barrier is absent from the selected database"
    blocked_connection = None
    try:
        with store._postgres_cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '60s'")
            cursor.execute("SET LOCAL application_name = 'mixed-cancelled-readback'")
            blocked_connection = cursor.connection
            cursor.execute(
                """
                SELECT job_id, state, pg_advisory_xact_lock(101101)
                FROM control_jobs
                WHERE job_id = %s AND state = 'cancelled' AND lease_owner IS NULL
                """,
                (job_id,),
            )
    except psycopg.OperationalError:
        if blocked_connection is None or not blocked_connection.broken:
            raise
    else:
        pytest.fail("cancelled-job read returned without a database interruption")
    deadline = time.monotonic() + 30
    while True:
        try:
            after = store._fetchone(
                """
                SELECT pg_postmaster_start_time() AS started, current_database() AS db, state
                FROM control_jobs WHERE job_id = ?
                """,
                (job_id,),
            )
        except psycopg.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
            continue
        assert after is not None and after["state"] == "cancelled"
        assert after["db"] == before["db"] and after["started"] > before["started"]
        return


def test_mixed_postgres_worker_profile_refuses_cancelled_late_attempt(
    tmp_path: Path,
) -> None:
    """Run two producer-backed controls, then fence one real late CAS attempt."""

    from polisyos.common.async_tools import run_coro_sync
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobLeaseLostError,
        ControlPlaneStore,
    )
    from polisyos.runtime.http.services.control_worker import ControlWorker
    from polisyos.scientist.orchestration.engine.checkpoint import CASCheckpointHook
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from tests.unit.runtime.http.test_control_plane_store import (
        _cancellation_proof,
        _job_creation_event,
        _job_execution_scope,
        _sql_cancel,
    )
    from tools.quality.testing.stand2_workload_manifest import verify_workload_manifest

    source_revision = os.getenv(SOURCE_REVISION_ENV)
    profile_root_raw = os.getenv(RUNTIME_PROFILE_ROOT_ENV)
    assert profile_root_raw, f"{RUNTIME_PROFILE_ROOT_ENV} must identify the collected profile root"
    profile_root = Path(profile_root_raw)
    runtime_workload = verify_workload_manifest(
        profile_root,
        profile_root / "runtime-workload-manifest.json",
        expected_digest=os.getenv(RUNTIME_MANIFEST_DIGEST_ENV),
        source_root=Path(__file__).resolve(strict=True).parents[4],
    )

    manifest = rehearsal.build_control_rehearsal_manifest(
        runtime_workload=runtime_workload,
        source_revision=source_revision,
        schema_profile=_SCHEMA_PROFILE,
        seed=_SEED,
        run_identity=_RUN_IDENTITY,
    )
    rehearsal_cas_root = tmp_path / "cas"
    producer_report = rehearsal.run_postgres_control_rehearsal(
        manifest,
        cas_root=rehearsal_cas_root,
    )
    operation_reports = {str(item["label"]): item for item in producer_report["operations"]}

    empty_operation_id = manifest.operation("empty_selection_no_dispatch").operation_id
    checkpoint_operation = manifest.operation("checkpoint_commit_reply_loss")
    checkpoint_operation_id = checkpoint_operation.operation_id
    cancelled_operation = manifest.operation("cancelled_stale_attempt_refusal")
    cancellation_operation_id = cancelled_operation.operation_id
    target_job_id = cancelled_operation.job_id
    assert checkpoint_operation.job_id is not None
    assert target_job_id is not None
    assert len({empty_operation_id, checkpoint_operation_id, cancellation_operation_id}) == 3

    empty_selection_outcome = operation_reports["empty_selection_no_dispatch"]["execution_status"]
    completed_checkpoint_outcome = operation_reports["checkpoint_commit_reply_loss"][
        "execution_status"
    ]
    planned_cancel_outcome = operation_reports["cancelled_stale_attempt_refusal"][
        "execution_status"
    ]
    assert producer_report["status"] == "verified_after_reply_loss"
    assert empty_selection_outcome == "observed_no_dispatch"
    assert completed_checkpoint_outcome == "verified_after_reply_loss"
    assert planned_cancel_outcome == "not_run_in_10_15_fault_probe"
    assert producer_report["sql_readback"]["state"] == "completed"
    assert producer_report["sql_readback"]["job_id"] == checkpoint_operation.job_id
    assert producer_report["sql_readback"]["receipt"]["operation_id"] == (checkpoint_operation_id)
    assert producer_report["queue_readback"]["empty_selection_worker_state"] == "idle"
    assert producer_report["queue_readback"]["empty_selection_active_job_id"] is None
    assert producer_report["queue_readback"]["handler_calls_before_job"] == 0
    assert producer_report["sql_readback"]["attempt"] == 1
    assert producer_report["sql_readback"]["lease_owner"] is None
    assert producer_report["accepted_job_ids"] == [checkpoint_operation.job_id]
    assert producer_report["terminal_job_ids"] == [checkpoint_operation.job_id]
    assert (
        producer_report["sql_readback"]["outbox_receipt"]
        == producer_report["sql_readback"]["receipt"]
    )
    assert producer_report["cas_readback"]["status"] == "verified"
    assert producer_report["worker_process"]["reply_received"] is False

    dsn = os.environ[DISPOSABLE_POSTGRES_DSN_ENV]
    sqlite_path = tmp_path / "unused-control.sqlite3"
    worker_store: ControlPlaneStore | None = None
    cancellation_store: ControlPlaneStore | None = None
    observer_store: ControlPlaneStore | None = None
    worker: ControlWorker | None = None
    completion_gate = threading.Event()
    checkpoint_ready = threading.Event()
    attempt_completion = [False]
    handler_outcomes: queue.Queue[dict[str, Any]] = queue.Queue()

    target_run_id = f"R_control_{cancellation_operation_id[:24]}"
    consumer_worker_id = f"control-rehearsal-{cancellation_operation_id[:20]}"
    input_payload = {
        "operation_id": cancellation_operation_id,
        "manifest_digest": manifest.manifest_digest,
        "job_id": target_job_id,
        "profile": "dev",
    }

    try:
        cas = FileSystemCAS(rehearsal_cas_root)
        input_ref = cas.put_json(
            input_payload,
            PutOptions(
                kind="runtime.control_rehearsal_input",
                media_type="application/json",
            ),
        )
        payload_ref = str(input_ref.artifact_id)
        execution_scope = _job_execution_scope()
        actor_subject = execution_scope["actor_subject"]
        assert isinstance(actor_subject, str) and actor_subject
        creation_event_payload = {
            **_job_creation_event(execution_scope=execution_scope),
            "job_id": target_job_id,
            "run_id": target_run_id,
            "payload_ref": payload_ref,
            "submitted_by": actor_subject,
            "requested_execution_profile": None,
            "effective_execution_profile": "dev",
            "policy_flags": {},
            "capability_manifest_ref": None,
        }
        worker_store = ControlPlaneStore(
            backend="postgres",
            sqlite_path=sqlite_path,
            postgres_dsn=dsn,
        )
        cancellation_store = ControlPlaneStore(
            backend="postgres",
            sqlite_path=sqlite_path,
            postgres_dsn=dsn,
        )
        observer_store = ControlPlaneStore(
            backend="postgres",
            sqlite_path=sqlite_path,
            postgres_dsn=dsn,
        )
        assert worker_store is not None
        assert cancellation_store is not None
        assert observer_store is not None
        consumer_store = worker_store
        cancellation_writer = cancellation_store
        sql_observer = observer_store

        created_job = consumer_store.create_job(
            job_id=target_job_id,
            kind="workflow_run",
            run_id=target_run_id,
            pipeline_id=None,
            requested_execution_profile=None,
            effective_execution_profile="dev",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=payload_ref,
            submitted_by=actor_subject,
            creation_event_payload=creation_event_payload,
        )
        assert created_job.job_id == target_job_id
        assert created_job.run_id == target_run_id
        assert created_job.payload_ref == payload_ref

        def handle_late_job(job: Any) -> None:
            try:
                loaded_payload = json.loads(cas.get_bytes(job.payload_ref).decode("utf-8"))
                assert job.job_id == target_job_id
                assert job.run_id == target_run_id
                assert job.effective_execution_profile == "dev"
                assert job.lease_owner == consumer_worker_id
                assert loaded_payload == input_payload
                checkpoint_hook = CASCheckpointHook(
                    store=cas,
                    run_dir=rehearsal_cas_root / "checkpoint-runs" / target_run_id,
                    checkpoint_policy="strict",
                )
                state = ExperimentState(
                    run_id=target_run_id,
                    params={
                        "phase": "SIMULATION",
                        "items": [cancellation_operation_id],
                        "metrics": {"step": 1},
                        "step": 1,
                    },
                )
                checkpoint_result = run_coro_sync(
                    checkpoint_hook.on_node_complete_async(
                        state=state,
                        alias="runtime_control_rehearsal",
                        node_id="scientist.node_runtime_control_rehearsal@1.0.0",
                        completed_nodes=["runtime_control_rehearsal"],
                        workflow_id="core_runtime_control_rehearsal",
                        workflow_fingerprint=manifest.manifest_digest.removeprefix("sha256:"),
                        cache_entry_ref=None,
                    ),
                    timeout_seconds=15,
                )
                if checkpoint_result is None:
                    raise RuntimeError("rehearsal_checkpoint_not_written")
                checkpoint_ref = checkpoint_result.checkpoint_ref
                checkpoint_bytes = cas.get_bytes(checkpoint_ref)
                checkpoint_manifest = cas.get_manifest(checkpoint_ref)
                checkpoint_sha256 = "sha256:" + hashlib.sha256(checkpoint_bytes).hexdigest()
                if (
                    checkpoint_manifest.artifact_id != checkpoint_ref.artifact_id
                    or checkpoint_manifest.kind != "scientist.checkpoint"
                    or not checkpoint_ref.manifest_profile_sha256
                    or not cas.verify(checkpoint_ref).ok
                    or f"sha256:{checkpoint_manifest.integrity.sha256}" != checkpoint_sha256
                    or str(checkpoint_ref.artifact_id) != checkpoint_sha256
                ):
                    raise RuntimeError("rehearsal_checkpoint_manifest_mismatch")
                checkpoint_receipt = {
                    "schema_version": rehearsal.CONTROL_RECEIPT_SCHEMA,
                    "operation_id": cancellation_operation_id,
                    "manifest_digest": manifest.manifest_digest,
                    "checkpoint_ref": checkpoint_ref.model_dump(mode="json"),
                    "checkpoint_sha256": checkpoint_sha256,
                    "lease_attempt": job.attempt,
                }
                handler_outcomes.put(
                    {
                        "kind": "checkpoint_staged",
                        "job_id": job.job_id,
                        "run_id": job.run_id,
                        "worker_id": job.lease_owner,
                        "attempt": job.attempt,
                        "operation_id": cancellation_operation_id,
                        "manifest_digest": manifest.manifest_digest,
                        "checkpoint_ref": checkpoint_ref.model_dump(mode="json"),
                        "checkpoint_sha256": checkpoint_sha256,
                        "checkpoint_manifest_kind": checkpoint_manifest.kind,
                        "checkpoint_receipt": checkpoint_receipt,
                    }
                )
            except Exception as error:
                handler_outcomes.put(
                    {
                        "kind": "handler_error",
                        "error_type": type(error).__name__,
                        "error": str(error),
                    }
                )
                checkpoint_ready.set()
                return

            checkpoint_ready.set()
            if not completion_gate.wait(15):
                handler_outcomes.put(
                    {
                        "kind": "handler_error",
                        "error_type": "RuntimeError",
                        "error": "rehearsal_late_completion_gate_timeout",
                    }
                )
                return
            if not attempt_completion[0]:
                handler_outcomes.put({"kind": "handler_abandoned"})
                return
            try:
                consumer_store.complete_job(
                    job_id=target_job_id,
                    progress={
                        "runtime_control_rehearsal_receipt": checkpoint_receipt,
                    },
                )
            except ControlJobLeaseLostError as error:
                handler_outcomes.put(
                    {
                        "kind": "late_attempt_refused",
                        "error_type": type(error).__name__,
                        "error": str(error),
                    }
                )
            except Exception as error:
                handler_outcomes.put(
                    {
                        "kind": "late_attempt_error",
                        "error_type": type(error).__name__,
                        "error": str(error),
                    }
                )
            else:
                handler_outcomes.put({"kind": "late_attempt_unexpectedly_published"})

        worker = ControlWorker(
            store=consumer_store,
            handler=handle_late_job,
            worker_id=consumer_worker_id,
            poll_interval_s=0.05,
            lease_seconds=60,
            execution_profile="dev",
        )
        worker.start()
        assert checkpoint_ready.wait(timeout=15), "worker did not stage the third checkpoint"
        checkpoint_outcome = handler_outcomes.get(timeout=2)
        assert checkpoint_outcome["kind"] == "checkpoint_staged", checkpoint_outcome
        assert checkpoint_outcome["job_id"] == target_job_id
        assert checkpoint_outcome["run_id"] == target_run_id
        assert checkpoint_outcome["worker_id"] == consumer_worker_id
        assert checkpoint_outcome["attempt"] == 1
        assert checkpoint_outcome["operation_id"] == cancellation_operation_id
        assert checkpoint_outcome["manifest_digest"] == manifest.manifest_digest
        assert checkpoint_outcome["checkpoint_manifest_kind"] == "scientist.checkpoint"

        checkpoint_ref = ArtifactRef.model_validate(
            checkpoint_outcome["checkpoint_ref"],
            strict=True,
        )
        checkpoint_manifest = cas.get_manifest(checkpoint_ref)
        checkpoint_bytes = cas.get_bytes(checkpoint_ref)
        checkpoint_sha256 = "sha256:" + hashlib.sha256(checkpoint_bytes).hexdigest()
        assert checkpoint_manifest.kind == "scientist.checkpoint"
        assert checkpoint_ref.manifest_profile_sha256 and cas.verify(checkpoint_ref).ok
        assert checkpoint_manifest.integrity.sha256 == hashlib.sha256(checkpoint_bytes).hexdigest()
        assert str(checkpoint_ref.artifact_id) == checkpoint_sha256
        assert checkpoint_sha256 == checkpoint_outcome["checkpoint_sha256"]

        sql_before_cancel = _job_publication_snapshot(sql_observer, target_job_id)
        assert sql_before_cancel["state"] == "running"
        assert sql_before_cancel["lease_owner"] == consumer_worker_id
        assert sql_before_cancel["attempt"] == checkpoint_outcome["attempt"]
        assert sql_before_cancel["receipt"] is None
        assert "job_completed" not in sql_before_cancel["event_types"]

        cancellation_proof = _cancellation_proof(
            target_job_id,
            operation_id=cancellation_operation_id,
            expected_lease_owner=consumer_worker_id,
            expected_attempt=checkpoint_outcome["attempt"],
        )
        cancelled_job = _sql_cancel(
            cancellation_writer,
            job_id=target_job_id,
            authorization_proof=cancellation_proof,
            operation_id=cancellation_operation_id,
            expected_lease_owner=consumer_worker_id,
            expected_attempt=checkpoint_outcome["attempt"],
        )
        assert cancelled_job.state == "cancelled"
        assert cancelled_job.progress["cancellation"]["operation_id"] == (cancellation_operation_id)
        assert cancelled_job.progress["cancellation"]["disposition"] == ("publication_fenced")
        assert cancelled_job.progress["cancellation"]["physical_stop_status"] == ("not_established")

        sql_after_cancel = _job_publication_snapshot(sql_observer, target_job_id)
        assert sql_after_cancel["state"] == "cancelled"
        assert sql_after_cancel["lease_owner"] is None
        assert sql_after_cancel["attempt"] == checkpoint_outcome["attempt"]
        assert sql_after_cancel["receipt"] is None
        assert sql_after_cancel["event_types"].count("job_cancelled") == 1
        assert "job_completed" not in sql_after_cancel["event_types"]
        assert sql_after_cancel["outbox_topics"].count("control.job.cancelled") == 1
        assert "control.job.completed" not in sql_after_cancel["outbox_topics"]
        assert sql_after_cancel["progress"]["cancellation"]["operation_id"] == (
            cancellation_operation_id
        )
        cas_after_cancel = _cas_tree_snapshot(rehearsal_cas_root)

        attempt_completion[0] = True
        completion_gate.set()
        late_attempt_refusal = handler_outcomes.get(timeout=15)
        assert late_attempt_refusal["kind"] == "late_attempt_refused", late_attempt_refusal
        assert late_attempt_refusal["error_type"] == ControlJobLeaseLostError.__name__
        if blocker := os.environ.get(_RESTART_LOCK_ENV):
            _interrupt_cancelled_readback(sql_observer, target_job_id, int(blocker))
        assert worker.stop(timeout=10)

        sql_after_late_attempt = _job_publication_snapshot(
            sql_observer,
            target_job_id,
        )
        cas_after_late_attempt = _cas_tree_snapshot(rehearsal_cas_root)
        assert sql_after_late_attempt == sql_after_cancel
        assert cas_after_late_attempt == cas_after_cancel
        assert sql_after_late_attempt["state"] == "cancelled"
        assert sql_after_late_attempt["receipt"] is None
        assert "job_completed" not in sql_after_late_attempt["event_types"]
        assert "control.job.completed" not in sql_after_late_attempt["outbox_topics"]

        rehearsal_outcomes = {
            "empty_selection_no_dispatch": empty_selection_outcome,
            "checkpoint_commit_reply_loss": completed_checkpoint_outcome,
            "cancelled_stale_attempt_refusal": late_attempt_refusal["kind"],
        }
        assert rehearsal_outcomes == {
            "empty_selection_no_dispatch": "observed_no_dispatch",
            "checkpoint_commit_reply_loss": "verified_after_reply_loss",
            "cancelled_stale_attempt_refusal": "late_attempt_refused",
        }
    finally:
        if not completion_gate.is_set():
            completion_gate.set()
        if worker is not None:
            worker.stop(timeout=10)
        for store in (observer_store, cancellation_store, worker_store):
            if store is not None:
                store.close()
