from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from typing import Any

import pytest

from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    CanonInfo,
    EnvInfo,
    ProducerInfo,
    SchemaInfo,
    WarningRecord,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.audit import AuditPackageAssembler
from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
from polisyos.core.run import context as run_context
from polisyos.core.run.context import RunContext
from polisyos.core.run.manifest import RunOwnerSnapshot, RunOwnerSnapshotV101
from polisyos.core.security.access_scope import AccessScope
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.core.trace import RunTerminality, TraceRecord
from polisyos.core.trace.record import TraceRefs
from polisyos.runtime.http.services.adapters.core_run import load_core_run


def _fork_run_action(action: Any, run: RunContext) -> dict[str, Any]:
    """Run one probe in a forked process and return its refusal/state readback."""
    if threading.active_count() != 1:
        raise AssertionError("run lease fork probe requires an isolated single-thread process")
    read_fd, write_fd = os.pipe()
    child_pid = os.fork()
    if child_pid == 0:
        os.close(read_fd)
        try:
            try:
                value = action()
                outcome = {"kind": "returned", "value": str(value)}
            except run_context._FinalizeRecoveryError as exc:
                outcome = {"kind": "refused", "reason": str(exc)}
            except BaseException as exc:
                outcome = {"kind": "unexpected", "error": type(exc).__name__}
            trace_path = run.trace_path
            outcome.update(
                {
                    "closed": run._closed,
                    "suspended": run._suspended,
                    "trace_sha256": (
                        hashlib.sha256(trace_path.read_bytes()).hexdigest()
                        if trace_path is not None
                        else None
                    ),
                }
            )
            os.write(write_fd, json.dumps(outcome, sort_keys=True).encode("utf-8"))
        finally:
            os.close(write_fd)
            os._exit(0)

    os.close(write_fd)
    result_bytes = bytearray()
    while chunk := os.read(read_fd, 4096):
        result_bytes.extend(chunk)
    os.close(read_fd)
    _, wait_status = os.waitpid(child_pid, 0)
    if not os.WIFEXITED(wait_status) or os.WEXITSTATUS(wait_status) != 0:
        raise AssertionError("forked run-context probe did not exit cleanly")
    return json.loads(result_bytes.decode("utf-8"))


def _record_lease_event(
    event_queue: Any | None,
    event_sequence: Any,
    actor: str,
    phase: str,
    *,
    parent_events: list[tuple[int, str, str]] | None = None,
) -> tuple[int, str, str]:
    """Record an ordered lifecycle phase observed at the real flock boundary."""
    with event_sequence.get_lock():
        event_sequence.value += 1
        event = (event_sequence.value, actor, phase)
    if event_queue is not None:
        event_queue.put(event)
    if parent_events is not None:
        parent_events.append(event)
    return event


def _observed_flock(
    lock_path: Path,
    actor: str,
    event_queue: Any | None,
    event_sequence: Any,
    *,
    parent_events: list[tuple[int, str, str]] | None = None,
) -> Any:
    """Wrap flock and emit phases only for this run's actual lock inode."""
    import fcntl
    import os

    original_flock = fcntl.flock

    def _is_run_lock(descriptor: int) -> bool:
        try:
            opened = os.fstat(descriptor)
            named = os.stat(lock_path, follow_symlinks=False)
        except OSError:
            return False
        return (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino)

    def _recorded_flock(descriptor: int, operation: int) -> Any:
        if not _is_run_lock(descriptor):
            return original_flock(descriptor, operation)
        if operation == fcntl.LOCK_EX:
            _record_lease_event(
                event_queue,
                event_sequence,
                actor,
                "claim_attempt",
                parent_events=parent_events,
            )
            result = original_flock(descriptor, operation)
            _record_lease_event(
                event_queue,
                event_sequence,
                actor,
                "lease_acquired",
                parent_events=parent_events,
            )
            return result
        if operation == fcntl.LOCK_UN:
            _record_lease_event(
                event_queue,
                event_sequence,
                actor,
                "lease_unlock_attempt",
                parent_events=parent_events,
            )
            result = original_flock(descriptor, operation)
            _record_lease_event(
                event_queue,
                event_sequence,
                actor,
                "lease_released",
                parent_events=parent_events,
            )
            return result
        return original_flock(descriptor, operation)

    return _recorded_flock


def _wait_for_lease_event(
    event_queue: Any,
    observed_events: list[tuple[int, str, str]],
    *,
    phase: str,
    actor: str | None = None,
    other_than: str | None = None,
) -> tuple[int, str, str]:
    """Wait for a positive observed phase, retaining every event read."""

    def _matches(event: tuple[int, str, str]) -> bool:
        return (
            event[2] == phase
            and (actor is None or event[1] == actor)
            and (other_than is None or event[1] != other_than)
        )

    while not any(_matches(event) for event in observed_events):
        event = event_queue.get(timeout=30)
        observed_events.append(event)
        if event[2].startswith("worker_error:"):
            pytest.fail(f"{event[1]} worker failed before {phase}: {event[2]}")
        if event[2] == "worker_done" and (actor is None or event[1] == actor):
            pytest.fail(f"{event[1]} worker exited before observed {phase}")
    return next(event for event in observed_events if _matches(event))


def _collect_lease_worker_events(
    event_queue: Any,
    observed_events: list[tuple[int, str, str]],
    worker_ids: set[str],
) -> None:
    """Drain each worker through its final event after processes have joined."""
    done = {
        event[1]
        for event in observed_events
        if event[2] == "worker_done" and event[1] in worker_ids
    }
    while done != worker_ids:
        event = event_queue.get(timeout=30)
        observed_events.append(event)
        if event[2] == "worker_done" and event[1] in worker_ids:
            done.add(event[1])


def _event_sequence(
    events: list[tuple[int, str, str]],
    *,
    actor: str,
    phase: str,
) -> int:
    matching = [
        seq
        for seq, event_actor, event_phase in events
        if event_actor == actor and event_phase == phase
    ]
    assert len(matching) == 1, (actor, phase, events)
    return matching[0]


def _assert_serialized_recovery_events(
    events: list[tuple[int, str, str]],
    *,
    scan_actor: str,
    contender_actor: str,
    release_sequence: int,
) -> None:
    scan = _event_sequence(events, actor=scan_actor, phase="terminal_scan")
    scan_claim = _event_sequence(events, actor=scan_actor, phase="claim_attempt")
    scan_acquired = _event_sequence(events, actor=scan_actor, phase="lease_acquired")
    contender_claim = _event_sequence(events, actor=contender_actor, phase="claim_attempt")
    scan_unlock = _event_sequence(events, actor=scan_actor, phase="lease_unlock_attempt")
    contender_acquired = _event_sequence(events, actor=contender_actor, phase="lease_acquired")
    _event_sequence(events, actor=scan_actor, phase="lease_released")
    _event_sequence(events, actor=contender_actor, phase="lease_unlock_attempt")
    _event_sequence(events, actor=contender_actor, phase="lease_released")

    assert scan_claim < scan_acquired < scan
    assert contender_claim < release_sequence
    assert release_sequence < scan_unlock < contender_acquired
    assert not any(
        seq < release_sequence
        for seq, actor, phase in events
        if actor == contender_actor and phase == "lease_acquired"
    )
    for seq, actor, phase in events:
        if phase == "terminal_scan":
            acquired = _event_sequence(events, actor=actor, phase="lease_acquired")
            assert acquired < seq


def _recover_in_process(
    store_root: str,
    run_dir: str,
    worker_id: str,
    operation: str,
    start_barrier: Any,
    event_queue: Any,
    event_sequence: Any,
    release_scan: Any,
    results: Any,
    bypass_lease: bool = False,
    operation_release: Any | None = None,
) -> None:
    """Call the real reader/recovery path from a distinct OS process."""
    try:
        _record_lease_event(
            event_queue,
            event_sequence,
            worker_id,
            "worker_entered",
        )
        from contextlib import AbstractContextManager, nullcontext
        from pathlib import Path

        store = FileSystemCAS(Path(store_root))
        original_scan = run_context._trace_terminal_run_finalized_ref
        if bypass_lease:

            def _without_lease(_run_dir: Path) -> AbstractContextManager[None]:
                return nullcontext()

            run_context._run_finalize_lease = _without_lease
        else:
            import fcntl

            fcntl.flock = _observed_flock(
                Path(run_dir) / ".finalize.lock",
                worker_id,
                event_queue,
                event_sequence,
            )

        def _observed_scan(
            trace_path: Path,
            *,
            owner: Any,
            expected_workflow_inputs: tuple[ArtifactRef, ...] | None = None,
        ) -> Any:
            snapshot = original_scan(
                trace_path,
                owner=owner,
                expected_workflow_inputs=expected_workflow_inputs,
            )
            _record_lease_event(
                event_queue,
                event_sequence,
                worker_id,
                "terminal_scan",
            )
            if not release_scan.wait(timeout=30):
                raise TimeoutError("test did not release the held terminal scan")
            return snapshot

        run_context._trace_terminal_run_finalized_ref = _observed_scan
        _record_lease_event(
            event_queue,
            event_sequence,
            worker_id,
            "worker_ready",
        )
        start_barrier.wait(timeout=30)
        if operation_release is not None:
            _record_lease_event(
                event_queue,
                event_sequence,
                worker_id,
                "worker_waiting_for_operation",
            )
            if not operation_release.wait(timeout=30):
                raise TimeoutError("test did not release the prewarmed recovery operation")
        _record_lease_event(
            event_queue,
            event_sequence,
            worker_id,
            "worker_before_operation",
        )
        if operation == "load":
            loaded = load_core_run(store=store, run_dir=Path(run_dir))
            results.put(
                (
                    "ok",
                    worker_id,
                    "load",
                    loaded.run_id if loaded is not None else None,
                    loaded.status if loaded is not None else None,
                    loaded.manifest_ref.model_dump_json()
                    if loaded is not None and loaded.manifest_ref is not None
                    else None,
                )
            )
        elif operation == "recover":
            recovered = run_context.recover_pending_run_finalize(store, Path(run_dir))
            results.put(
                (
                    "ok",
                    worker_id,
                    "recover",
                    recovered.model_dump_json() if recovered is not None else None,
                )
            )
        else:
            raise ValueError(f"unsupported recovery test operation: {operation}")
    except Exception as exc:
        cleanup_error: str | None = None
        try:
            start_barrier.abort()
        except Exception as cleanup_exc:
            cleanup_error = f"{type(cleanup_exc).__name__}: {cleanup_exc}"
        results.put(("error", worker_id, type(exc).__name__, str(exc)))
        worker_error = f"worker_error:{type(exc).__name__}:{exc}"
        if cleanup_error is not None:
            worker_error = f"{worker_error};barrier_abort_error:{cleanup_error}"
        _record_lease_event(
            event_queue,
            event_sequence,
            worker_id,
            worker_error,
        )
    finally:
        _record_lease_event(
            event_queue,
            event_sequence,
            worker_id,
            "worker_done",
        )


def _assert_core_and_audit_reopen(
    store: FileSystemCAS,
    run_dir: Path,
    *,
    run_id: str,
    output_path: Path,
) -> ArtifactRef:
    core = load_core_run(store=store, run_dir=run_dir)
    assert core is not None
    assert core.run_id == run_id
    assert core.status == "ok"
    assert core.manifest_ref is not None
    terminal = _terminal_records(run_dir)
    assert len(terminal) == 1
    assert terminal[0].refs.outputs == [core.manifest_ref]

    audit = AuditPackageAssembler(cas=FileSystemCAS(store.root), runs_dir=run_dir.parent)
    exported = audit.export(run_id, output_path)
    assert exported.run_id == run_id
    assert exported.archive_path.exists()
    assert len(_terminal_records(run_dir)) == 1
    return core.manifest_ref


def _bootstrap_registry_bundle(store: FileSystemCAS, *, selected_profile: bool = False):
    slot_ref = store.put_json(
        {"slots": {}},
        PutOptions(kind="core.registry.slots", media_type="application/json"),
    )
    merge_ref = store.put_json(
        {"merge_rules": {}},
        PutOptions(kind="core.registry.merge", media_type="application/json"),
    )
    con_ref = store.put_json(
        {"constraints": {}},
        PutOptions(kind="core.registry.constraints", media_type="application/json"),
    )
    mech_ref = store.put_json(
        {"mechanisms": {}},
        PutOptions(kind="core.registry.mechanisms", media_type="application/json"),
    )
    trust_ref = store.put_json(
        {"trust_policies": {}},
        PutOptions(kind="core.registry.trust", media_type="application/json"),
    )

    bundle_payload = {
        "slot_registry": slot_ref.model_dump(),
        "merge_registry": merge_ref.model_dump(),
        "constraint_registry": con_ref.model_dump(),
        "mechanism_registry": mech_ref.model_dump(),
        "trust_registry": trust_ref.model_dump(),
    }
    bundle_ref = store.put_json(
        bundle_payload,
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
        return_selected_profile=selected_profile,
    )
    return bundle_ref


def _write_selected_manifest_view_for_test(
    store: FileSystemCAS,
    ref: ArtifactRef,
    options: ArtifactWriteOptions,
) -> ArtifactRef:
    """Materialize an adversarial selected view directly in the temporary test CAS."""
    payload = store.get_bytes(ref)
    manifest = run_context.ManifestLifecycle.build(
        artifact_id=ref.artifact_id,
        data=payload,
        sha=hashlib.sha256(payload).hexdigest(),
        opts=options,
    )
    profile_sha256 = run_context.ManifestLifecycle.profile_sha256(manifest)
    path = store._layout.view_manifest_path(ref.artifact_id, profile_sha256)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(run_context.ManifestLifecycle.to_bytes(manifest))
    return ref.model_copy(update={"manifest_profile_sha256": profile_sha256})


def test_run_context_emits_trace_and_writes_run_manifest(
    store: FileSystemCAS, tmp_path: Path, producer, env_info
):
    bundle_ref = _bootstrap_registry_bundle(store)

    run_dir = tmp_path / "runs" / "R_test"
    ctx = RunContext.start(
        store=store,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
    )

    inp = store.put_json(
        {"policy": "noop"},
        PutOptions(kind="ir.policy_spec", media_type="application/json"),
    )
    out = store.put_json(
        {"result": "ok"},
        PutOptions(kind="core.output", media_type="application/json"),
    )

    ctx.add_input(inp)
    ctx.add_output(out)

    run_ref = ctx.finalize(status="ok")

    assert run_ref.manifest_profile_sha256 is not None
    selected_manifest = store.get_manifest_by_profile(
        run_ref.artifact_id, run_ref.manifest_profile_sha256
    )
    assert selected_manifest.artifact_id == run_ref.artifact_id
    assert selected_manifest.kind == "core.run_manifest"
    assert store.has(run_ref.artifact_id)
    rep = store.verify(run_ref.artifact_id)
    assert rep.ok is True

    run_manifest = store.get_bytes(run_ref.artifact_id).decode("utf-8")
    assert '"status":"ok"' in run_manifest
    assert str(bundle_ref.artifact_id) in run_manifest
    assert str(inp.artifact_id) in run_manifest
    assert str(out.artifact_id) in run_manifest
    assert '"trace_ref"' in run_manifest
    assert len(_terminal_records(run_dir)) == 1
    terminal_ref = next(
        ref for ref in _terminal_records(run_dir)[0].refs.outputs if ref.kind == "core.run_manifest"
    )
    assert terminal_ref == run_ref
    assert (run_dir / ".finalize-journal.json").exists() is False


