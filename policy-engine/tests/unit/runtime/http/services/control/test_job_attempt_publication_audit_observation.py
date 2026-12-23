from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.run import context as run_context
from polisyos.core.run.context import RunContext
from polisyos.core.security.audit_sink import ChainedAuditSink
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
    scope = _scope()

    core_run_id, context = host._start_generation_run_context(
        job=job,
        execution_scope=scope,
    )
    profile = context.audit_sink_observation

    assert profile is not None
    assert profile.selection.run_id == core_run_id
    assert profile.selection.status == "constructed"
    assert profile.selection.backend_factory_called is True
    assert profile.selection.consumer is context._audit_sink
    assert profile.selection.constructor_call is not None
    assert profile.selection.constructor_call.chain_id == (
        f"{scope.tenant_id}:{scope.cell_id}:{core_run_id}"
    )
    trace_path = context.trace_path
    assert trace_path is not None
    expected_local_path = trace_path.parent / "audit.jsonl"
    assert profile.selection.constructor_call.local_path == expected_local_path
    assert isinstance(profile.selection.consumer, ChainedAuditSink)
    assert profile.selection.consumer._chain_id == profile.selection.constructor_call.chain_id
    assert profile.selection.consumer._local.path == expected_local_path
    assert context.run_manifest.control_job_id == job.job_id
    assert [call.record.event for call in profile.calls if call.record is not None] == [
        "RUN_STARTED",
        "RUN_CONTEXT_SNAPSHOT",
    ]
    context.suspend_for_resume()
    assert context.audit_sink_calls[-1].operation == "close"
    assert context.audit_sink_calls[-1].consumer is profile.selection.consumer


def test_control_attempt_refuses_a_provider_replaced_after_public_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The original public binding must match the provider Core actually constructed."""
    import polisyos.core.security as security
    import polisyos.core.security.audit_sink as sink_module

    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    assert security.ChainedAuditSink is sink_module.ChainedAuditSink is ChainedAuditSink
    closed: list[ChainedAuditSink] = []

    class Replacement(ChainedAuditSink):
        def close(self) -> None:
            super().close()
            closed.append(self)

    job = _job()
    host = _AttemptHost(tmp_path, job)
    monkeypatch.setattr(sink_module, "ChainedAuditSink", Replacement)
    with pytest.raises(ValueError, match="control_job_audit_sink_provider_not_established"):
        host._start_generation_run_context(job=job, execution_scope=_scope())
    assert len(closed) == 1
    assert type(closed[0]) is Replacement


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


def test_control_attempt_releases_post_start_snapshot_failure_and_preserves_trace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_audit_environment(monkeypatch)
    monkeypatch.setenv("POLISYOS_AUDIT_CHAIN_ENABLED", "1")
    job = _job()
    host = _AttemptHost(tmp_path, job)
    started: list[RunContext] = []
    original_start = RunContext.start

    def start_then_fail_snapshot(
        cls: type[RunContext], *args: object, **kwargs: object
    ) -> RunContext:
        context = original_start(*args, **kwargs)
        started.append(context)
        sink = context._audit_sink
        assert sink is not None
        original_emit = sink.emit

        def fail_snapshot(record: object) -> None:
            if getattr(record, "event", None) == "RUN_CONTEXT_SNAPSHOT":
                raise OSError("snapshot audit call failed")
            original_emit(record)  # type: ignore[arg-type]

        monkeypatch.setattr(sink, "emit", fail_snapshot)
        return context

    monkeypatch.setattr(RunContext, "start", classmethod(start_then_fail_snapshot))
    try:
        with pytest.raises(OSError, match="snapshot audit call failed"):
            host._start_generation_run_context(job=job, execution_scope=_scope())

        assert len(started) == 1
        context = started[0]
        assert context._active_lease is None
        assert context._closed is True
        assert context._audit_sink is None
        assert context.audit_sink_recovery_required is True
        trace_path = context.trace_path
        assert trace_path is not None
        records = [
            run_context.TraceRecord.model_validate_json(line)
            for line in trace_path.read_text(encoding="utf-8").splitlines()
        ]
        assert records[0].event == "RUN_STARTED"
        assert records[-1].event == "RUN_CONTEXT_SNAPSHOT"
        failed_audit_calls = [
            call
            for call in context.audit_sink_calls
            if call.record is not None and call.record.event == "RUN_CONTEXT_SNAPSHOT"
        ]
        assert len(failed_audit_calls) == 1
        assert failed_audit_calls[0].status == "failed"
        assert context.audit_sink_calls[-1].operation == "close"
        assert context.audit_sink_calls[-1].status == "called"
    finally:
        if started and started[0]._active_lease is not None:
            started[0].suspend_for_resume()
