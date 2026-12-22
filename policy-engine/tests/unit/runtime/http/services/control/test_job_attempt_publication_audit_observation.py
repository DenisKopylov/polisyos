from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.run import context as run_context
from polisyos.runtime.http.services.control.job_attempt_publication import (
    ControlJobAttemptPublicationMixin,
)
from polisyos.runtime.http.services.control_plane_store import (
    ControlJobExecutionScope,
    ControlJobRecord,
)

_AUDIT_ENV_KEYS = (
    "POLISYOS_AUDIT_CHAIN_ENABLED",
    "POLISYOS_AUDIT_HOT_TIER_URL",
    "POLISYOS_AUDIT_COLD_TIER_BUCKET",
    "POLISYOS_AUDIT_COLD_TIER_PREFIX",
    "POLISYOS_AUDIT_COLD_TIER_REGION",
)


class _ControlStore:
    def __init__(self, job: ControlJobRecord) -> None:
        self._job = job

    def current_execution_job_record(self) -> ControlJobRecord:
        return self._job


class _AttemptHost(ControlJobAttemptPublicationMixin):
    def __init__(self, root: Path, job: ControlJobRecord) -> None:
        self._artifact_store = FileSystemCAS(root / "cas")
        self._control_store = _ControlStore(job)
        self._core_runs_root = root / "runs"


def _job() -> ControlJobRecord:
    now = datetime.now(UTC)
    return ControlJobRecord(
        job_id="job-audit-observation",
        kind="workflow_run",
        state="running",
        run_id="run-audit-observation",
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by="test",
        created_at=now,
        started_at=now,
        finished_at=None,
        lease_owner="worker-audit-observation",
        lease_expires_at=None,
        attempt=1,
        error_message=None,
        progress={},
    )


def _scope() -> ControlJobExecutionScope:
    return ControlJobExecutionScope(
        status="established",
        tenant_id="tenant-audit-observation",
        cell_id="cell-audit-observation",
        actor_subject="actor-audit-observation",
        actor_authenticated=True,
        actor_roles=(),
    )


def _clear_audit_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _AUDIT_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_control_attempt_binds_actual_provider_and_consumer_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    job = _job()
    host = _AttemptHost(tmp_path, job)

    core_run_id, context = host._start_generation_run_context(
        job=job,
        execution_scope=_scope(),
    )
    profile = context.audit_sink_observation

    assert profile is not None
    assert profile.selection.run_id == core_run_id
    assert profile.selection.status == "constructed"
    assert profile.selection.backend_factory_called is True
    assert profile.selection.consumer is context._audit_sink
    assert context.run_manifest.control_job_id == job.job_id
    assert [call.record.event for call in profile.calls if call.record is not None] == [
        "RUN_STARTED",
        "RUN_CONTEXT_SNAPSHOT",
    ]
    context.suspend_for_resume()
    assert context.audit_sink_calls[-1].operation == "close"
    assert context.audit_sink_calls[-1].consumer is profile.selection.consumer


def test_control_attempt_refuses_changed_consumer_before_trace_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    job = _job()
    host = _AttemptHost(tmp_path, job)
    _core_run_id, context = host._start_generation_run_context(
        job=job,
        execution_scope=_scope(),
    )
    trace_path = context.trace_path
    assert trace_path is not None
    before = trace_path.read_bytes()
    context._audit_sink = object()  # type: ignore[assignment]

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_audit_sink_selection_changed_before_emit",
    ):
        context._emit_record("core", "MUST_NOT_BE_WRITTEN")

    assert trace_path.read_bytes() == before
    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_audit_sink_consumer_changed_before_close",
    ):
        context.suspend_for_resume()
