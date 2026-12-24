"""Selected NL profile limits survive worker restarts and release cancelled waiters."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest

from polisyos.runtime.http.services import control_plane_store as control
from polisyos.runtime.http.services._control_llm_queue import bind_profile
from tests.unit.runtime.http.test_control_plane_store import (
    _cancellation_proof,
    _job_creation_event,
    _job_execution_scope,
    _make_store,
    _sql_cancel,
)


def _submit(
    store: control.ControlPlaneStore,
    job_id: str,
    tenant: str = "tenant-b",
    *,
    run: str | None = None,
    profile: str = "alpha",
) -> control.ControlJobRecord:
    scope = {**_job_execution_scope(), "tenant_id": tenant}
    event = _job_creation_event(execution_scope=scope)
    event.update(job_id=job_id, run_id=run or job_id, job_kind="natural_language_run")
    bind_profile(
        event,
        {"selected_llm_profile": {"profile_fingerprint": profile}},
    )
    return store.create_job(
        job_id=job_id,
        kind="natural_language_run",
        run_id=run or job_id,
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={"candidate": True},
        capability_manifest_ref="sha256:manifest-admission",
        payload_ref="sha256:payload-b",
        submitted_by="denis",
        creation_event_payload=event,
    )


def test_overflow_is_terminal_and_cancellation_releases_capacity(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    for num in range(8):
        record = _submit(store, f"job-{num}")
        assert record.progress["llm_profile_queue"]["status"] == "queued"
    full = _submit(store, "overflow")
    assert full.state == "failed" and full.error_message == "nl_tenant_queue_full"
    assert full.progress["llm_profile_queue"]["retry_after_seconds"] > 0
    assert full.attempt == 0
    op = "cancel-waiter"
    cancelled = _sql_cancel(
        store,
        job_id="job-0",
        authorization_proof=_cancellation_proof("job-0", operation_id=op),
        operation_id=op,
    )
    assert cancelled.state == "cancelled"
    assert cancelled.progress["llm_profile_queue"]["status"] == "cancelled"
    reopened = _make_store(tmp_path)
    assert _submit(reopened, "replacement").state == "pending"
    assert reopened.get_job("overflow").state == "failed"
    # Drain the real scheduler. Neither cancelled nor refused jobs reach a handler.
    handled = set()
    while (job := reopened.lease_next_job(worker_id="drain")) is not None:
        handled.add(job.job_id)
        assert job.progress["llm_profile_queue"]["status"] == "leased"
        reopened.complete_job(job_id=job.job_id, run_id=job.run_id)
    assert handled == {*(f"job-{i}" for i in range(1, 8)), "replacement"}


def test_per_run_and_per_tenant_slots_do_not_starve_other_tenants(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    _submit(store, "first", run="same")
    assert store.lease_next_job(worker_id="a").job_id == "first"
    _submit(store, "same-run", run="same", profile="beta")
    assert _make_store(tmp_path).lease_next_job(worker_id="b") is None
    _submit(store, "second")
    assert store.lease_next_job(worker_id="b").job_id == "second"
    _submit(store, "waiting")
    _submit(store, "other", "tenant-c")
    assert store.lease_next_job(worker_id="c").job_id == "other"
    assert store.lease_next_job(worker_id="d") is None
    store.complete_job(job_id="second", run_id="second")
    assert _make_store(tmp_path).lease_next_job(worker_id="d").job_id == "waiting"


def test_queue_refuses_unorchestrated_profile_families() -> None:
    with pytest.raises(ValueError, match="llm_multi_profile_comparison_not_orchestrated"):
        bind_profile(
            {},
            {"selected_llm_profiles": [{"profile_fingerprint": "alpha"}]},
        )


def test_expired_job_remains_refused_after_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path)
    job = _submit(store, "expired")
    monkeypatch.setattr(control, "_utc_now", lambda: job.created_at + timedelta(seconds=60))
    assert _make_store(tmp_path).lease_next_job(worker_id="after-restart") is None
    result = store.get_job(job.job_id)
    assert result.state == "failed" and result.attempt == 0
    assert result.error_message == "nl_profile_queue_expired"
    assert result.progress["llm_profile_queue"]["status"] == "refused"


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_two_writers_cannot_exceed_shared_recipient_capacity(tmp_path: Path, backend: str) -> None:
    if backend == "postgres":
        dsn = os.getenv("POLISYOS_TEST_C57_DISPOSABLE_PG_DSN")
        if not dsn:
            pytest.skip("disposable PostgreSQL DSN not supplied")
        stores = [
            control.ControlPlaneStore(
                backend="postgres", sqlite_path=tmp_path / "unused.db", postgres_dsn=dsn
            )
            for _ in range(2)
        ]
    else:
        stores = [_make_store(tmp_path) for _ in range(2)]

    def insert(i: int) -> str:
        return _submit(stores[i % 2], f"id-{i}", f"tenant-{i}").state

    with ThreadPoolExecutor(max_workers=2) as pool:
        states = list(pool.map(insert, range(34)))
    assert states.count("pending") == 32 and states.count("failed") == 2
    assert _submit(stores[0], "other-profile", profile="beta").state == "pending"

    def lease(i: int) -> control.ControlJobRecord | None:
        return stores[i % 2].lease_next_job(worker_id=f"worker-{i}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        leased = [job.job_id for job in pool.map(lease, range(12)) if job is not None]
    assert len(set(leased)) == len(leased) == 9
    assert "other-profile" in leased