@pytest.mark.parametrize(
    ("first_operation", "second_operation"),
    [("load", "load"), ("recover", "load")],
)
def test_independent_recovery_callers_share_one_run_lease(
    first_operation: str,
    second_operation: str,
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _run_context_with_output(
        store,
        tmp_path,
        run_id=f"R_parallel_recovery_{first_operation}_{second_operation}",
        producer=producer,
        env_info=env_info,
    )
    original_put_json = store.put_json
    should_fail = True

    def _failing_put_json(obj, opts=None, canon_spec=None, *, return_selected_profile=False):
        nonlocal should_fail
        if should_fail and getattr(opts, "kind", None) == "core.run_manifest":
            should_fail = False
            raise OSError("simulated finalize crash")
        return original_put_json(
            obj,
            opts,
            canon_spec=canon_spec,
            return_selected_profile=return_selected_profile,
        )

    monkeypatch.setattr(store, "put_json", _failing_put_json)
    with pytest.raises(OSError, match="simulated finalize crash"):
        ctx.finalize(status="ok")
    monkeypatch.setattr(store, "put_json", original_put_json)

    run_dir = ctx.trace_path.parent
    assert (run_dir / ".finalize-journal.json").exists()
    mp = multiprocessing.get_context("spawn")
    start_barrier = mp.Barrier(3)
    lease_events = mp.Queue()
    event_sequence = mp.Value("i", 0)
    release_scan = mp.Event()
    results = mp.Queue()
    parent_events: list[tuple[int, str, str]] = []
    worker_ids = {"worker-0", "worker-1"}
    operations = [first_operation, second_operation]
    workers = [
        mp.Process(
            target=_recover_in_process,
            args=(
                str(store.root),
                str(run_dir),
                f"worker-{index}",
                operation,
                start_barrier,
                lease_events,
                event_sequence,
                release_scan,
                results,
            ),
        )
        for index, operation in enumerate(operations)
    ]
    observed_events: list[tuple[int, str, str]] = []
    first_scan: tuple[int, str, str] | None = None
    contender_claim: tuple[int, str, str] | None = None
    try:
        for worker in workers:
            worker.start()
        start_barrier.wait(timeout=30)
        first_scan = _wait_for_lease_event(
            lease_events,
            observed_events,
            phase="terminal_scan",
        )
        contender_claim = _wait_for_lease_event(
            lease_events,
            observed_events,
            phase="claim_attempt",
            other_than=first_scan[1],
        )
        assert contender_claim[1] != first_scan[1]
    finally:
        release_sequence = _record_lease_event(
            None,
            event_sequence,
            "parent",
            "release_scan",
            parent_events=parent_events,
        )[0]
        release_scan.set()
        for worker in workers:
            if worker.pid is not None:
                worker.join(timeout=30)
                if worker.is_alive():
                    worker.terminate()
                    worker.join(timeout=5)
        if all(worker.exitcode == 0 for worker in workers):
            _collect_lease_worker_events(lease_events, observed_events, worker_ids)
        lease_events.close()

    assert all(worker.exitcode == 0 for worker in workers)
    assert first_scan is not None and contender_claim is not None
    events = sorted([*observed_events, *parent_events])
    _assert_serialized_recovery_events(
        events,
        scan_actor=first_scan[1],
        contender_actor=contender_claim[1],
        release_sequence=release_sequence,
    )

    outcomes = [results.get(timeout=5) for _ in workers]
    results.close()
    assert all(outcome[0] == "ok" for outcome in outcomes), outcomes
    observed_refs: list[ArtifactRef] = []
    for outcome in outcomes:
        if outcome[2] == "load":
            assert outcome[3:5] == (ctx.run_manifest.run_id, "ok"), outcome
            assert outcome[5] is not None, outcome
            observed_refs.append(ArtifactRef.model_validate_json(outcome[5]))
        else:
            assert outcome[2] == "recover", outcome
            if outcome[3] is not None:
                observed_refs.append(ArtifactRef.model_validate_json(outcome[3]))
    assert not (run_dir / ".finalize-journal.json").exists()
    strict_ref = _assert_core_and_audit_reopen(
        store,
        run_dir,
        run_id=ctx.run_manifest.run_id,
        output_path=tmp_path / "parallel-recovery-audit.zip",
    )
    assert observed_refs
    assert all(ref == strict_ref for ref in observed_refs)


def test_removing_run_lease_reopens_duplicate_terminal_events(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scan barrier exposes duplicate terminal writes when arbitration is removed."""
    ctx = _run_context_with_output(
        store,
        tmp_path,
        run_id="R_removed_finalize_lease_probe",
        producer=producer,
        env_info=env_info,
    )
    original_put_json = store.put_json
    should_fail = True

    def _failing_put_json(obj, opts=None, canon_spec=None, *, return_selected_profile=False):
        nonlocal should_fail
        if should_fail and getattr(opts, "kind", None) == "core.run_manifest":
            should_fail = False
            raise OSError("simulated finalize crash")
        return original_put_json(
            obj,
            opts,
            canon_spec=canon_spec,
            return_selected_profile=return_selected_profile,
        )

    monkeypatch.setattr(store, "put_json", _failing_put_json)
    with pytest.raises(OSError, match="simulated finalize crash"):
        ctx.finalize(status="ok")
    monkeypatch.setattr(store, "put_json", original_put_json)

    run_dir = ctx.trace_path.parent
    mp = multiprocessing.get_context("spawn")
    start_barrier = mp.Barrier(3)
    lease_events = mp.Queue()
    event_sequence = mp.Value("i", 0)
    release_scan = mp.Event()
    results = mp.Queue()
    worker_ids = {"unleased-0", "unleased-1"}
    workers = [
        mp.Process(
            target=_recover_in_process,
            args=(
                str(store.root),
                str(run_dir),
                f"unleased-{index}",
                "recover",
                start_barrier,
                lease_events,
                event_sequence,
                release_scan,
                results,
                True,
            ),
        )
        for index in range(2)
    ]
    observed_events: list[tuple[int, str, str]] = []
    try:
        for worker in workers:
            worker.start()
        start_barrier.wait(timeout=30)
        scan_actors = set()
        while scan_actors != worker_ids:
            event = lease_events.get(timeout=30)
            observed_events.append(event)
            if event[2] == "terminal_scan" and event[1] in worker_ids:
                scan_actors.add(event[1])
    finally:
        release_scan.set()
        for worker in workers:
            if worker.pid is not None:
                worker.join(timeout=30)
                if worker.is_alive():
                    worker.terminate()
                    worker.join(timeout=5)
        if all(worker.exitcode == 0 for worker in workers):
            _collect_lease_worker_events(lease_events, observed_events, worker_ids)
        lease_events.close()

    assert all(worker.exitcode == 0 for worker in workers)
    assert {event[1] for event in observed_events if event[2] == "terminal_scan"} == worker_ids
    assert not any(event[2] in {"claim_attempt", "lease_acquired"} for event in observed_events)
    outcomes = [results.get(timeout=5) for _ in workers]
    results.close()
    assert all(outcome[0] == "ok" for outcome in outcomes), outcomes
    assert len(_terminal_records(run_dir)) == 2


def test_finalize_and_reader_recovery_share_one_run_lease(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _run_context_with_output(
        store,
        tmp_path,
        run_id="R_finalize_reader_race",
        producer=producer,
        env_info=env_info,
    )
    run_dir = ctx.trace_path.parent
    original_put_json = store.put_json
    finalize_entered = Event()
    release_finalize = Event()

    def _blocking_put_json(obj, opts=None, canon_spec=None, *, return_selected_profile=False):
        if getattr(opts, "kind", None) == "core.run_manifest":
            _record_lease_event(
                None,
                event_sequence,
                "finalizer",
                "cas_blocked",
                parent_events=parent_events,
            )
            finalize_entered.set()
            if not release_finalize.wait(timeout=30):
                raise TimeoutError("test did not release normal finalization")
        return original_put_json(
            obj,
            opts,
            canon_spec=canon_spec,
            return_selected_profile=return_selected_profile,
        )

    mp = multiprocessing.get_context("spawn")
    lease_events = mp.Queue()
    event_sequence = mp.Value("i", 0)
    release_scan = mp.Event()
    operation_release = mp.Event()
    results = mp.Queue()
    parent_events: list[tuple[int, str, str]] = []
    observed_events: list[tuple[int, str, str]] = []
    worker_ids = {"reader"}
    import fcntl

    reader_barrier = mp.Barrier(1)
    # Keep every spawn input alive through the child lifetime. Process.start() can
    # return before the child unpickles its args and drops the process-owned tuple.
    reader_process_inputs = (
        str(store.root),
        str(run_dir),
        "reader",
        "load",
        reader_barrier,
        lease_events,
        event_sequence,
        release_scan,
        results,
        False,
        operation_release,
    )
    reader = mp.Process(
        target=_recover_in_process,
        args=reader_process_inputs,
    )
    release_sequence = None
    finalize = None
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            reader.start()
            reader_ready = _wait_for_lease_event(
                lease_events,
                observed_events,
                phase="worker_ready",
                actor="reader",
            )
            assert reader_ready[1] == "reader"
            reader_waiting = _wait_for_lease_event(
                lease_events,
                observed_events,
                phase="worker_waiting_for_operation",
                actor="reader",
            )
            assert reader_waiting[1] == "reader"
            monkeypatch.setattr(
                fcntl,
                "flock",
                _observed_flock(
                    run_dir / ".finalize.lock",
                    "finalizer",
                    None,
                    event_sequence,
                    parent_events=parent_events,
                ),
            )
            monkeypatch.setattr(store, "put_json", _blocking_put_json)
            finalize = executor.submit(ctx.finalize, status="ok")
            assert finalize_entered.wait(timeout=30)
            operation_release.set()
            reader_before_operation = _wait_for_lease_event(
                lease_events,
                observed_events,
                phase="worker_before_operation",
                actor="reader",
            )
            assert reader_before_operation[1] == "reader"
            reader_claim = _wait_for_lease_event(
                lease_events,
                observed_events,
                phase="claim_attempt",
                actor="reader",
            )
            assert reader_claim[1] == "reader"
        finally:
            operation_release.set()
            if finalize is not None:
                release_sequence = _record_lease_event(
                    None,
                    event_sequence,
                    "parent",
                    "release_finalize",
                    parent_events=parent_events,
                )[0]
                release_finalize.set()
            release_scan.set()
            if reader.pid is not None:
                reader.join(timeout=30)
                if reader.is_alive():
                    reader.terminate()
                    reader.join(timeout=5)
            if reader.exitcode == 0:
                _collect_lease_worker_events(lease_events, observed_events, worker_ids)
            lease_events.close()
        assert finalize is not None
        finalized_ref = finalize.result(timeout=30)

    assert reader.exitcode == 0
    reader_result = results.get(timeout=5)
    results.close()
    assert reader_result == (
        "ok",
        "reader",
        "load",
        ctx.run_manifest.run_id,
        "ok",
        finalized_ref.model_dump_json(),
    )
    events = sorted([*observed_events, *parent_events])
    finalizer_acquired = _event_sequence(events, actor="finalizer", phase="lease_acquired")
    cas_blocked = _event_sequence(events, actor="finalizer", phase="cas_blocked")
    reader_claim = _event_sequence(events, actor="reader", phase="claim_attempt")
    finalizer_unlock = _event_sequence(events, actor="finalizer", phase="lease_unlock_attempt")
    reader_acquired = _event_sequence(events, actor="reader", phase="lease_acquired")
    assert release_sequence is not None
    assert finalizer_acquired < cas_blocked < reader_claim < release_sequence
    assert release_sequence < finalizer_unlock < reader_acquired
    for seq, actor, phase in events:
        if phase == "terminal_scan":
            acquired = _event_sequence(events, actor=actor, phase="lease_acquired")
            assert acquired < seq
    assert not (run_dir / ".finalize-journal.json").exists()
    assert len(_terminal_records(run_dir)) == 1
    assert finalized_ref == _terminal_records(run_dir)[0].refs.outputs[0]
    strict_ref = _assert_core_and_audit_reopen(
        store,
        run_dir,
        run_id=ctx.run_manifest.run_id,
        output_path=tmp_path / "finalize-reader-audit.zip",
    )
    assert strict_ref == finalized_ref


def test_concurrent_repeat_finalize_returns_the_same_terminal_ref(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    ctx = _run_context_with_output(
        store,
        tmp_path,
        run_id="R_repeated_finalize_race",
        producer=producer,
        env_info=env_info,
    )
    start = Barrier(3)

    def _finalize_after_barrier() -> ArtifactRef:
        start.wait(timeout=30)
        return ctx.finalize(status="ok")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(_finalize_after_barrier) for _ in range(2)]
        start.wait(timeout=30)
        refs = [future.result(timeout=30) for future in futures]

    assert refs[0] == refs[1]
    assert not (ctx.trace_path.parent / ".finalize-journal.json").exists()
    _assert_core_and_audit_reopen(
        store,
        ctx.trace_path.parent,
        run_id=ctx.run_manifest.run_id,
        output_path=tmp_path / "repeat-finalize-audit.zip",
    )


def test_run_context_finalize_recovery_repairs_pending_manifest(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store)
    run_dir = tmp_path / "runs" / "R_recover"

    ctx = RunContext.start(
        store=store,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
    )
    out = store.put_json(
        {"result": "ok"},
        PutOptions(kind="core.output", media_type="application/json"),
    )
    ctx.add_output(out)

    original_put_json = store.put_json
    should_fail = True

    def _failing_put_json(obj, opts=None, canon_spec=None, *, return_selected_profile=False):
        nonlocal should_fail
        kind = getattr(opts, "kind", None)
        if should_fail and kind == "core.run_manifest":
            should_fail = False
            raise OSError("simulated finalize crash")
        return original_put_json(
            obj,
            opts,
            canon_spec=canon_spec,
            return_selected_profile=return_selected_profile,
        )

    monkeypatch.setattr(store, "put_json", _failing_put_json)

    with pytest.raises(OSError, match="simulated finalize crash"):
        ctx.finalize(status="ok")

    journal_path = run_dir / ".finalize-journal.json"
    assert journal_path.exists()

    monkeypatch.setattr(store, "put_json", original_put_json)
    loaded = load_core_run(store=store, run_dir=run_dir)

    assert loaded is not None
    assert loaded.status == "ok"
    assert loaded.manifest_ref is not None
    assert loaded.manifest_ref.manifest_profile_sha256 is not None
    recovered_manifest = store.get_manifest_by_profile(
        loaded.manifest_ref.artifact_id,
        loaded.manifest_ref.manifest_profile_sha256,
    )
    assert recovered_manifest.artifact_id == loaded.manifest_ref.artifact_id
    assert recovered_manifest.kind == "core.run_manifest"
    assert journal_path.exists() is False
    assert "RUN_FINALIZED" in (run_dir / "trace.jsonl").read_text(encoding="utf-8")


def _run_context_with_output(
    store: FileSystemCAS,
    tmp_path: Path,
    *,
    run_id: str,
    producer,
    env_info,
) -> RunContext:
    bundle_ref = _bootstrap_registry_bundle(store)
    ctx = RunContext.start(
        store=store,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=tmp_path / "runs" / run_id,
        run_id=run_id,
    )
    ctx.add_output(
        store.put_json(
            {"result": "ok"},
            PutOptions(kind="core.output", media_type="application/json"),
        )
    )
    return ctx


def _terminal_records(run_dir: Path) -> list[TraceRecord]:
    records: list[TraceRecord] = []
    for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = TraceRecord.model_validate_json(line)
        if record.phase == "core" and record.event == "RUN_FINALIZED":
            records.append(record)
    return records


def _leave_current_terminal_journal(
    ctx: RunContext,
    monkeypatch: pytest.MonkeyPatch,
    *,
    workflow_finalization_ref: ArtifactRef | None = None,
) -> TraceRecord:
    original_clear = run_context._clear_finalize_journal

    def _crash_after_terminal_append(_run_dir: Path) -> None:
        raise OSError("simulated crash after terminal append")

    monkeypatch.setattr(run_context, "_clear_finalize_journal", _crash_after_terminal_append)
    with pytest.raises(OSError, match="after terminal append"):
        ctx.finalize(status="ok", workflow_finalization_ref=workflow_finalization_ref)
    monkeypatch.setattr(run_context, "_clear_finalize_journal", original_clear)
    records = _terminal_records(ctx.trace_path.parent)
    assert len(records) == 1
    return records[0]


def _register_workflow_transition(ctx: RunContext) -> ArtifactRef:
    ref = ctx.store.put_json(
        {"run_id": ctx.run_manifest.run_id},
        PutOptions(
            kind="scientist.workflow_state_finalization",
            media_type="application/json",
        ),
        return_selected_profile=True,
    )
    ctx.add_output(ref)
    return ref


@pytest.mark.parametrize(
    ("cut", "refusal"),
    [
        ("legacy", None),
        ("legacy_with_terminal", None),
        ("omitted_selection", "run_finalize_journal_not_established"),
        ("substituted_profile", "run_finalize_workflow_transition_not_owner_linked"),
        ("missing_receipt", "run_finalize_workflow_transition_proof_unavailable"),
        ("conflicting_terminal", "run_finalize_workflow_finalization_not_established"),
        ("extra_terminal_output", "run_finalize_trace_manifest_ref_invalid"),
    ],
)
def test_finalize_journal_preserves_exact_workflow_selection_boundary(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
    cut: str,
    refusal: str | None,
) -> None:
    ctx = _run_context_with_output(
        store, tmp_path, run_id=f"R_workflow_selection_{cut}", producer=producer, env_info=env_info
    )
    ref = _register_workflow_transition(ctx)
    trace = ctx.trace_path
    assert trace is not None
    run_dir = trace.parent
    journal_path = run_dir / ".finalize-journal.json"
    wrong_ref = ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "f" * 64})

    if cut in {"legacy_with_terminal", "conflicting_terminal", "extra_terminal_output"}:
        terminal = _leave_current_terminal_journal(ctx, monkeypatch, workflow_finalization_ref=ref)
        if cut != "legacy_with_terminal":
            lines = trace.read_text(encoding="utf-8").splitlines()
            refs = (
                terminal.refs.model_copy(update={"inputs": [wrong_ref]})
                if cut == "conflicting_terminal"
                else terminal.refs.model_copy(update={"outputs": [*terminal.refs.outputs, ref]})
            )
            lines[-1] = terminal.model_copy(update={"refs": refs}).model_dump_json()
            trace.write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        emit = ctx._emit_record

        def crash_before_terminal(phase, event, **kwargs):
            if phase == "core" and event == "RUN_FINALIZED":
                raise OSError("before terminal append")
            return emit(phase, event, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(ctx, "_emit_record", crash_before_terminal)
            with pytest.raises(OSError, match="before terminal append"):
                ctx.finalize(status="ok", workflow_finalization_ref=ref)
        assert _terminal_records(run_dir) == []

    journal = json.loads(journal_path.read_bytes())
    assert journal["schema_version"] == "2.0"
    assert journal["workflow_finalization_ref"] == ref.model_dump(mode="json")
    assert ref.model_dump(mode="json") in journal["run_manifest"]["outputs"]
    if cut in {"legacy", "legacy_with_terminal"}:
        journal["schema_version"] = "1.0"
        del journal["workflow_finalization_ref"]
    elif cut == "omitted_selection":
        del journal["workflow_finalization_ref"]
    elif cut == "substituted_profile":
        journal["workflow_finalization_ref"] = wrong_ref.model_dump(mode="json")
    elif cut == "missing_receipt":
        digest = str(ref.artifact_id).removeprefix("sha256:")
        blob = store.root / "artifacts" / "sha256" / digest[:2] / digest[2:4] / f"{digest}.blob"
        blob.rename(blob.with_suffix(".held"))
    journal_path.write_text(json.dumps(journal), encoding="utf-8")
    before_journal = journal_path.read_bytes()
    before_trace = trace.read_bytes()
    writes = _count_run_manifest_writes(store, monkeypatch)

    if refusal is not None:
        with pytest.raises(run_context._FinalizeRecoveryError, match=refusal):
            run_context.recover_pending_run_finalize(store, run_dir)
        assert writes == []
        assert trace.read_bytes() == before_trace
        assert journal_path.read_bytes() == before_journal
    else:
        # Old journals carry no selection. The prior terminal fact may already carry it.
        recovered = run_context.recover_pending_run_finalize(store, run_dir)
        (terminal,) = _terminal_records(run_dir)
        assert terminal.refs.inputs == ([ref] if cut == "legacy_with_terminal" else [])
        assert terminal.refs.outputs == [recovered]
        assert not journal_path.exists()
        if cut == "legacy_with_terminal":
            assert writes == []
            assert trace.read_bytes() == before_trace


def _leave_legacy_profileless_terminal_journal(
    ctx: RunContext,
    store: FileSystemCAS,
) -> TraceRecord:
    run_dir = ctx.trace_path.parent
    ctx.run_manifest.status = "ok"
    ctx.run_manifest.finished_at = datetime.now(UTC).replace(microsecond=0)
    trace_ref = store.put_bytes(
        ctx.trace_path.read_bytes(),
        PutOptions(kind="core.trace.jsonl", media_type="application/jsonl"),
    )
    ctx._record_ref_owner(trace_ref, writer="RunContext.finalize.trace")
    ctx.run_manifest.trace_ref = trace_ref
    run_context._write_finalize_journal(run_dir, ctx.run_manifest)
    legacy_ref = store.put_json(
        ctx.run_manifest,
        run_context._run_manifest_write_options(ctx.run_manifest),
    )
    assert legacy_ref.manifest_profile_sha256 is None
    ctx._record_ref_owner(legacy_ref, writer="RunContext.finalize.manifest")
    ctx._emit_record(
        "core",
        "RUN_FINALIZED",
        run_terminality=RunTerminality.TERMINAL,
        outputs=[legacy_ref],
        metrics={"status_ok": 1},
    )
    # This is the old writer's durable state immediately before journal clear.
    records = _terminal_records(run_dir)
    assert len(records) == 1
    return records[0]


def _count_run_manifest_writes(
    store: FileSystemCAS,
    monkeypatch: pytest.MonkeyPatch,
) -> list[object]:
    original_put_json = store.put_json
    writes: list[object] = []

    def _counting_put_json(obj, opts=None, canon_spec=None, *, return_selected_profile=False):
        if getattr(opts, "kind", None) == "core.run_manifest":
            writes.append(obj)
        return original_put_json(
            obj,
            opts,
            canon_spec=canon_spec,
            return_selected_profile=return_selected_profile,
        )

    monkeypatch.setattr(store, "put_json", _counting_put_json)
    return writes


def test_recovery_preserves_legacy_profileless_terminal_fact_without_replay(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _run_context_with_output(
        store, tmp_path, run_id="R_legacy_terminal", producer=producer, env_info=env_info
    )
    terminal = _leave_legacy_profileless_terminal_journal(ctx, store)
    legacy_ref = next(ref for ref in terminal.refs.outputs if ref.kind == "core.run_manifest")
    writes = _count_run_manifest_writes(store, monkeypatch)

    recovered = ctx.finalize(status="ok")

    assert recovered == legacy_ref
    assert recovered.manifest_profile_sha256 is None
    assert writes == []
    assert len(_terminal_records(ctx.trace_path.parent)) == 1
    assert (ctx.trace_path.parent / ".finalize-journal.json").exists() is False

    loaded = load_core_run(store=store, run_dir=ctx.trace_path.parent)
    assert loaded is not None
    assert loaded.run_terminality is RunTerminality.TERMINAL
    assert loaded.manifest_ref == legacy_ref
    assert loaded.manifest_ref.manifest_profile_sha256 is None


def test_completed_legacy_read_does_not_create_finalize_lock(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    ctx = _run_context_with_output(
        store,
        tmp_path,
        run_id="R_legacy_completed_read_no_lock",
        producer=producer,
        env_info=env_info,
    )
    run_dir = ctx.trace_path.parent
    terminal = _leave_legacy_profileless_terminal_journal(ctx, store)
    run_context._clear_finalize_journal(run_dir)
    assert not (run_dir / ".finalize.lock").exists()

    loaded = load_core_run(store=store, run_dir=run_dir)

    assert loaded is not None
    assert loaded.manifest_ref is not None
    assert loaded.manifest_ref.manifest_profile_sha256 is None
    assert loaded.manifest_ref == terminal.refs.outputs[0]
    assert not (run_dir / ".finalize.lock").exists()


def test_recovery_reuses_current_full_terminal_ref_after_clear_crash(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _run_context_with_output(
        store, tmp_path, run_id="R_current_terminal", producer=producer, env_info=env_info
    )
    terminal = _leave_current_terminal_journal(ctx, monkeypatch)
    selected_ref = next(ref for ref in terminal.refs.outputs if ref.kind == "core.run_manifest")
    assert selected_ref.manifest_profile_sha256 is not None
    writes = _count_run_manifest_writes(store, monkeypatch)

    recovered = run_context.recover_pending_run_finalize(store, ctx.trace_path.parent)

    assert recovered == selected_ref
    assert writes == []
    assert len(_terminal_records(ctx.trace_path.parent)) == 1
    loaded = load_core_run(store=store, run_dir=ctx.trace_path.parent)
    assert loaded is not None
    assert loaded.manifest_ref == selected_ref
    assert loaded.manifest_ref.manifest_profile_sha256 == selected_ref.manifest_profile_sha256


def test_recovery_writes_once_after_cas_before_event_crash(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _run_context_with_output(
        store, tmp_path, run_id="R_after_cas", producer=producer, env_info=env_info
    )
    original_emit = ctx._emit_record

    def _crash_before_terminal_event(phase, event, **kwargs):
        if phase == "core" and event == "RUN_FINALIZED":
            raise OSError("simulated crash after CAS write")
        return original_emit(phase, event, **kwargs)

    monkeypatch.setattr(ctx, "_emit_record", _crash_before_terminal_event)
    with pytest.raises(OSError, match="after CAS write"):
        ctx.finalize(status="ok")
    monkeypatch.setattr(ctx, "_emit_record", original_emit)
    assert (ctx.trace_path.parent / ".finalize-journal.json").exists()
    assert _terminal_records(ctx.trace_path.parent) == []

    loaded = load_core_run(store=store, run_dir=ctx.trace_path.parent)

    assert loaded is not None
    assert loaded.run_terminality is RunTerminality.TERMINAL
    assert loaded.manifest_ref is not None
    assert loaded.manifest_ref.manifest_profile_sha256 is not None
    assert len(_terminal_records(ctx.trace_path.parent)) == 1
    assert (ctx.trace_path.parent / ".finalize-journal.json").exists() is False


@pytest.mark.parametrize("conflict", ["duplicate-terminal", "foreign-owner"])
def test_recovery_refuses_conflicting_terminal_history_without_writes(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
    conflict: str,
) -> None:
    ctx = _run_context_with_output(
        store, tmp_path, run_id=f"R_conflict_{conflict}", producer=producer, env_info=env_info
    )
    terminal = _leave_current_terminal_journal(ctx, monkeypatch)
    trace_path = ctx.trace_path
    assert trace_path is not None
    if conflict == "duplicate-terminal":
        with trace_path.open("a", encoding="utf-8") as handle:
            handle.write(terminal.model_dump_json(exclude_none=True) + "\n")
    else:
        records = [
            TraceRecord.model_validate_json(line)
            for line in trace_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        index = next(i for i, record in enumerate(records) if record.event == "RUN_FINALIZED")
        records[index] = records[index].model_copy(update={"tenant_id": "foreign-tenant"})
        trace_path.write_text(
            "\n".join(record.model_dump_json(exclude_none=True) for record in records) + "\n",
            encoding="utf-8",
        )
    writes = _count_run_manifest_writes(store, monkeypatch)

    with pytest.raises(run_context._FinalizeRecoveryError):
        run_context.recover_pending_run_finalize(store, ctx.trace_path.parent)

    assert writes == []
    assert (ctx.trace_path.parent / ".finalize-journal.json").exists()
    assert len(_terminal_records(ctx.trace_path.parent)) == (
        2 if conflict == "duplicate-terminal" else 1
    )


def test_recovery_rejects_same_content_id_with_conflicting_manifest_profile(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _run_context_with_output(
        store, tmp_path, run_id="R_profile_conflict", producer=producer, env_info=env_info
    )
    terminal = _leave_current_terminal_journal(ctx, monkeypatch)
    original_ref = next(ref for ref in terminal.refs.outputs if ref.kind == "core.run_manifest")
    original_manifest = store.get_manifest(original_ref)
    conflicting_ref = store.put_bytes(
        store.get_bytes(original_ref),
        PutOptions(
            kind="core.run_manifest",
            media_type="application/json",
            schema=original_manifest.artifact_schema,
            producer=ProducerInfo(component="tests.foreign-run-manifest", version="0"),
            env=original_manifest.env,
            inputs=original_manifest.inputs,
        ),
        return_selected_profile=True,
    )
    assert conflicting_ref.artifact_id == original_ref.artifact_id
    assert conflicting_ref.manifest_profile_sha256 is not None
    assert conflicting_ref.manifest_profile_sha256 != original_ref.manifest_profile_sha256
    trace_path = ctx.trace_path
    assert trace_path is not None
    records = [
        TraceRecord.model_validate_json(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    index = next(i for i, record in enumerate(records) if record.event == "RUN_FINALIZED")
    records[index].refs.outputs = [
        conflicting_ref if ref.kind == "core.run_manifest" else ref
        for ref in records[index].refs.outputs
    ]
    trace_path.write_text(
        "\n".join(record.model_dump_json(exclude_none=True) for record in records) + "\n",
        encoding="utf-8",
    )
    writes = _count_run_manifest_writes(store, monkeypatch)

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_finalize_manifest_write_profile_mismatch",
    ):
        run_context.recover_pending_run_finalize(store, ctx.trace_path.parent)

    assert writes == []
    assert (ctx.trace_path.parent / ".finalize-journal.json").exists()
    assert len(_terminal_records(ctx.trace_path.parent)) == 1


def test_recovery_refuses_terminal_event_when_cas_proof_is_deleted(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _run_context_with_output(
        store, tmp_path, run_id="R_missing_terminal_proof", producer=producer, env_info=env_info
    )
    terminal = _leave_current_terminal_journal(ctx, monkeypatch)
    selected_ref = next(ref for ref in terminal.refs.outputs if ref.kind == "core.run_manifest")
    blob_path, _ = store._paths(selected_ref.artifact_id)
    blob_path.unlink()
    writes = _count_run_manifest_writes(store, monkeypatch)

    with pytest.raises(run_context._FinalizeRecoveryError):
        run_context.recover_pending_run_finalize(store, ctx.trace_path.parent)

    assert writes == []
    assert (ctx.trace_path.parent / ".finalize-journal.json").exists()
    assert len(_terminal_records(ctx.trace_path.parent)) == 1


def test_core_loader_refuses_terminal_manifest_bytes_that_disagree_with_journal(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _run_context_with_output(
        store, tmp_path, run_id="R_payload_conflict", producer=producer, env_info=env_info
    )
    terminal = _leave_current_terminal_journal(ctx, monkeypatch)
    original_ref = next(ref for ref in terminal.refs.outputs if ref.kind == "core.run_manifest")
    changed_manifest = ctx.run_manifest.model_copy(update={"status": "failed"})
    conflicting_ref = store.put_json(
        changed_manifest,
        run_context._run_manifest_write_options(changed_manifest),
        return_selected_profile=True,
    )
    assert conflicting_ref.artifact_id != original_ref.artifact_id
    assert conflicting_ref.manifest_profile_sha256 is not None
    trace_path = ctx.trace_path
    assert trace_path is not None
    records = [
        TraceRecord.model_validate_json(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    index = next(i for i, record in enumerate(records) if record.event == "RUN_FINALIZED")
    records[index].refs.outputs = [
        conflicting_ref if ref.kind == "core.run_manifest" else ref
        for ref in records[index].refs.outputs
    ]
    trace_path.write_text(
        "\n".join(record.model_dump_json(exclude_none=True) for record in records) + "\n",
        encoding="utf-8",
    )
    writes = _count_run_manifest_writes(store, monkeypatch)

    with pytest.raises(run_context._FinalizeRecoveryError):
        load_core_run(store=store, run_dir=ctx.trace_path.parent)

    assert writes == []
    assert (ctx.trace_path.parent / ".finalize-journal.json").exists()
    assert len(_terminal_records(ctx.trace_path.parent)) == 1


def test_run_owner_snapshot_round_trips_through_core_canonical_codec(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_owner_snapshot_core_canonical_round_trip"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    run.suspend_for_resume()

    trace_path = run_dir / "trace.jsonl"
    start = TraceRecord.model_validate_json(trace_path.read_text(encoding="utf-8").splitlines()[0])
    assert start.event == "RUN_STARTED"
    owner_ref = start.refs.outputs[0]
    payload = store.get_bytes(owner_ref)
    decoded = from_canonical_bytes(payload)

    assert isinstance(decoded, dict)
    assert decoded["schema_version"] == "1.0.2"
    assert "access_scope_sha256" in decoded
    assert decoded["access_scope_sha256"] is None
    assert "previous_snapshot_ref" in decoded
    assert decoded["previous_snapshot_ref"] is None
    assert "runtime_invocation_tail_ref" in decoded
    assert decoded["runtime_invocation_tail_ref"] is None
    assert isinstance(decoded["run_manifest"]["started_at"], datetime)
    snapshot = RunOwnerSnapshot.model_validate(decoded)
    assert snapshot.run_manifest.started_at == start.ts
    assert to_canonical_bytes(snapshot, CanonSpec(exclude_none=False)) == payload

    manifest = store.get_manifest(owner_ref)
    assert manifest.artifact_schema is not None
    assert manifest.artifact_schema.version == "1.0.2"
    assert manifest.canon is not None
    assert manifest.canon.exclude_none is False
    assert manifest.inputs[0].artifact_id == bundle_ref.artifact_id
    assert manifest.inputs[0].manifest_profile_sha256 == bundle_ref.manifest_profile_sha256
    assert store.verify(owner_ref).ok


def test_legacy_v101_owner_bytes_remain_exact_and_read_as_unbound_history(
    store: FileSystemCAS,
    tmp_path: Path,
    producer: Any,
    env_info: Any,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_owner_snapshot_legacy_v101_read"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    run.suspend_for_resume()

    legacy_snapshot = RunOwnerSnapshotV101(
        schema_version="1.0.1",
        run_manifest=run.run_manifest.model_copy(deep=True),
        access_scope_sha256=None,
        previous_snapshot_ref=None,
    )
    old_wire = to_canonical_bytes(legacy_snapshot, CanonSpec(exclude_none=False))
    legacy_ref = store.put_json(
        legacy_snapshot,
        run_context._run_owner_snapshot_write_options(legacy_snapshot),
        canon_spec=CanonSpec(exclude_none=False),
        return_selected_profile=True,
    )
    assert store.get_bytes(legacy_ref) == old_wire
    assert store.verify(legacy_ref).ok
    legacy_manifest = store.get_manifest(legacy_ref)
    assert legacy_manifest.artifact_schema is not None
    assert legacy_manifest.artifact_schema.version == "1.0.1"
    decoded_legacy = run_context._validate_run_owner_snapshot_ref(
        store,
        legacy_ref,
        require_registry_profile=False,
    )
    assert type(decoded_legacy) is RunOwnerSnapshotV101
    assert decoded_legacy.schema_version == "1.0.1"
    assert getattr(decoded_legacy, "runtime_invocation_tail_ref", None) is None

    trace_path = run_dir / "trace.jsonl"
    records = [
        TraceRecord.model_validate_json(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert records[0].event == "RUN_STARTED"
    records[0].refs.outputs = [legacy_ref]
    trace_path.write_text(
        "\n".join(record.model_dump_json(exclude_none=True) for record in records) + "\n",
        encoding="utf-8",
    )

    # Historical v1.0.1 owner chains remain readable, but an absent attempt tail
    # does not become a positive selection binding.
    assert run_context._read_runtime_invocation_attempts(store, trace_path, run_id=run_id) == []


@pytest.mark.parametrize(
    "damage",
    ["missing-access-scope", "missing-previous-snapshot", "legacy-r379-format"],
)
def test_run_owner_snapshot_refuses_missing_required_nullable_wire_fields(
    damage: str,
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = f"R_owner_snapshot_bad_wire_{damage}"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    run.suspend_for_resume()

    trace_path = run_dir / "trace.jsonl"
    records = [
        TraceRecord.model_validate_json(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    original_ref = records[0].refs.outputs[0]
    decoded = from_canonical_bytes(store.get_bytes(original_ref))
    assert isinstance(decoded, dict)
    valid_snapshot = RunOwnerSnapshot.model_validate(decoded)
    options = run_context._run_owner_snapshot_write_options(valid_snapshot)
    malformed = dict(decoded)
    canon_spec = CanonSpec(exclude_none=False)
    writer_options = options
    if damage == "missing-access-scope":
        malformed.pop("access_scope_sha256")
    elif damage == "missing-previous-snapshot":
        malformed.pop("previous_snapshot_ref")
    else:
        # Reproduce the exact R379 persisted profile: tagged datetime plus
        # excluded required-null fields, old schema and old CanonInfo.
        malformed["schema_version"] = "1.0.0"
        # The R379 Pydantic writer omitted these required nullable keys under
        # exclude_none=True; a raw dict would otherwise preserve explicit nulls.
        malformed.pop("access_scope_sha256")
        malformed.pop("previous_snapshot_ref")
        canon_spec = CanonSpec()
        writer_options = replace(
            options,
            schema=SchemaInfo(name=run_context._RUN_OWNER_SNAPSHOT_SCHEMA, version="1.0.0"),
            canon=CanonInfo.from_spec(canon_spec),
        )
    malformed_ref = store.put_json(
        malformed,
        writer_options,
        canon_spec=canon_spec,
        return_selected_profile=True,
    )
    if damage == "legacy-r379-format":
        legacy_manifest = store.get_manifest(malformed_ref)
        assert legacy_manifest.artifact_schema is not None
        assert legacy_manifest.artifact_schema.version == "1.0.0"
        assert legacy_manifest.canon is not None and legacy_manifest.canon.exclude_none is True
    records[0].refs.outputs = [malformed_ref]
    trace_path.write_text(
        "\n".join(record.model_dump_json(exclude_none=True) for record in records) + "\n",
        encoding="utf-8",
    )
    before = trace_path.read_bytes()

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_resume_owner_snapshot_schema_invalid",
    ):
        RunContext.resume(
            store,
            run_id=run_id,
            run_dir=run_dir,
            registry_bundle=bundle_ref,
            producer=producer,
            env=env_info,
            access_scope=None,
        )

    assert trace_path.read_bytes() == before
    assert store.verify(malformed_ref).ok
    assert [record.event for record in _terminal_records(run_dir)] == []


@pytest.mark.parametrize(
    "damage",
    ["ownerless", "profileless", "deleted-bytes", "start-time", "registry-profileless"],
)
def test_incomplete_resume_requires_the_exact_selected_owner_snapshot(
    damage: str,
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(
        store, selected_profile=damage != "registry-profileless"
    )
    run_dir = tmp_path / "runs" / f"R_resume_owner_{damage}"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=f"R_resume_owner_{damage}",
    )
    run.suspend_for_resume()
    trace_path = run_dir / "trace.jsonl"
    records = [
        TraceRecord.model_validate_json(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    owner = records[0]
    assert owner.event == "RUN_STARTED"
    owner_ref = owner.refs.outputs[0]
    if damage == "ownerless":
        owner.refs.outputs = []
    elif damage == "profileless":
        owner.refs.outputs = [owner_ref.model_copy(update={"manifest_profile_sha256": None})]
    elif damage == "deleted-bytes":
        blob_path, _manifest_path = store._paths(owner_ref.artifact_id)
        blob_path.unlink()
    elif damage == "start-time":
        owner.ts += timedelta(seconds=1)
    else:
        assert damage == "registry-profileless"
    trace_path.write_text(
        "\n".join(record.model_dump_json(exclude_none=True) for record in records) + "\n",
        encoding="utf-8",
    )
    before = trace_path.read_bytes()

    with pytest.raises(run_context._FinalizeRecoveryError, match="run_resume_"):
        RunContext.resume(
            store,
            run_id=run.run_manifest.run_id,
            run_dir=run_dir,
            registry_bundle=bundle_ref,
            producer=producer,
            env=env_info,
            access_scope=None,
        )

    assert trace_path.read_bytes() == before
    assert [record.event for record in _terminal_records(run_dir)] == []


@pytest.mark.parametrize("mismatch", ["registry", "producer", "environment", "scope"])
def test_incomplete_resume_rejects_changed_owner_inputs(
    mismatch: str,
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    scope = AccessScope.for_service(
        tenant_id="tenant-resume-owner",
        cell_id="cell-resume-owner",
        spiffe_id="spiffe://policyos/resume-owner",
    )
    run_dir = tmp_path / "runs" / f"R_resume_owner_mismatch_{mismatch}"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=f"R_resume_owner_mismatch_{mismatch}",
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id,
        access_scope=scope,
    )
    run.suspend_for_resume()
    before = (run_dir / "trace.jsonl").read_bytes()
    resume_registry = bundle_ref
    resume_producer = producer
    resume_env = env_info
    resume_scope = scope
    if mismatch == "registry":
        current = bundle_ref.manifest_profile_sha256
        replacement = "0" if current is None or current[7] != "0" else "1"
        resume_registry = bundle_ref.model_copy(
            update={"manifest_profile_sha256": "sha256:" + replacement * 64}
        )
    elif mismatch == "producer":
        resume_producer = producer.model_copy(update={"version": f"{producer.version}-different"})
    elif mismatch == "environment":
        resume_env = env_info.model_copy(update={"platform": f"{env_info.platform}-different"})
    else:
        resume_scope = AccessScope.for_service(
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            spiffe_id="spiffe://policyos/other-owner",
        )

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_resume_owner_inputs_mismatch",
    ):
        RunContext.resume(
            store,
            run_id=run.run_manifest.run_id,
            run_dir=run_dir,
            registry_bundle=resume_registry,
            producer=resume_producer,
            env=resume_env,
            access_scope=resume_scope,
        )

    assert (run_dir / "trace.jsonl").read_bytes() == before
    assert [record.event for record in _terminal_records(run_dir)] == []


def test_incomplete_resume_restores_versioned_manifest_and_finishes_once(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_resume_owner_snapshot_chain"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    run.update_manifest(execution_profile="profile-e02", control_job_id="job-e02")
    output_ref = store.put_json(
        {"result": "resume"},
        PutOptions(kind="core.output", media_type="application/json"),
    )
    run.add_output(output_ref)
    run.suspend_for_resume()

    resumed = RunContext.resume(
        store,
        run_id=run_id,
        run_dir=run_dir,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        access_scope=None,
    )
    assert resumed.run_manifest.execution_profile == "profile-e02"
    assert resumed.run_manifest.control_job_id == "job-e02"
    assert resumed.run_manifest.outputs == [output_ref]
    run_ref = resumed.finalize(status="ok")

    records = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert sum(record.event == "RUN_STARTED" for record in records) == 1
    assert sum(record.event == "RUN_CONTEXT_SNAPSHOT" for record in records) == 1
    assert sum(record.event == "RUN_RESUMED" for record in records) == 1
    assert sum(record.event == "RUN_FINALIZED" for record in records) == 1
    terminal = load_core_run(store=store, run_dir=run_dir)
    assert terminal is not None
    assert terminal.manifest_ref == run_ref
    assert terminal.run_terminality is RunTerminality.TERMINAL


def test_start_refuses_a_second_start_but_allows_explicit_resume(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_start_then_explicit_resume"
    run_dir = tmp_path / "runs" / run_id
    first = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    first.suspend_for_resume()
    trace_path = run_dir / "trace.jsonl"
    before = trace_path.read_bytes()

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_start_existing_lifecycle",
    ):
        RunContext.start(
            store,
            bundle_ref,
            producer=producer,
            env=env_info,
            run_dir=run_dir,
            run_id=run_id,
        )

    assert trace_path.read_bytes() == before
    resumed = RunContext.resume(
        store,
        run_id=run_id,
        run_dir=run_dir,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        access_scope=None,
    )
    resumed.finalize(status="ok")
    assert len(_terminal_records(run_dir)) == 1


def test_tenant_run_snapshot_resume_and_terminal_profiles_keep_manifest_owner(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    tenant_id = "tenant-run-owner-profile"
    cell_id = "cell-run-owner-profile"
    scope = AccessScope.for_service(
        tenant_id=tenant_id,
        cell_id=cell_id,
        spiffe_id="spiffe://policyos/run-owner-profile",
    )
    tenant_store = store.for_tenant(tenant_id, cell_id)
    run_id = "R_tenant_owner_profile_replay"
    run_dir = tmp_path / "runs" / run_id

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        bundle_ref = _bootstrap_registry_bundle(tenant_store, selected_profile=True)
        run = RunContext.start(
            tenant_store,
            bundle_ref,
            producer=producer,
            env=env_info,
            run_dir=run_dir,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            access_scope=scope,
        )
        first_owner_ref = run._owner_snapshot_ref
        assert first_owner_ref is not None
        expected_context = ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
        assert tenant_store.get_manifest(first_owner_ref).tenant_context == expected_context

        run.update_manifest(execution_profile="tenant-bound")
        updated_owner_ref = run._owner_snapshot_ref
        assert updated_owner_ref is not None
        assert tenant_store.get_manifest(updated_owner_ref).tenant_context == expected_context
        run.suspend_for_resume()

        resumed = RunContext.resume(
            tenant_store,
            run_id=run_id,
            run_dir=run_dir,
            registry_bundle=bundle_ref,
            producer=producer,
            env=env_info,
            access_scope=scope,
        )
        assert resumed.run_manifest.execution_profile == "tenant-bound"
        resumed_owner_ref = resumed._owner_snapshot_ref
        assert resumed_owner_ref is not None
        assert tenant_store.get_manifest(resumed_owner_ref).tenant_context == expected_context
        terminal_ref = resumed.finalize(status="ok")
        assert tenant_store.get_manifest(terminal_ref).tenant_context == expected_context
        with pytest.raises(
            run_context._FinalizeRecoveryError,
            match="run_finalize_manifest_ref_contract_mismatch",
        ):
            run_context._validate_terminal_run_manifest_ref(
                tenant_store,
                run_manifest=resumed.run_manifest,
                run_ref=terminal_ref.model_copy(update={"manifest_profile_sha256": None}),
                require_selected_profile=False,
            )

    terminal_records = _terminal_records(run_dir)
    assert len(terminal_records) == 1
    assert terminal_records[0].refs.outputs == [terminal_ref]


@pytest.mark.parametrize(
    ("run_tenant_id", "run_cell_id", "stored_tenant_id", "stored_cell_id"),
    [
        ("tenant-owner", "cell-owner", "tenant-other", "cell-owner"),
        ("tenant-owner", "cell-owner", "tenant-owner", "cell-other"),
        (None, None, "tenant-unclaimed", "cell-unclaimed"),
    ],
)
def test_owner_snapshot_refuses_supplied_tenant_profile_that_disagrees_with_run_owner(
    run_tenant_id: str | None,
    run_cell_id: str | None,
    stored_tenant_id: str,
    stored_cell_id: str,
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = f"R_owner_profile_mismatch_{stored_tenant_id}_{stored_cell_id}"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=tmp_path / "runs" / run_id,
        run_id=run_id,
        tenant_id=run_tenant_id,
        cell_id=run_cell_id,
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    snapshot = run_context._validate_run_owner_snapshot_ref(store, owner_ref)
    options = run_context._run_owner_snapshot_write_options(snapshot)
    wrong_profile_ref = _write_selected_manifest_view_for_test(
        store,
        owner_ref,
        replace(
            options,
            tenant_context=ArtifactTenantContextInfo(
                tenant_id=stored_tenant_id,
                cell_id=stored_cell_id,
            ),
        ),
    )

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_resume_owner_snapshot_tenant_context_mismatch",
    ):
        run_context._validate_run_owner_snapshot_ref(store, wrong_profile_ref)
    run.suspend_for_resume()


def test_owner_snapshot_accepts_only_exact_selected_legacy_profile_without_tenant_context(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_owner_snapshot_legacy_profile"
    scope = AccessScope.for_service(
        tenant_id="tenant-legacy-owner",
        cell_id="cell-legacy-owner",
        spiffe_id="spiffe://policyos/legacy-owner",
    )
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id,
        access_scope=scope,
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    snapshot = run_context._validate_run_owner_snapshot_ref(store, owner_ref)
    legacy_options = replace(
        run_context._run_owner_snapshot_write_options(snapshot),
        tenant_context=None,
    )
    legacy_ref = _write_selected_manifest_view_for_test(
        store,
        owner_ref,
        legacy_options,
    )
    assert legacy_ref.manifest_profile_sha256 is not None
    assert store.get_manifest(legacy_ref).tenant_context is None
    assert run_context._validate_run_owner_snapshot_ref(store, legacy_ref) == snapshot

    trace_path = run_dir / "trace.jsonl"
    start_record = TraceRecord.model_validate_json(trace_path.read_text(encoding="utf-8"))
    start_record = start_record.model_copy(
        update={
            "refs": TraceRefs(
                inputs=start_record.refs.inputs,
                outputs=[legacy_ref],
            )
        }
    )
    trace_path.write_text(start_record.model_dump_json(exclude_none=True) + "\n", encoding="utf-8")
    run.suspend_for_resume()
    resumed = RunContext.resume(
        store,
        run_id=run_id,
        run_dir=run_dir,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        access_scope=scope,
    )
    assert resumed.run_manifest.tenant_id == scope.tenant_id
    terminal_ref = resumed.finalize(status="ok")
    assert store.get_manifest(terminal_ref).tenant_context == ArtifactTenantContextInfo(
        tenant_id=scope.tenant_id,
        cell_id=scope.cell_id,
    )

    profileless_ref = legacy_ref.model_copy(update={"manifest_profile_sha256": None})
    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_resume_owner_snapshot_ref_invalid",
    ):
        run_context._validate_run_owner_snapshot_ref(store, profileless_ref)
    monkeypatch.setattr(FileSystemCAS, "get_raw_manifest_bytes", None)
    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_resume_owner_snapshot_tenant_context_mismatch_legacy_profile_not_proven",
    ):
        run_context._validate_run_owner_snapshot_ref(store, legacy_ref)
    monkeypatch.undo()

    legacy_view_path = store._layout.view_manifest_path(
        legacy_ref.artifact_id,
        legacy_ref.manifest_profile_sha256,
    )
    legacy_view_path.write_bytes(legacy_view_path.read_bytes() + b" ")
    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_resume_owner_snapshot_tenant_context_mismatch_legacy_profile_mismatch",
    ):
        run_context._validate_run_owner_snapshot_ref(store, legacy_ref)


def test_worker_trace_receipt_merges_once_through_parent_context(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / "R_worker_receipt_merge"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id="R_worker_receipt_merge",
    )
    output_ref = store.put_json(
        {"candidate": "worker output"},
        PutOptions(kind="core.worker_candidate", media_type="application/json"),
        return_selected_profile=True,
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    event = TraceRecord(
        run_id=run.run_manifest.run_id,
        phase="worker",
        event="NODE_OUTPUT_CANDIDATE",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
        refs={"outputs": [output_ref]},
    )
    before = (run_dir / "trace.jsonl").read_bytes()
    invocation_id = "a" * 64

    run.merge_worker_events(
        invocation_id=invocation_id,
        dispatch_sha256="1" * 64,
        owner_snapshot_ref=owner_ref,
        records=[event],
    )

    records = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [record.event for record in records[1:]] == [
        "WORKER_INVOCATION_STARTED",
        "NODE_OUTPUT_CANDIDATE",
        "WORKER_INVOCATION_COMPLETED",
    ]
    assert records[1].worker_invocation_id == invocation_id
    assert records[2].worker_invocation_id == invocation_id
    assert records[3].worker_invocation_id == invocation_id
    assert records[1].worker_dispatch_sha256 == "1" * 64
    assert records[2].worker_dispatch_sha256 == "1" * 64
    assert records[3].worker_dispatch_sha256 == "1" * 64
    assert records[2].ts == event.ts
    assert records[1].refs.inputs == [owner_ref]
    assert records[1].worker_receipt_count == 1
    assert store.verify(output_ref).ok
    assert (run_dir / "trace.jsonl").read_bytes() != before

    after = (run_dir / "trace.jsonl").read_bytes()
    with pytest.raises(run_context._FinalizeRecoveryError, match="worker_receipt_replay"):
        run.merge_worker_events(
            invocation_id=invocation_id,
            dispatch_sha256="1" * 64,
            owner_snapshot_ref=owner_ref,
            records=[event],
        )
    assert (run_dir / "trace.jsonl").read_bytes() == after
    run.suspend_for_resume()


def test_worker_receipt_applies_verified_run_manifest_and_io_operations(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / "R_worker_manifest_operations"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id="R_worker_manifest_operations",
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    input_ref = store.put_json(
        {"source": "worker input"},
        PutOptions(kind="core.worker_input", media_type="application/json"),
        return_selected_profile=True,
    )
    output_ref = store.put_json(
        {"source": "worker output"},
        PutOptions(kind="core.worker_output", media_type="application/json"),
        return_selected_profile=True,
    )
    worker_manifest = run.run_manifest.model_copy(deep=True)
    worker_manifest.execution_profile = "candidate-profile"
    updated_owner_ref = run_context._persist_run_owner_snapshot(
        store,
        run_manifest=worker_manifest,
        access_scope_sha256=run_context._access_scope_sha256(run.access_scope),
        previous_snapshot_ref=owner_ref,
    )
    records = [
        TraceRecord(
            run_id=run.run_manifest.run_id,
            phase="core",
            event="RUN_CONTEXT_SNAPSHOT",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
            refs={"outputs": [updated_owner_ref]},
        ),
        TraceRecord(
            run_id=run.run_manifest.run_id,
            phase="core",
            event="RUN_INPUT_ADDED",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
            refs={"inputs": [input_ref]},
        ),
        TraceRecord(
            run_id=run.run_manifest.run_id,
            phase="core",
            event="RUN_OUTPUT_ADDED",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
            refs={"outputs": [output_ref]},
        ),
    ]

    run.merge_worker_events(
        invocation_id="f" * 64,
        dispatch_sha256="6" * 64,
        owner_snapshot_ref=owner_ref,
        records=records,
    )

    assert run.run_manifest.execution_profile == "candidate-profile"
    assert run.run_manifest.inputs[-1] == input_ref
    assert run.run_manifest.outputs[-1] == output_ref
    assert run._owner_snapshot_ref == updated_owner_ref
    durable = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [record.event for record in durable[-5:]] == [
        "WORKER_INVOCATION_STARTED",
        "RUN_CONTEXT_SNAPSHOT",
        "RUN_INPUT_ADDED",
        "RUN_OUTPUT_ADDED",
        "WORKER_INVOCATION_COMPLETED",
    ]
    assert durable[-3].refs.inputs == [input_ref]
    assert durable[-2].refs.outputs == [output_ref]
    run.suspend_for_resume()


def test_worker_receipt_recovers_typed_operation_prefix_without_reapplying_effects(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / "R_worker_operation_prefix"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id="R_worker_operation_prefix",
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    input_ref = store.put_json(
        {"source": "worker input"},
        PutOptions(kind="core.worker_input", media_type="application/json"),
        return_selected_profile=True,
    )
    worker_manifest = run.run_manifest.model_copy(deep=True)
    worker_manifest.execution_profile = "worker-profile-after-prefix"
    updated_owner_ref = run_context._persist_run_owner_snapshot(
        store,
        run_manifest=worker_manifest,
        access_scope_sha256=run_context._access_scope_sha256(run.access_scope),
        previous_snapshot_ref=owner_ref,
    )
    events = [
        TraceRecord(
            run_id=run.run_manifest.run_id,
            phase="core",
            event="RUN_CONTEXT_SNAPSHOT",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
            refs={"outputs": [updated_owner_ref]},
        ),
        TraceRecord(
            run_id=run.run_manifest.run_id,
            phase="core",
            event="RUN_INPUT_ADDED",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
            refs={"inputs": [input_ref]},
        ),
    ]
    sink = run.trace
    emit_many = sink.emit_many

    def _append_typed_prefix(records) -> None:
        emit_many(records[:3])
        raise OSError("simulated crash after typed operation prefix")

    monkeypatch.setattr(sink, "emit_many", _append_typed_prefix)
    with pytest.raises(OSError, match="typed operation prefix"):
        run.merge_worker_events(
            invocation_id="7" * 64,
            dispatch_sha256="8" * 64,
            owner_snapshot_ref=owner_ref,
            records=events,
        )
    durable_prefix = (run_dir / "trace.jsonl").read_bytes()
    assert run.run_manifest.execution_profile is None
    assert input_ref not in run.run_manifest.inputs
    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="worker_receipt_prefix_binding_mismatch",
    ):
        run.merge_worker_events(
            invocation_id="7" * 64,
            dispatch_sha256="9" * 64,
            owner_snapshot_ref=owner_ref,
            records=events,
        )
    assert (run_dir / "trace.jsonl").read_bytes() == durable_prefix
    monkeypatch.setattr(sink, "emit_many", emit_many)

    run.merge_worker_events(
        invocation_id="7" * 64,
        dispatch_sha256="8" * 64,
        owner_snapshot_ref=owner_ref,
        records=events,
    )

    assert run.run_manifest.execution_profile == "worker-profile-after-prefix"
    assert run.run_manifest.inputs.count(input_ref) == 1
    durable = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert sum(record.event == "RUN_CONTEXT_SNAPSHOT" for record in durable) == 1
    assert sum(record.event == "RUN_INPUT_ADDED" for record in durable) == 1
    assert sum(record.event == "WORKER_INVOCATION_COMPLETED" for record in durable) == 1
    run.suspend_for_resume()


def test_worker_trace_receipt_recovers_only_an_exact_complete_record_prefix(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / "R_worker_receipt_prefix"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id="R_worker_receipt_prefix",
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    events = [
        TraceRecord(
            run_id=run.run_manifest.run_id,
            phase="worker",
            event=f"candidate_{index}",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
        )
        for index in range(2)
    ]
    sink = run.trace
    emit_many = sink.emit_many

    def _append_only_prefix(records) -> None:
        emit_many(records[:2])
        raise OSError("simulated crash after a complete JSONL record prefix")

    monkeypatch.setattr(sink, "emit_many", _append_only_prefix)
    with pytest.raises(OSError, match="simulated crash"):
        run.merge_worker_events(
            invocation_id="b" * 64,
            dispatch_sha256="2" * 64,
            owner_snapshot_ref=owner_ref,
            records=events,
        )
    prefix = (run_dir / "trace.jsonl").read_bytes()
    monkeypatch.setattr(sink, "emit_many", emit_many)

    run.merge_worker_events(
        invocation_id="b" * 64,
        dispatch_sha256="2" * 64,
        owner_snapshot_ref=owner_ref,
        records=events,
    )

    records = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert sum(record.event == "WORKER_INVOCATION_STARTED" for record in records) == 1
    assert sum(record.event == "candidate_0" for record in records) == 1
    assert sum(record.event == "candidate_1" for record in records) == 1
    assert sum(record.event == "WORKER_INVOCATION_COMPLETED" for record in records) == 1
    assert (run_dir / "trace.jsonl").read_bytes().startswith(prefix)
    run.suspend_for_resume()


def test_incomplete_worker_receipt_refuses_resume_and_finalization(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_worker_incomplete_resume_refusal"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    events = [
        TraceRecord(
            run_id=run_id,
            phase="worker",
            event="candidate",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
        )
    ]
    sink = run.trace
    emit_many = sink.emit_many

    def _append_start_only(records) -> None:
        emit_many(records[:1])
        raise OSError("simulated crash after receipt start")

    monkeypatch.setattr(sink, "emit_many", _append_start_only)
    with pytest.raises(OSError, match="receipt start"):
        run.merge_worker_events(
            invocation_id="9" * 64,
            dispatch_sha256="a" * 64,
            owner_snapshot_ref=owner_ref,
            records=events,
        )
    before = (run_dir / "trace.jsonl").read_bytes()

    with pytest.raises(run_context._FinalizeRecoveryError, match="worker_receipt_incomplete"):
        run.finalize(status="ok")

    assert (run_dir / "trace.jsonl").read_bytes() == before
    assert not store.root.joinpath("runs", run_id, "finalized.json").exists()
    with pytest.raises(run_context._FinalizeRecoveryError, match="worker_receipt_incomplete"):
        RunContext.resume(
            store,
            run_id=run_id,
            run_dir=run_dir,
            registry_bundle=bundle_ref,
            producer=producer,
            env=env_info,
            access_scope=None,
        )
    assert (run_dir / "trace.jsonl").read_bytes() == before


def test_resume_recovers_exact_incomplete_worker_prefix_without_double_applying_manifest_ops(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_worker_resume_prefix_recovery"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    input_ref = store.put_json(
        {"source": "worker input"},
        PutOptions(kind="core.worker_input", media_type="application/json"),
        return_selected_profile=True,
    )
    worker_manifest = run.run_manifest.model_copy(deep=True)
    worker_manifest.execution_profile = "resumed-worker-profile"
    updated_owner_ref = run_context._persist_run_owner_snapshot(
        store,
        run_manifest=worker_manifest,
        access_scope_sha256=run_context._access_scope_sha256(run.access_scope),
        previous_snapshot_ref=owner_ref,
    )
    events = [
        TraceRecord(
            run_id=run_id,
            phase="core",
            event="RUN_CONTEXT_SNAPSHOT",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
            refs={"outputs": [updated_owner_ref]},
        ),
        TraceRecord(
            run_id=run_id,
            phase="core",
            event="RUN_INPUT_ADDED",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
            refs={"inputs": [input_ref]},
        ),
    ]
    invocation_id = "e" * 64
    dispatch_digest = "f" * 64
    sink = run.trace
    emit_many = sink.emit_many

    def _append_complete_snapshot_prefix(records) -> None:
        emit_many(records[:2])
        raise OSError("simulated worker writer crash after snapshot prefix")

    monkeypatch.setattr(sink, "emit_many", _append_complete_snapshot_prefix)
    with pytest.raises(OSError, match="snapshot prefix"):
        run.merge_worker_events(
            invocation_id=invocation_id,
            dispatch_sha256=dispatch_digest,
            owner_snapshot_ref=owner_ref,
            records=events,
        )
    prefix = (run_dir / "trace.jsonl").read_bytes()

    # Model process death: OS releases the lease, but no lifecycle cleanup or
    # trace repair ran in the crashed writer.
    assert run._active_lease is not None
    run._active_lease.release()
    run._active_lease = None
    run._closed = True
    run._suspended = True

    with pytest.raises(run_context._FinalizeRecoveryError, match="worker_receipt_incomplete"):
        RunContext.resume(
            store,
            run_id=run_id,
            run_dir=run_dir,
            registry_bundle=bundle_ref,
            producer=producer,
            env=env_info,
            access_scope=None,
            allow_incomplete_worker_invocation_id="1" * 64,
        )
    assert (run_dir / "trace.jsonl").read_bytes() == prefix

    resumed = RunContext.resume(
        store,
        run_id=run_id,
        run_dir=run_dir,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        access_scope=None,
        allow_incomplete_worker_invocation_id=invocation_id,
    )
    assert resumed._owner_snapshot_ref == owner_ref
    assert resumed.run_manifest.execution_profile is None
    assert input_ref not in resumed.run_manifest.inputs

    resumed.merge_worker_events(
        invocation_id=invocation_id,
        dispatch_sha256=dispatch_digest,
        owner_snapshot_ref=owner_ref,
        records=events,
    )
    assert resumed.run_manifest.execution_profile == "resumed-worker-profile"
    assert resumed.run_manifest.inputs.count(input_ref) == 1
    assert resumed._owner_snapshot_ref == updated_owner_ref
    records = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert sum(record.event == "RUN_CONTEXT_SNAPSHOT" for record in records) == 1
    assert sum(record.event == "RUN_INPUT_ADDED" for record in records) == 1
    assert sum(record.event == "WORKER_INVOCATION_STARTED" for record in records) == 1
    assert sum(record.event == "WORKER_INVOCATION_COMPLETED" for record in records) == 1
    assert (run_dir / "trace.jsonl").read_bytes().startswith(prefix)
    resumed.suspend_for_resume()


def test_completed_worker_receipt_resume_checks_exact_event_body(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_worker_receipt_body_binding"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    event = TraceRecord(
        run_id=run_id,
        phase="worker",
        event="candidate_original",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
    )
    run.merge_worker_events(
        invocation_id="b" * 64,
        dispatch_sha256="c" * 64,
        owner_snapshot_ref=owner_ref,
        records=[event],
    )
    run.suspend_for_resume()

    trace_path = run_dir / "trace.jsonl"
    records = [
        TraceRecord.model_validate_json(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    event_index = next(
        index for index, record in enumerate(records) if record.event == "candidate_original"
    )
    records[event_index] = records[event_index].model_copy(update={"event": "candidate_tampered"})
    trace_path.write_text(
        "".join(f"{record.model_dump_json(exclude_none=True)}\n" for record in records),
        encoding="utf-8",
    )
    before = trace_path.read_bytes()

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="worker_receipt_completed_body_mismatch",
    ):
        RunContext.resume(
            store,
            run_id=run_id,
            run_dir=run_dir,
            registry_bundle=bundle_ref,
            producer=producer,
            env=env_info,
            access_scope=None,
        )

    assert trace_path.read_bytes() == before


def test_worker_trace_receipt_concurrent_replay_is_admitted_once(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / "R_worker_receipt_concurrent_replay"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id="R_worker_receipt_concurrent_replay",
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    event = TraceRecord(
        run_id=run.run_manifest.run_id,
        phase="worker",
        event="candidate",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
    )

    def _merge() -> str:
        try:
            run.merge_worker_events(
                invocation_id="e" * 64,
                dispatch_sha256="5" * 64,
                owner_snapshot_ref=owner_ref,
                records=[event],
            )
        except run_context._FinalizeRecoveryError as exc:
            return str(exc)
        return "accepted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _index: _merge(), range(2)))

    assert outcomes.count("accepted") == 1
    assert outcomes.count("worker_receipt_replay_refused") == 1
    records = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert sum(record.event == "candidate" for record in records) == 1
    assert sum(record.event == "WORKER_INVOCATION_STARTED" for record in records) == 1
    assert sum(record.event == "WORKER_INVOCATION_COMPLETED" for record in records) == 1
    run.suspend_for_resume()


@pytest.mark.parametrize(
    ("tail", "reason"),
    [
        (b'{"partial":\xff', "run_resume_trace_unreadable"),
        (b'{"partial":', "run_resume_trace_record_invalid"),
    ],
)
def test_worker_trace_receipt_refuses_malformed_tail_without_mutation(
    tail: bytes,
    reason: str,
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / "R_worker_receipt_malformed_tail"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id="R_worker_receipt_malformed_tail",
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    trace_path = run_dir / "trace.jsonl"
    with trace_path.open("ab") as handle:
        handle.write(tail)
    before = trace_path.read_bytes()

    with pytest.raises(run_context._FinalizeRecoveryError, match=reason):
        run.merge_worker_events(
            invocation_id="c" * 64,
            dispatch_sha256="3" * 64,
            owner_snapshot_ref=owner_ref,
            records=[],
        )

    assert trace_path.read_bytes() == before
    assert run._active_lease is not None
    run._active_lease.release()
    run._active_lease = None
    run._closed = True


@pytest.mark.parametrize("damage", ["stale_owner", "lifecycle_event"])
def test_worker_trace_receipt_refuses_stale_or_lifecycle_input_without_mutation(
    damage: str,
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / f"R_worker_receipt_{damage}"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=f"R_worker_receipt_{damage}",
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    if damage == "stale_owner":
        run.update_manifest(execution_profile="updated-after-dispatch")
        records = [
            TraceRecord(
                run_id=run.run_manifest.run_id,
                phase="worker",
                event="candidate",
                tenant_id=run.tenant_id,
                cell_id=run.cell_id,
            )
        ]
        expected = "worker_merge_owner_snapshot_stale"
    else:
        records = [
            TraceRecord(
                run_id=run.run_manifest.run_id,
                phase="worker",
                event="RUN_FINALIZED",
                tenant_id=run.tenant_id,
                cell_id=run.cell_id,
            )
        ]
        expected = "worker_merge_record_scope_or_authority_invalid"
    before = (run_dir / "trace.jsonl").read_bytes()

    with pytest.raises(run_context._FinalizeRecoveryError, match=expected):
        run.merge_worker_events(
            invocation_id="d" * 64,
            dispatch_sha256="4" * 64,
            owner_snapshot_ref=owner_ref,
            records=records,
        )

    assert (run_dir / "trace.jsonl").read_bytes() == before
    run.suspend_for_resume()


def test_start_requires_selected_profile_writer_before_creating_run_state(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store)
    original_put_json = store.put_json

    def legacy_writer(obj, opts, canon_spec=None):
        return original_put_json(obj, opts, canon_spec)

    monkeypatch.setattr(store, "put_json", legacy_writer)
    run_dir = tmp_path / "runs" / "R_selected_profile_writer_required"

    with pytest.raises(
        NotImplementedError,
        match="artifact_store_return_selected_profile_unsupported",
    ):
        RunContext.start(
            store,
            bundle_ref,
            producer=producer,
            env=env_info,
            run_dir=run_dir,
            run_id="R_selected_profile_writer_required",
        )

    assert not run_dir.exists()


@pytest.mark.parametrize("entry_name", ["trace.jsonl", ".finalize-journal.json"])
def test_start_refuses_a_broken_lifecycle_symlink(
    entry_name: str,
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = f"R_broken_lifecycle_link_{entry_name.replace('.', '_')}"
    run_dir = tmp_path / "runs" / run_id
    run_dir.mkdir(parents=True)
    entry_path = run_dir / entry_name
    missing_target = tmp_path / "outside-target.jsonl"
    entry_path.symlink_to(missing_target)

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_start_existing_lifecycle",
    ):
        RunContext.start(
            store,
            bundle_ref,
            producer=producer,
            env=env_info,
            run_dir=run_dir,
            run_id=run_id,
        )

    assert entry_path.is_symlink()
    assert not missing_target.exists()
    assert not (run_dir / "trace.jsonl").is_file()


def test_resume_refuses_an_already_terminal_owner_snapshot(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_resume_terminal_refusal"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    run.finalize(status="ok")
    trace_path = run_dir / "trace.jsonl"
    before = trace_path.read_bytes()

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_resume_trace_not_incomplete",
    ):
        RunContext.resume(
            store,
            run_id=run_id,
            run_dir=run_dir,
            registry_bundle=bundle_ref,
            producer=producer,
            env=env_info,
            access_scope=None,
        )

    assert trace_path.read_bytes() == before


def _worker_manifest_snapshot_event(
    run: RunContext,
    store: FileSystemCAS,
    *,
    execution_profile: str,
) -> tuple[ArtifactRef, list[TraceRecord]]:
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    worker_manifest = run.run_manifest.model_copy(deep=True)
    worker_manifest.execution_profile = execution_profile
    next_owner_ref = run_context._persist_run_owner_snapshot(
        store,
        run_manifest=worker_manifest,
        access_scope_sha256=run_context._access_scope_sha256(run.access_scope),
        previous_snapshot_ref=owner_ref,
    )
    return owner_ref, [
        TraceRecord(
            run_id=run.run_manifest.run_id,
            phase="core",
            event="RUN_CONTEXT_SNAPSHOT",
            tenant_id=run.tenant_id,
            cell_id=run.cell_id,
            refs={"outputs": [next_owner_ref]},
        )
    ]


def test_worker_merge_wins_run_state_lease_before_manifest_update(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / "R_worker_merge_update_order"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id="R_worker_merge_update_order",
    )
    owner_ref, records = _worker_manifest_snapshot_event(
        run,
        store,
        execution_profile="worker-profile",
    )
    original_emit_many = run.trace.emit_many
    merge_append_entered = Event()
    allow_merge_append = Event()
    update_entered = Event()
    update_persist_entered = Event()
    original_persist = run_context._persist_run_owner_snapshot

    def _observe_parent_update_persist(*args, **kwargs):
        if kwargs["run_manifest"].execution_profile == "parent-profile":
            update_persist_entered.set()
        return original_persist(*args, **kwargs)

    def _pause_worker_batch(batch) -> None:
        if any(record.worker_receipt_phase == "started" for record in batch):
            merge_append_entered.set()
            if not allow_merge_append.wait(timeout=10):
                raise TimeoutError("test did not release worker batch append")
        original_emit_many(batch)

    def _update_manifest() -> None:
        update_entered.set()
        run.update_manifest(execution_profile="parent-profile")

    monkeypatch.setattr(run.trace, "emit_many", _pause_worker_batch)
    monkeypatch.setattr(
        run_context,
        "_persist_run_owner_snapshot",
        _observe_parent_update_persist,
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        merge = executor.submit(
            run.merge_worker_events,
            invocation_id="1" * 64,
            dispatch_sha256="2" * 64,
            owner_snapshot_ref=owner_ref,
            records=records,
        )
        assert merge_append_entered.wait(timeout=10)
        update = executor.submit(_update_manifest)
        try:
            assert update_entered.wait(timeout=10)
            assert not update_persist_entered.wait(timeout=0.5), (
                "manifest update persisted while worker admission held the parent lease"
            )
            assert not update.done(), "manifest update crossed the active worker admission"
        finally:
            allow_merge_append.set()
        merge.result(timeout=10)
        update.result(timeout=10)

    assert run.run_manifest.execution_profile == "parent-profile"
    owner_snapshot_ref = run._owner_snapshot_ref
    assert owner_snapshot_ref is not None
    current_snapshot = run_context._validate_run_owner_snapshot_ref(
        store,
        owner_snapshot_ref,
        require_registry_profile=False,
    )
    assert current_snapshot.previous_snapshot_ref is not None
    worker_snapshot = run_context._validate_run_owner_snapshot_ref(
        store,
        current_snapshot.previous_snapshot_ref,
        require_registry_profile=False,
    )
    assert worker_snapshot.run_manifest.execution_profile == "worker-profile"
    durable = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert durable.index(
        next(r for r in durable if r.event == "WORKER_INVOCATION_COMPLETED")
    ) < max(index for index, record in enumerate(durable) if record.event == "RUN_CONTEXT_SNAPSHOT")
    run.suspend_for_resume()


def test_manifest_update_wins_run_state_lease_and_refuses_stale_worker_dispatch(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / "R_update_worker_merge_order"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id="R_update_worker_merge_order",
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    event = TraceRecord(
        run_id=run.run_manifest.run_id,
        phase="worker",
        event="candidate_after_dispatch",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
    )
    original_persist = run_context._persist_run_owner_snapshot
    snapshot_persisted = Event()
    allow_update_to_publish = Event()
    merge_attempted = Event()

    def _pause_snapshot_persist(*args, **kwargs):
        result = original_persist(*args, **kwargs)
        snapshot_persisted.set()
        if not allow_update_to_publish.wait(timeout=10):
            raise TimeoutError("test did not release manifest update")
        return result

    def _merge() -> str:
        merge_attempted.set()
        try:
            run.merge_worker_events(
                invocation_id="3" * 64,
                dispatch_sha256="4" * 64,
                owner_snapshot_ref=owner_ref,
                records=[event],
            )
        except run_context._FinalizeRecoveryError as exc:
            return str(exc)
        return "accepted"

    monkeypatch.setattr(run_context, "_persist_run_owner_snapshot", _pause_snapshot_persist)
    with ThreadPoolExecutor(max_workers=2) as executor:
        update = executor.submit(run.update_manifest, execution_profile="parent-wins")
        assert snapshot_persisted.wait(timeout=10)
        merge = executor.submit(_merge)
        try:
            assert merge_attempted.wait(timeout=10)
            Event().wait(timeout=0.1)
            assert not merge.done(), "stale worker dispatch crossed the owner update"
        finally:
            allow_update_to_publish.set()
        update.result(timeout=10)
        assert merge.result(timeout=10) == "worker_merge_owner_snapshot_stale"

    assert run.run_manifest.execution_profile == "parent-wins"
    trace_after_update = (run_dir / "trace.jsonl").read_bytes()
    assert b"candidate_after_dispatch" not in trace_after_update
    run.suspend_for_resume()


def test_finalize_wins_run_state_lease_and_refuses_late_worker_dispatch(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / "R_finalize_worker_merge_order"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id="R_finalize_worker_merge_order",
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    event = TraceRecord(
        run_id=run.run_manifest.run_id,
        phase="worker",
        event="candidate_after_terminal",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
    )
    original_emit_many = run.trace.emit_many
    terminal_append_entered = Event()
    allow_terminal_append = Event()
    merge_attempted = Event()

    def _pause_terminal_batch(batch) -> None:
        if any(record.event == "RUN_FINALIZED" for record in batch):
            terminal_append_entered.set()
            if not allow_terminal_append.wait(timeout=10):
                raise TimeoutError("test did not release finalization append")
        original_emit_many(batch)

    def _merge() -> str:
        merge_attempted.set()
        try:
            run.merge_worker_events(
                invocation_id="5" * 64,
                dispatch_sha256="6" * 64,
                owner_snapshot_ref=owner_ref,
                records=[event],
            )
        except run_context._FinalizeRecoveryError as exc:
            return str(exc)
        return "accepted"

    monkeypatch.setattr(run.trace, "emit_many", _pause_terminal_batch)
    with ThreadPoolExecutor(max_workers=2) as executor:
        finalize = executor.submit(run.finalize, status="ok")
        assert terminal_append_entered.wait(timeout=10)
        merge = executor.submit(_merge)
        try:
            assert merge_attempted.wait(timeout=10)
            Event().wait(timeout=0.1)
            assert not merge.done(), "worker admission crossed terminal finalization"
        finally:
            allow_terminal_append.set()
        finalize.result(timeout=10)
        assert merge.result(timeout=10) == "worker_merge_parent_run_not_active"

    durable = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert durable[-1].event == "RUN_FINALIZED"
    assert not any(record.event == "candidate_after_terminal" for record in durable)


def test_suspend_wins_run_state_lease_and_refuses_late_worker_dispatch(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / "R_suspend_worker_merge_order"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id="R_suspend_worker_merge_order",
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    event = TraceRecord(
        run_id=run.run_manifest.run_id,
        phase="worker",
        event="candidate_after_suspend",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
    )
    original_read = run_context._read_incomplete_run_trace
    suspend_read_entered = Event()
    allow_suspend_read = Event()
    merge_attempted = Event()
    read_count = 0

    def _pause_suspend_read(run_dir_arg, **kwargs):
        nonlocal read_count
        read_count += 1
        if read_count == 1:
            suspend_read_entered.set()
            if not allow_suspend_read.wait(timeout=10):
                raise TimeoutError("test did not release suspension")
        return original_read(run_dir_arg, **kwargs)

    def _merge() -> str:
        merge_attempted.set()
        try:
            run.merge_worker_events(
                invocation_id="b" * 64,
                dispatch_sha256="c" * 64,
                owner_snapshot_ref=owner_ref,
                records=[event],
            )
        except run_context._FinalizeRecoveryError as exc:
            return str(exc)
        return "accepted"

    monkeypatch.setattr(run_context, "_read_incomplete_run_trace", _pause_suspend_read)
    with ThreadPoolExecutor(max_workers=2) as executor:
        suspend = executor.submit(run.suspend_for_resume)
        assert suspend_read_entered.wait(timeout=10)
        merge = executor.submit(_merge)
        try:
            assert merge_attempted.wait(timeout=10)
            Event().wait(timeout=0.1)
            assert not merge.done(), "worker admission crossed run suspension"
        finally:
            allow_suspend_read.set()
        suspend.result(timeout=10)
        assert merge.result(timeout=10) == "worker_merge_parent_run_not_active"

    durable = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert not any(record.event == "candidate_after_suspend" for record in durable)
    assert not any(record.event == "WORKER_INVOCATION_STARTED" for record in durable)


def test_worker_merge_requires_exact_durable_batch_readback(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_dir = tmp_path / "runs" / "R_worker_merge_readback"
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id="R_worker_merge_readback",
    )
    owner_ref = run._owner_snapshot_ref
    assert owner_ref is not None
    event = TraceRecord(
        run_id=run.run_manifest.run_id,
        phase="worker",
        event="candidate_without_durable_append",
        tenant_id=run.tenant_id,
        cell_id=run.cell_id,
    )
    before_trace = (run_dir / "trace.jsonl").read_bytes()
    before_manifest = run.run_manifest.model_copy(deep=True)
    before_owner = run._owner_snapshot_ref
    monkeypatch.setattr(run.trace, "emit_many", lambda _records: None)

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="worker_merge_trace_readback_mismatch",
    ):
        run.merge_worker_events(
            invocation_id="7" * 64,
            dispatch_sha256="8" * 64,
            owner_snapshot_ref=owner_ref,
            records=[event],
        )

    assert (run_dir / "trace.jsonl").read_bytes() == before_trace
    assert run.run_manifest == before_manifest
    assert run._owner_snapshot_ref == before_owner
    run.suspend_for_resume()


def test_worker_merge_readback_failure_preserves_receipt_for_exact_resume_recovery(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_worker_merge_readback_recovery"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store,
        bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    owner_ref, records = _worker_manifest_snapshot_event(
        run,
        store,
        execution_profile="replayed-worker-profile",
    )
    original_read = run_context._read_incomplete_run_trace
    read_count = 0

    # The first read validates existing trace state; fail the second, after the
    # canonical batch append, to model a reader that cannot confirm the append.
    def _fail_post_append_read(run_dir_arg, **kwargs):
        nonlocal read_count
        read_count += 1
        if read_count == 2:
            raise run_context._FinalizeRecoveryError("simulated_worker_readback_failure")
        return original_read(run_dir_arg, **kwargs)

    monkeypatch.setattr(run_context, "_read_incomplete_run_trace", _fail_post_append_read)
    original_manifest = run.run_manifest.model_copy(deep=True)
    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="worker_merge_trace_readback_failed",
    ):
        run.merge_worker_events(
            invocation_id="9" * 64,
            dispatch_sha256="a" * 64,
            owner_snapshot_ref=owner_ref,
            records=records,
        )

    durable = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [record.event for record in durable[-3:]] == [
        "WORKER_INVOCATION_STARTED",
        "RUN_CONTEXT_SNAPSHOT",
        "WORKER_INVOCATION_COMPLETED",
    ]
    assert run.run_manifest == original_manifest
    assert run._owner_snapshot_ref == owner_ref
    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="worker_receipt_recovery_required",
    ):
        run.update_manifest(execution_profile="must-wait-for-resume")

    monkeypatch.setattr(run_context, "_read_incomplete_run_trace", original_read)
    run.suspend_for_resume()
    resumed = RunContext.resume(
        store,
        run_id=run_id,
        run_dir=run_dir,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        access_scope=None,
    )
    assert resumed.run_manifest.execution_profile == "replayed-worker-profile"
    assert resumed._owner_snapshot_ref == records[0].refs.outputs[0]
    resumed.suspend_for_resume()


def test_run_lease_pins_hold_reopen_until_all_physical_workers_end(
    store: FileSystemCAS,
    tmp_path: Path,
    producer: Any,
    env_info: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_execution_lease_pins"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store=store,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    with run._workflow_execution_guard():
        with pytest.raises(run_context._FinalizeRecoveryError, match="run_workflow_execution_busy"):
            with run._workflow_execution_guard():
                pytest.fail("overlapping workflow admitted")
    original_guard = run._workflow_execution_lock

    class ClosedDuringAcquire:
        def acquire(self, *, blocking: bool) -> bool:
            assert not blocking
            run._closed = True
            return True

        def release(self) -> None:
            run._closed = False

    run._workflow_execution_lock = ClosedDuringAcquire()  # type: ignore[assignment]
    try:
        with pytest.raises(
            run_context._FinalizeRecoveryError, match="run_workflow_owner_not_active"
        ):
            with run._workflow_execution_guard():
                pytest.fail("closed workflow owner admitted")
    finally:
        run._workflow_execution_lock = original_guard
    first = run._pin_active_execution()
    second = run._pin_active_execution()
    run.suspend_for_resume()

    def reopen() -> RunContext:
        return RunContext.resume(
            store,
            run_id=run_id,
            run_dir=run_dir,
            registry_bundle=bundle_ref,
            producer=producer,
            env=env_info,
            access_scope=None,
        )

    with pytest.raises(run_context._FinalizeRecoveryError, match="run_execution_lease_busy"):
        reopen()
    first()
    first()  # physical completion callbacks can race; release is idempotent
    with pytest.raises(run_context._FinalizeRecoveryError, match="run_execution_lease_busy"):
        reopen()
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(second).result()
    second()  # last completion may also be reported more than once
    resumed = reopen()
    lease = resumed._active_lease
    assert lease is not None
    release = lease._release_locked

    def fail_after_real_release() -> None:
        release()
        raise OSError("simulated lease release failure")

    with monkeypatch.context() as patch:
        patch.setattr(lease, "_release_locked", fail_after_real_release)
        with pytest.raises(KeyboardInterrupt) as primary:
            with resumed._workflow_execution_guard():
                resumed.suspend_for_resume()
                raise KeyboardInterrupt("primary interruption")
    assert any("run_workflow_lease_release_failed" in note for note in primary.value.__notes__)
    assert not resumed._workflow_execution_lock.locked()
    with pytest.raises(run_context._FinalizeRecoveryError, match="run_execution_lease_not_active"):
        run._pin_active_execution()


def test_terminal_reader_reconciles_selected_manifest_to_owner_events(
    store: FileSystemCAS, tmp_path: Path, producer: Any, env_info: Any
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_terminal_reader_reconcile"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store=store,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    selected = store.put_json(
        {"value": 1},
        PutOptions(kind="test.payload", media_type="application/json"),
        return_selected_profile=True,
    )
    run.add_input(selected)
    run.add_output(selected)
    run.finalize(status="ok")
    actual = run_context.read_terminal_run(store, run_dir, run_id=run_id, access_scope=None)
    assert actual.run_manifest.inputs == [selected]
    assert actual.run_manifest.outputs == [selected]
    assert actual.run_ref.manifest_profile_sha256 is not None
    assert actual.terminal_inputs == ()
    trace_path = run_dir / "trace.jsonl"
    trace_lines = trace_path.read_text().splitlines()
    trace_path.write_text(
        "\n".join(line for line in trace_lines if '"RUN_INPUT_ADDED"' not in line) + "\n"
    )
    with pytest.raises(run_context._FinalizeRecoveryError):
        run_context.read_terminal_run(store, run_dir, run_id=run_id, access_scope=None)


def test_terminal_invocation_reader_binds_selected_transition_to_sealed_history(
    store: FileSystemCAS, tmp_path: Path, producer: Any, env_info: Any
) -> None:
    from uuid import uuid4

    from polisyos.core.security.tenant_context import (
        reset_current_access_scope,
        set_current_access_scope,
    )

    tenant_id, cell_id = "tenant-terminal-invocations", "cell-terminal-invocations"
    owner = AccessScope.for_service(
        tenant_id=tenant_id, cell_id=cell_id, spiffe_id="spiffe://policyos/terminal-owner"
    )
    viewer = AccessScope.from_dict(
        {"tenant_id": tenant_id, "cell_id": cell_id, "user_sub": "reviewer", "roles": ["viewer"]}
    )
    run_id = "R_terminal_invocation_reader"
    run_dir = tmp_path / "runs" / run_id
    trace_path = run_dir / "trace.jsonl"
    tenant_store = store.for_tenant(tenant_id, cell_id)

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        run = RunContext.start(
            store=tenant_store,
            registry_bundle=_bootstrap_registry_bundle(tenant_store, selected_profile=True),
            producer=producer,
            env=env_info,
            run_id=run_id,
            run_dir=run_dir,
            tenant_id=tenant_id,
            cell_id=cell_id,
            access_scope=owner,
        )
        workflow_ref = tenant_store.put_json(
            {"workflow_id": "terminal_invocation"},
            PutOptions(kind="scientist.workflow_spec", media_type="application/json"),
            return_selected_profile=True,
        )
        state_ref = tenant_store.put_json(
            {"run_id": run_id},
            PutOptions(kind="scientist.experiment_state", media_type="application/json"),
            return_selected_profile=True,
        )
        finalization_ref = tenant_store.put_json(
            {
                "schema_version": "1.0",
                "run_id": run_id,
                "workflow_id": "terminal_invocation",
                "final_state_ref": state_ref.model_dump(),
                "prior_state_ref": state_ref.model_dump(),
                "workflow_spec_ref": workflow_ref.model_dump(),
                "output_bindings": [],
            },
            PutOptions(
                kind="scientist.workflow_state_finalization",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scientist.orchestration.engine.WorkflowStateFinalization",
                    version="1.0",
                ),
                tenant_context=ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id),
            ),
            return_selected_profile=True,
        )
        attempt_id = str(uuid4())
        basis_ref = run._record_runtime_invocation_started(
            attempt_id=attempt_id,
            attempt_number=1,
            workflow_spec_ref=workflow_ref,
            node_alias="terminal_attempt",
            component_id="scientist.test_terminal_attempt@1.0.0",
            input_state_ref=state_ref,
        )
        outcome_ref = run._record_runtime_invocation_completed(
            attempt_id=attempt_id,
            attempt_number=1,
            basis_ref=basis_ref,
            status="ok",
            outcome_state_ref=state_ref,
            output_refs=[],
        )
        run.add_output(finalization_ref)
        manifest_ref = run.finalize(status="ok", workflow_finalization_ref=finalization_ref)
        trace_ref = run.run_manifest.trace_ref
        assert trace_ref is not None and trace_ref.manifest_profile_sha256 is None
        digest = trace_ref.artifact_id.hex
        blob = store.root / "artifacts" / "sha256" / digest[:2] / digest[2:4] / f"{digest}.blob"
        withheld = blob.with_suffix(".withheld")
        live_trace = trace_path.read_bytes()
        fresh = FileSystemCAS(store.root).for_tenant(tenant_id, cell_id)
        read = run_context.read_runtime_invocation_attempts
        selection = {
            "terminal_manifest_ref": manifest_ref,
            "workflow_finalization_ref": finalization_ref,
        }

        token = set_current_access_scope(viewer)
        try:
            with pytest.raises(
                run_context._FinalizeRecoveryError, match="run_resume_owner_inputs_mismatch"
            ):
                run_context.read_terminal_run(fresh, run_dir, run_id=run_id, access_scope=viewer)

            attempts = read(fresh, trace_path, run_id=run_id, **selection)
            assert len(attempts) == 1 and attempts[0].outcome_ref == outcome_ref
            with pytest.raises(
                run_context._FinalizeRecoveryError,
                match="run_terminal_finalization_binding_incomplete",
            ):
                read(fresh, trace_path, run_id=run_id, terminal_manifest_ref=manifest_ref)
            with pytest.raises(
                run_context._FinalizeRecoveryError,
                match="run_finalize_workflow_finalization_not_established",
            ):
                read(
                    fresh,
                    trace_path,
                    run_id=run_id,
                    terminal_manifest_ref=manifest_ref,
                    workflow_finalization_ref=state_ref,
                )

            blob.rename(withheld)
            try:
                assert trace_path.read_bytes() == live_trace
                assert read(fresh, trace_path, run_id=run_id) == attempts
                with pytest.raises(
                    run_context._FinalizeRecoveryError, match="run_terminal_trace_artifact_invalid"
                ):
                    read(fresh, trace_path, run_id=run_id, **selection)
            finally:
                withheld.rename(blob)

            trace_path.write_bytes(b" " + live_trace)
            try:
                with pytest.raises(
                    run_context._FinalizeRecoveryError, match="run_terminal_trace_artifact_mismatch"
                ):
                    read(fresh, trace_path, run_id=run_id, **selection)
            finally:
                trace_path.write_bytes(live_trace)
            assert read(fresh, trace_path, run_id=run_id, **selection) == attempts
        finally:
            reset_current_access_scope(token)


def test_started_record_binds_selected_admission_and_budget_resource(
    store: FileSystemCAS, tmp_path: Path, producer: Any, env_info: Any
) -> None:
    from uuid import uuid4

    from polisyos.core.run.manifest import RunInvocationStarted

    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_started_admission_binding"
    run = RunContext.start(
        store=store,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=tmp_path / "runs" / run_id,
        run_id=run_id,
    )
    workflow_ref = store.put_json(
        {"workflow_id": "selected"},
        PutOptions(kind="scientist.workflow_spec", media_type="application/json"),
        return_selected_profile=True,
    )
    state_ref = store.put_json(
        {"run_id": run_id},
        PutOptions(kind="scientist.experiment_state", media_type="application/json"),
        return_selected_profile=True,
    )
    admission_ref = store.put_json(
        {"profile": "candidate"},
        PutOptions(kind="scientist.workflow_execution_admission", media_type="application/json"),
        return_selected_profile=True,
    )
    ref = run._record_runtime_invocation_started(
        attempt_id=str(uuid4()),
        attempt_number=1,
        workflow_spec_ref=workflow_ref,
        node_alias="a",
        component_id="scientist.test@1.0.0",
        input_state_ref=state_ref,
        execution_budget_contract="admitted_workflow_budget_v1",
        budget_middleware_active=True,
        budget_owner_identity=("ledger", "canon", "local"),
        budget_start_revision=3,
        budget_resource_identity=(1, 2, "ledger.json", 3, 4),
        budget_start_snapshot_sha256="a" * 64,
        invocation_settlement_profile="single_owner_local_v1",
        workflow_execution_admission_ref=admission_ref,
    )
    attempt = run.read_runtime_invocation_attempts()[0]
    assert attempt.basis.schema_version == "1.3"
    assert attempt.basis.workflow_execution_admission_ref == admission_ref
    assert attempt.basis.budget_resource_identity == (1, 2, "ledger.json", 3, 4)
    assert attempt.basis.budget_start_snapshot_sha256 == "a" * 64
    assert any(
        item.role == "workflow_execution_admission"
        and item.manifest_profile_sha256 == admission_ref.manifest_profile_sha256
        for item in store.get_manifest(ref).inputs
    )
    old = attempt.basis.model_dump(mode="python")
    old.update(schema_version="1.2")
    for field_name in (
        "workflow_execution_admission_ref",
        "budget_resource_identity",
        "budget_start_snapshot_sha256",
        "invocation_settlement_profile",
    ):
        old.pop(field_name)
    legacy = RunInvocationStarted.model_validate(old)
    assert all(
        field_name not in legacy.model_dump()
        for field_name in (
            "workflow_execution_admission_ref",
            "budget_resource_identity",
            "budget_start_snapshot_sha256",
            "invocation_settlement_profile",
        )
    )
    with pytest.raises(ValueError, match="legacy_admission_fields_forbidden"):
        RunInvocationStarted.model_validate({**old, "budget_resource_identity": None})
    missing_admission = type(admission_ref).model_validate(
        {**admission_ref.model_dump(mode="python"), "artifact_id": "sha256:" + "f" * 64}
    )
    with pytest.raises(
        run_context._FinalizeRecoveryError, match="run_invocation_record_linked_cas_invalid"
    ):
        run._record_runtime_invocation_started(
            attempt_id=str(uuid4()),
            attempt_number=1,
            workflow_spec_ref=workflow_ref,
            node_alias="b",
            component_id="scientist.test@1.0.0",
            input_state_ref=state_ref,
            execution_budget_contract="admitted_workflow_budget_v1",
            budget_middleware_active=False,
            workflow_execution_admission_ref=missing_admission,
        )
    assert len(run.read_runtime_invocation_attempts()) == 1
    run.suspend_for_resume()


def test_owner_snapshot_with_mislinked_present_invocation_tail_is_rejected(
    store: FileSystemCAS,
    tmp_path: Path,
    producer: Any,
    env_info: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A present but mislinked owner tail cannot fall back to earlier attempts."""
    from uuid import uuid4

    from polisyos.core.run.manifest import RunInvocationStarted
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec

    bundle_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run_id = "R_owner_snapshot_mislinked_present_invocation_tail"
    run_dir = tmp_path / "runs" / run_id
    run = RunContext.start(
        store=store,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
        run_id=run_id,
    )
    component_id = "scientist.node_owner_tail_probe@1.0.0"
    workflow = WorkflowSpec(
        workflow_id="owner_tail_probe",
        nodes=[NodeInvocation(alias="attempt", node_id=component_id)],
    )
    workflow_ref = store.put_json(
        workflow.model_dump(),
        PutOptions(
            kind="scientist.workflow_spec",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scientist.orchestration.engine.WorkflowSpec",
                version="1.0",
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    state = ExperimentState(run_id=run_id)
    input_ref = store.put_json(
        state.model_dump(),
        PutOptions(
            kind="scientist.experiment_state",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scientist.orchestration.engine.ExperimentState",
                version=state.schema_version,
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    run._record_runtime_invocation_started(
        attempt_id=str(uuid4()),
        attempt_number=1,
        workflow_spec_ref=workflow_ref,
        node_alias="attempt",
        component_id=component_id,
        input_state_ref=input_ref,
    )
    original_attempts = run.read_runtime_invocation_attempts()
    assert len(original_attempts) == 1
    assert run.trace_path is not None
    assert (
        run_context.read_runtime_invocation_attempts(store, run.trace_path, run_id=run_id)
        == original_attempts
    )
    owner = run_context.read_run_owner_snapshot(
        store, run.trace_path, run_id=run_id, access_scope=run.access_scope
    )
    assert owner.run_manifest.run_id == run_id
    original = original_attempts[0]
    child_dir = tmp_path / "runs" / "R_child_selected_parent"
    child = RunContext.start_child(
        run,
        store=store,
        parent_basis_ref=original.basis_ref,
        run_id="R_child_selected_parent",
        run_dir=child_dir,
    )
    assert child.run_manifest.parent_run_id == run_id
    assert original.basis_ref in child.run_manifest.inputs
    assert child.run_manifest.registry_bundle == run.run_manifest.registry_bundle
    assert child.run_manifest.tenant_id == run.run_manifest.tenant_id
    assert child.run_manifest.cell_id == run.run_manifest.cell_id
    child.suspend_for_resume()
    with pytest.raises(ValueError, match="child_run_requires_actual_parent_owner"):
        RunContext.start_child(
            run,
            store=FileSystemCAS(tmp_path / "foreign-cas"),
            parent_basis_ref=original.basis_ref,
            run_id="R_child_foreign_store",
            run_dir=tmp_path / "runs" / "R_child_foreign_store",
        )
    foreign_basis = original.basis_ref.model_copy(update={"artifact_id": "sha256:" + "f" * 64})
    with pytest.raises(ValueError, match="child_run_parent_attempt_not_active"):
        RunContext.start_child(
            run,
            store=store,
            parent_basis_ref=foreign_basis,
            run_id="R_child_foreign_basis",
            run_dir=tmp_path / "runs" / "R_child_foreign_basis",
        )
    with (
        tenant_scope(None, tenant_id="other-tenant", cell_id="other-cell"),
        pytest.raises(ValueError, match="child_run_parent_scope_mismatch"),
    ):
        RunContext.start_child(
            run,
            store=store,
            parent_basis_ref=original.basis_ref,
            run_id="R_child_wrong_scope",
            run_dir=tmp_path / "runs" / "R_child_wrong_scope",
        )
    with pytest.raises(
        run_context.ChildRunStartUnknownError, match="child_run_start_outcome_unknown"
    ):
        RunContext.start_child(
            run,
            store=store,
            parent_basis_ref=original.basis_ref,
            run_id="R_child_selected_parent",
            run_dir=child_dir,
        )
    partial_dir = tmp_path / "runs" / "R_child_partial_start"
    starts = 0

    def interrupted_start(_cls: Any, *_args: Any, **_kwargs: Any) -> RunContext:
        nonlocal starts
        starts += 1
        partial_dir.mkdir(parents=True)
        (partial_dir / "partial").write_text("durable partial", encoding="utf-8")
        raise OSError("lost child start acknowledgment")

    with monkeypatch.context() as patch:
        patch.setattr(RunContext, "_start", classmethod(interrupted_start))
        with pytest.raises(run_context.ChildRunStartUnknownError) as unknown:
            RunContext.start_child(
                run,
                store=store,
                parent_basis_ref=original.basis_ref,
                run_id="R_child_partial_start",
                run_dir=partial_dir,
            )
    assert starts == 1
    assert unknown.value.run_id == "R_child_partial_start"
    assert unknown.value.run_dir == partial_dir
    assert (partial_dir / "partial").read_text(encoding="utf-8") == "durable partial"

    original_add_input = RunContext.add_input
    original_suspend = RunContext.suspend_for_resume
    for index, primary_error in enumerate((OSError("binding failed"), KeyboardInterrupt())):
        failing_child = f"R_child_cleanup_primary_{index}"

        def fail_child_binding(
            self: RunContext,
            ref: Any,
            *,
            child_id: str = failing_child,
            error: BaseException = primary_error,
        ) -> None:
            if self.run_manifest.run_id == child_id:
                raise error
            original_add_input(self, ref)

        def fail_after_suspend(self: RunContext, *, child_id: str = failing_child) -> None:
            original_suspend(self)
            if self.run_manifest.run_id == child_id:
                raise SystemExit("cleanup interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(RunContext, "add_input", fail_child_binding)
            patch.setattr(RunContext, "suspend_for_resume", fail_after_suspend)
            expected = run_context.ChildRunStartUnknownError if index == 0 else KeyboardInterrupt
            with pytest.raises(expected) as raised:
                RunContext.start_child(
                    run,
                    store=store,
                    parent_basis_ref=original.basis_ref,
                    run_id=failing_child,
                    run_dir=tmp_path / "runs" / failing_child,
                )
        primary = raised.value.__cause__ if index == 0 else raised.value
        assert primary is primary_error
        assert any("child_start_suspend_failed" in note for note in primary.__notes__)

    def interrupted_control_flow(_cls: Any, *_args: Any, **_kwargs: Any) -> RunContext:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(RunContext, "_start", classmethod(interrupted_control_flow))
        with pytest.raises(KeyboardInterrupt) as interrupted:
            RunContext.start_child(
                run,
                store=store,
                parent_basis_ref=original.basis_ref,
                run_id="R_child_interrupted",
                run_dir=tmp_path / "runs" / "R_child_interrupted",
            )
    assert any("R_child_interrupted" in note for note in interrupted.value.__notes__)
    with monkeypatch.context() as patch:
        patch.setattr(run, "_worker_receipt_recovery_required", True)
        patch.setattr(run, "_worker_receipt_recovery_invocation_id", "a" * 64)
        with pytest.raises(
            run_context._FinalizeRecoveryError, match="worker_receipt_recovery_required"
        ):
            RunContext.start_child(
                run,
                store=store,
                parent_basis_ref=original.basis_ref,
                run_id="R_child_pending_receipt",
                run_dir=tmp_path / "runs" / "R_child_pending_receipt",
            )
    original_bytes = store.get_bytes(original.basis_ref)
    assert b'"execution_budget_contract"' not in original_bytes
    assert b'"execution_deadline_at"' not in original_bytes
    assert (
        to_canonical_bytes(original.basis, run_context._RUN_INVOCATION_RECORD_CANON)
        == original_bytes
    )
    legacy_payload = original.basis.model_dump(mode="python")
    v10_payload = {**legacy_payload, "schema_version": "1.0"}
    v10_payload.pop("implementation_identity", None)
    for payload in (v10_payload, {**v10_payload, "implementation_identity": None}):
        wire = to_canonical_bytes(payload, run_context._RUN_INVOCATION_RECORD_CANON)
        restored = RunInvocationStarted.model_validate(from_canonical_bytes(wire))
        assert to_canonical_bytes(restored, run_context._RUN_INVOCATION_RECORD_CANON) == wire
    with pytest.raises(ValueError, match="legacy_budget_fields_forbidden"):
        RunInvocationStarted.model_validate({**legacy_payload, "execution_budget_contract": None})
    current = RunInvocationStarted.model_validate(
        {
            **legacy_payload,
            "schema_version": "1.2",
            "execution_budget_contract": "admitted_workflow_budget_v1",
            "execution_deadline_at": None,
            "budget_middleware_active": False,
        }
    )
    current_bytes = to_canonical_bytes(current, run_context._RUN_INVOCATION_RECORD_CANON)
    assert b'"execution_budget_contract"' in current_bytes
    assert RunInvocationStarted.model_validate(from_canonical_bytes(current_bytes)) == current
    with pytest.raises(ValueError, match="budget_not_established"):
        RunInvocationStarted.model_validate(
            {**legacy_payload, "schema_version": "1.2", "execution_budget_contract": None}
        )

    malformed = RunInvocationStarted(
        run_id=run_id,
        attempt_id=str(uuid4()),
        attempt_number=2,
        workflow_spec_ref=original.basis.workflow_spec_ref,
        node_alias="attempt",
        component_id=component_id,
        input_state_ref=original.basis.input_state_ref,
        # Deliberately drop the current owner tail: the schema and CAS bytes remain valid.
        previous_record_ref=None,
    )
    malformed_ref = run_context._persist_run_invocation_record(
        store, malformed, run_manifest=run.run_manifest
    )
    current_owner = run_context._validate_run_owner_snapshot_ref(
        store,
        run._owner_snapshot_ref,
        require_registry_profile=False,
    )
    assert isinstance(current_owner, RunOwnerSnapshot)
    bad_snapshot_ref = run_context._persist_run_owner_snapshot(
        store,
        run_manifest=run.run_manifest,
        access_scope_sha256=current_owner.access_scope_sha256,
        previous_snapshot_ref=run._owner_snapshot_ref,
        runtime_invocation_tail_ref=malformed_ref,
    )
    run._emit_record("core", "RUN_CONTEXT_SNAPSHOT", outputs=[bad_snapshot_ref])

    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_resume_invocation_tail_chain_invalid",
    ):
        run.read_runtime_invocation_attempts()
    with pytest.raises(
        run_context._FinalizeRecoveryError,
        match="run_resume_invocation_tail_chain_invalid",
    ):
        run_context.read_runtime_invocation_attempts(store, run.trace_path, run_id=run_id)
    run.suspend_for_resume()
    with pytest.raises(run_context._FinalizeRecoveryError):
        RunContext.start_child(
            run,
            store=store,
            parent_basis_ref=original.basis_ref,
            run_id="R_child_closed_parent",
            run_dir=tmp_path / "runs" / "R_child_closed_parent",
        )


def test_run_context_emit_persists_warning_in_existing_trace_field(
    store: FileSystemCAS, tmp_path: Path, producer, env_info
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store)
    run_dir = tmp_path / "runs" / "R_budget_warning"
    ctx = RunContext.start(
        store=store,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
    )
    warning = WarningRecord(
        code="budget_threshold",
        msg="Budget threshold reached.",
        data={"budget_key": "read"},
    )

    try:
        ctx.emit(
            "scientist.budget",
            "BUDGET_ALERT",
            metrics={"threshold_pct": 80},
            warnings=[warning],
        )
        ctx.emit("test", "NO_WARNING")
        trace_path = run_dir / "trace.jsonl"
        before_invalid = trace_path.read_bytes()
        emit_member = "emit"
        dynamic_emit = getattr(ctx, emit_member)
        with pytest.raises(TypeError, match="run_context_trace_warning_invalid"):
            dynamic_emit("test", "INVALID_WARNING", warnings=[{"code": "bad"}])
        assert trace_path.read_bytes() == before_invalid
    finally:
        ctx.finalize(status="ok")

    records = [
        TraceRecord.model_validate_json(line)
        for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    alert = next(record for record in records if record.event == "BUDGET_ALERT")
    ordinary = next(record for record in records if record.event == "NO_WARNING")
    assert alert.phase == "scientist.budget"
    assert alert.metrics == {"threshold_pct": 80}
    assert alert.warnings == [
        {
            "code": "budget_threshold",
            "msg": "Budget threshold reached.",
            "data": {"budget_key": "read"},
        }
    ]
    assert ordinary.warnings == []
    assert next(record for record in records if record.event == "RUN_STARTED").warnings == []


def test_run_context_warning_argument_preserves_owner_and_closed_guards(
    store: FileSystemCAS, tmp_path: Path, producer, env_info
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store)
    run_dir = tmp_path / "runs" / "R_budget_warning_guards"
    ctx = RunContext.start(
        store=store,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
    )
    warning = WarningRecord(code="budget_threshold", msg="Budget threshold reached.")
    trace_path = run_dir / "trace.jsonl"
    before_reserved = trace_path.read_bytes()
    with pytest.raises(ValueError, match="run_context_owner_event_reserved"):
        ctx.emit("core", "RUN_FINALIZED", warnings=[warning])
    assert trace_path.read_bytes() == before_reserved

    ctx.finalize(status="ok")
    after_finalize = trace_path.read_bytes()
    with pytest.raises(ValueError, match="run_context_writer_closed"):
        ctx.emit("test", "AFTER_CLOSE", warnings=[warning])
    assert trace_path.read_bytes() == after_finalize


def test_run_context_pid_mismatch_refuses_terminal_transitions_and_unlock(
    store: FileSystemCAS,
    tmp_path: Path,
    producer,
    env_info,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store)
    run_dir = tmp_path / "runs" / "R_simulated_inherited_active_lease"
    run = RunContext.start(
        store=store,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
    )
    active_lease = run._active_lease
    assert active_lease is not None
    original_owner_pid = active_lease._owner_pid
    assert original_owner_pid == os.getpid()
    before_trace = (run_dir / "trace.jsonl").read_bytes()

    active_lease._owner_pid = original_owner_pid + 1
    terminal_actions = [
        lambda: run.finalize(status="ok"),
        lambda: RunContext.finalize.__get__(run, RunContext)(status="ok"),
        run.suspend_for_resume,
        lambda: RunContext.suspend_for_resume.__get__(run, RunContext)(),
    ]
    for action in terminal_actions:
        with pytest.raises(
            run_context._FinalizeRecoveryError,
            match="run_execution_lease_inherited_process",
        ):
            action()
        assert run._closed is False
        assert run._suspended is False
        assert (run_dir / "trace.jsonl").read_bytes() == before_trace

    class _FcntlRecorder:
        LOCK_UN = 8

        def __init__(self) -> None:
            self.operations: list[int] = []

        def flock(self, descriptor: int, operation: int) -> None:
            self.operations.append(operation)

    recorder = _FcntlRecorder()
    closed_descriptors: list[int] = []
    thread_lock_releases: list[bool] = []
    child_copy = run_context._RunExecutionLease(tmp_path)
    child_copy._descriptor = 901
    child_copy._fcntl = recorder
    child_copy._owner_pid = os.getpid() + 1
    child_copy._run_key = active_lease._run_key
    child_copy._thread_lock = active_lease._thread_lock

    class _NeverEnterLock:
        def __enter__(self) -> None:
            raise AssertionError("inherited pin lock must not be acquired")

        def __exit__(self, *_args: object) -> bool:
            return False

    with monkeypatch.context() as patcher:
        patcher.setattr(
            run_context.os,
            "close",
            lambda descriptor: closed_descriptors.append(descriptor),
        )
        patcher.setattr(child_copy, "_pin_lock", _NeverEnterLock())
        patcher.setattr(
            child_copy,
            "_release_thread_lock",
            lambda: thread_lock_releases.append(True),
        )
        child_copy.release()
        child_copy.release()
        with pytest.raises(
            run_context._FinalizeRecoveryError,
            match="run_execution_lease_inherited_process",
        ):
            child_copy.acquire()
        with pytest.raises(
            run_context._FinalizeRecoveryError,
            match="run_execution_lease_inherited_process",
        ):
            child_copy.pin()
    assert recorder.operations == []
    assert closed_descriptors == [901]
    assert thread_lock_releases == []
    assert child_copy._descriptor is None
    assert child_copy._owner_pid is None
    assert child_copy._run_key is None
    assert child_copy._thread_lock is None
    assert child_copy._inherited_process_detached is True
    assert active_lease._thread_lock is not None and active_lease._thread_lock.locked()

    active_lease._owner_pid = original_owner_pid
    run.finalize(status="ok")


def _assert_fork_inherited_run_lease_cannot_terminalize_or_unlock_parent(
    store: FileSystemCAS,
    tmp_path: Path,
    producer: ProducerInfo,
    env_info: EnvInfo,
) -> None:
    bundle_ref = _bootstrap_registry_bundle(store)
    run_dir = tmp_path / "runs" / "R_fork_inherited_active_lease"
    run = RunContext.start(
        store=store,
        registry_bundle=bundle_ref,
        producer=producer,
        env=env_info,
        run_dir=run_dir,
    )
    active_lease = run._active_lease
    assert active_lease is not None
    assert active_lease._owner_pid == os.getpid()
    before_trace = (run_dir / "trace.jsonl").read_bytes()
    before_digest = hashlib.sha256(before_trace).hexdigest()

    terminal_actions = [
        ("instance_finalize", lambda: run.finalize(status="ok")),
        (
            "class_finalize_dispatch",
            lambda: RunContext.finalize.__get__(run, RunContext)(status="ok"),
        ),
        ("instance_suspend", run.suspend_for_resume),
        (
            "class_suspend_dispatch",
            lambda: RunContext.suspend_for_resume.__get__(run, RunContext)(),
        ),
    ]
    try:
        for _, action in terminal_actions:
            child = _fork_run_action(action, run)
            assert child["kind"] == "refused"
            assert child["reason"] == "run_execution_lease_inherited_process"
            assert child["closed"] is False
            assert child["suspended"] is False
            assert child["trace_sha256"] == before_digest
            assert (run_dir / "trace.jsonl").read_bytes() == before_trace
            assert run._closed is False
            assert run._suspended is False

        child_release = _fork_run_action(active_lease.release, run)
        assert child_release["kind"] == "returned"
        assert child_release["closed"] is False
        assert child_release["suspended"] is False
        assert child_release["trace_sha256"] == before_digest
        assert (run_dir / "trace.jsonl").read_bytes() == before_trace

        def _attempt_new_lease() -> str:
            run_context._ACTIVE_RUN_THREAD_LOCKS.clear()
            contender = run_context._RunExecutionLease(run_dir)
            try:
                contender.acquire()
            except run_context._FinalizeRecoveryError as exc:
                return str(exc)
            contender.release()
            return "acquired"

        contender = _fork_run_action(_attempt_new_lease, run)
        assert contender["kind"] == "returned"
        assert contender["value"] == "run_execution_lease_busy"
        assert (run_dir / "trace.jsonl").read_bytes() == before_trace
        assert run._closed is False
        assert run._suspended is False

        run.finalize(status="ok")
        finalized_lines = (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        finalized = [TraceRecord.model_validate_json(line) for line in finalized_lines]
        assert finalized[-1].event == "RUN_FINALIZED"
    finally:
        if not run._closed:
            run.finalize(status="ok")

    child_run_dir = tmp_path / "runs" / "R_fork_child_owned_lease"

    def _start_and_finalize_child_run() -> str:
        child_run = RunContext.start(
            store=store,
            registry_bundle=bundle_ref,
            producer=producer,
            env=env_info,
            run_dir=child_run_dir,
            run_id="R_fork_child_owned_lease",
        )
        child_run.finalize(status="ok")
        return child_run.run_manifest.run_id

    fresh_child = _fork_run_action(_start_and_finalize_child_run, run)
    assert fresh_child["kind"] == "returned"
    assert fresh_child["value"] == "R_fork_child_owned_lease"
    child_trace_lines = (child_run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    child_trace = [TraceRecord.model_validate_json(line) for line in child_trace_lines]
    assert child_trace[-1].event == "RUN_FINALIZED"


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "fork"),
    reason="run execution lease inheritance requires POSIX fork/flock semantics",
)
def test_fork_inherited_run_lease_cannot_terminalize_or_unlock_parent(
    tmp_path: Path,
    producer: ProducerInfo,
    env_info: EnvInfo,
) -> None:
    """Exercise real fork lease inheritance in a fresh, single-threaded process."""
    policy_root = Path(__file__).resolve().parents[4]
    probe_script = r"""
import runpy
import sys
import threading
from pathlib import Path

policy_root = Path(sys.argv[1])
sys.path[:0] = [str(policy_root / "src"), str(policy_root)]
from polisyos.core.artifacts.manifest import EnvInfo, ProducerInfo
from polisyos.core.artifacts.store import FileSystemCAS

namespace = runpy.run_path(sys.argv[2])
if threading.active_count() != 1:
    raise RuntimeError("isolated run lease probe unexpectedly has multiple threads")

tmp_path = Path(sys.argv[3])
producer = ProducerInfo.model_validate_json(sys.argv[4])
env_info = EnvInfo.model_validate_json(sys.argv[5])
store = FileSystemCAS(tmp_path / ".polisyos")
namespace["_assert_fork_inherited_run_lease_cannot_terminalize_or_unlock_parent"](
    store, tmp_path, producer, env_info
)
"""
    probe_env = os.environ.copy()
    probe_env["PYTHONPATH"] = os.pathsep.join(
        (str(policy_root / "src"), str(policy_root))
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            probe_script,
            str(policy_root),
            str(Path(__file__).resolve()),
            str(tmp_path),
            producer.model_dump_json(),
            env_info.model_dump_json(),
        ],
        env=probe_env,
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert completed.returncode == 0, (
        "isolated fork lease probe failed\n"
        f"stdout:\n{completed.stdout}\n"
        f"stderr:\n{completed.stderr}"
    )


def test_artifact_tenant_context_is_bound_to_the_selected_run_owner(
    store: FileSystemCAS,
    producer: Any,
    env_info: Any,
) -> None:
    tenant_id = "tenant-run-context-owner"
    cell_id = "cell-run-context-owner"
    tenant_store = store.for_tenant(tenant_id, cell_id)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        registry_ref = _bootstrap_registry_bundle(tenant_store, selected_profile=True)
        run = RunContext.start(
            store=tenant_store,
            registry_bundle=registry_ref,
            producer=producer,
            env=env_info,
            run_id="R_artifact_tenant_context_owner",
            tenant_id=tenant_id,
            cell_id=cell_id,
            access_scope=None,
        )
        try:
            run.update_manifest(control_job_id="job_artifact_tenant_context_owner")
            assert run.artifact_tenant_context() == ArtifactTenantContextInfo(
                tenant_id=tenant_id,
                cell_id=cell_id,
            )

            run.tenant_id = "tenant-forged"
            with pytest.raises(
                run_context._FinalizeRecoveryError,
                match="timeout_worker_owner_inputs_mismatch",
            ):
                run.artifact_tenant_context()
            run.tenant_id = tenant_id
        finally:
            run.finalize(status="ok")


def test_artifact_tenant_context_preserves_legacy_unscoped_runs_and_refuses_unscoped_jobs(
    store: FileSystemCAS,
    producer: Any,
    env_info: Any,
) -> None:
    registry_ref = _bootstrap_registry_bundle(store, selected_profile=True)
    run = RunContext.start(
        store=store,
        registry_bundle=registry_ref,
        producer=producer,
        env=env_info,
        run_id="R_artifact_tenant_context_unscoped",
        access_scope=None,
    )
    try:
        assert run.artifact_tenant_context() is None
        run.update_manifest(control_job_id="job_without_scope")
        with pytest.raises(
            run_context._FinalizeRecoveryError,
            match="run_owner_control_job_tenant_context_not_established",
        ):
            run.artifact_tenant_context()
    finally:
        run.finalize(status="ok")
