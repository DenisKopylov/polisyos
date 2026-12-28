"""A resumed owner fences late publishers and preserves compacted history."""

from __future__ import annotations

import hashlib
import os
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.orchestration.engine import checkpoint
from polisyos.scientist.orchestration.engine.state import ExperimentState


def _ref(number: int) -> ArtifactRef:
    digest = hashlib.sha256(str(number).encode()).hexdigest()
    return ArtifactRef(
        artifact_id=f"sha256:{digest}", kind="scientist.checkpoint", media_type="application/json"
    )


def _publish(run_dir, number: int, generation: str | None) -> None:
    checkpoint.update_checkpoint_head(
        run_dir,
        run_id="archive-run",
        checkpoint_ref=_ref(number),
        sequence_number=number,
        node_alias=f"node_{number}",
        writer_pid=os.getpid(),
        writer_hostname=socket.gethostname(),
        owner_generation=generation,
    )


def test_released_and_replaced_owners_cannot_publish_or_compact(tmp_path):
    owner1 = checkpoint.acquire_run_lock(tmp_path, run_id="archive-run", mode="run")
    _publish(tmp_path, 0, owner1.generation)
    owner1.release()
    with pytest.raises(checkpoint.RunLockError, match="not held"):
        _publish(tmp_path, 999, owner1.generation)
    with pytest.raises(checkpoint.RunLockError, match="required"):
        _publish(tmp_path, 999, None)
    (tmp_path / ".checkpoint-owner.json").unlink()
    with pytest.raises(checkpoint.RunLockError, match="required"):
        _publish(tmp_path, 999, None)

    owner2 = checkpoint.acquire_run_lock(tmp_path, run_id="archive-run", mode="resume")
    try:
        _publish(tmp_path, 1, owner2.generation)
        with pytest.raises(checkpoint.RunLockError, match="stale"):
            _publish(tmp_path, 999, owner1.generation)
        with pytest.raises(checkpoint.RunLockError, match="required"):
            _publish(tmp_path, 1000, None)
        with pytest.raises(checkpoint.CheckpointMetadataConflictError, match="regress"):
            _publish(tmp_path, 0, owner2.generation)
        with pytest.raises(checkpoint.RunLockError, match="stale"):
            checkpoint.gc_checkpoints(
                tmp_path,
                policy=checkpoint.CheckpointGCPolicy(max_checkpoints=1),
                current_head_ref=_ref(0),
                run_id="archive-run",
                owner_generation=owner1.generation,
            )
        head = checkpoint.load_checkpoint_head(tmp_path)
        assert head is not None and head.sequence_number == 1 and head.checkpoint_ref == _ref(1)
        history = checkpoint.load_checkpoint_history(tmp_path)
        assert history is not None and [entry.sequence_number for entry in history.entries] == [
            0,
            1,
        ]
        with pytest.raises(checkpoint.RunLockError, match="required"):
            checkpoint.write_checkpoint_history(tmp_path, history)
        with pytest.raises(checkpoint.RunLockError, match="stale"):
            checkpoint.write_checkpoint_history(
                tmp_path, history, run_id="archive-run", owner_generation=owner1.generation
            )
        checkpoint.write_checkpoint_history(
            tmp_path, history, run_id="archive-run", owner_generation=owner2.generation
        )
    finally:
        owner2.release()


def test_owner_release_waits_for_admitted_head_publication(tmp_path, monkeypatch):
    owner = checkpoint.acquire_run_lock(tmp_path, run_id="archive-run", mode="run")
    entered = threading.Event()
    finish = threading.Event()
    release_started = threading.Event()
    released = threading.Event()
    original = checkpoint._update_checkpoint_head_admitted

    def delayed_publication(*args, **kwargs):
        entered.set()
        assert finish.wait(5)
        return original(*args, **kwargs)

    def release_owner():
        release_started.set()
        owner.release()
        released.set()

    monkeypatch.setattr(checkpoint, "_update_checkpoint_head_admitted", delayed_publication)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(_publish, tmp_path, 0, owner.generation)
        assert entered.wait(5)
        releasing = pool.submit(release_owner)
        try:
            assert release_started.wait(5)
            assert not released.wait(0.05)
        finally:
            finish.set()
        writing.result(timeout=5)
        releasing.result(timeout=5)
    next_owner = checkpoint.acquire_run_lock(tmp_path, run_id="archive-run", mode="resume")
    try:
        _publish(tmp_path, 1, next_owner.generation)
        with pytest.raises(checkpoint.RunLockError, match="stale"):
            _publish(tmp_path, 2, owner.generation)
    finally:
        next_owner.release()


def test_crashed_owner_cannot_write_after_another_owner_acquires(tmp_path):
    owner1 = checkpoint.acquire_run_lock(tmp_path, run_id="archive-run", mode="run")
    _publish(tmp_path, 0, owner1.generation)
    # Simulate process death: the OS releases the file lock, while the owner
    # generation file remains as it would after an abrupt exit.
    os.close(owner1.fd)
    with pytest.raises(checkpoint.RunLockError, match="not held"):
        _publish(tmp_path, 8, owner1.generation)
    owner2 = checkpoint.acquire_run_lock(tmp_path, run_id="archive-run", mode="resume")
    try:
        with pytest.raises(checkpoint.RunLockError, match="stale"):
            _publish(tmp_path, 9, owner1.generation)
        _publish(tmp_path, 1, owner2.generation)
    finally:
        owner2.release()


def test_owner_generation_is_enforced_in_a_fresh_process(tmp_path):
    owner1 = checkpoint.acquire_run_lock(tmp_path, run_id="archive-run", mode="run")
    _publish(tmp_path, 0, owner1.generation)
    owner1.release()
    owner2 = checkpoint.acquire_run_lock(tmp_path, run_id="archive-run", mode="resume")
    code = """
import hashlib, os, socket, sys
from pathlib import Path
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.scientist.orchestration.engine.checkpoint import RunLockError, update_checkpoint_head
run_dir, current, stale = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def publish(number, generation):
    ref = ArtifactRef(artifact_id='sha256:' + hashlib.sha256(str(number).encode()).hexdigest(),
                      kind='scientist.checkpoint', media_type='application/json')
    update_checkpoint_head(run_dir, run_id='archive-run', checkpoint_ref=ref,
        sequence_number=number, node_alias=f'node_{number}', writer_pid=os.getpid(),
        writer_hostname=socket.gethostname(), owner_generation=generation)
publish(1, current)
for number, generation in ((999, stale), (1000, None)):
    try:
        publish(number, generation)
    except RunLockError:
        pass
    else:
        raise AssertionError('stale or unbound process published a checkpoint')
"""
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-c", code, str(tmp_path), owner2.generation, owner1.generation],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        head = checkpoint.load_checkpoint_head(tmp_path)
        assert head is not None and head.sequence_number == 1
        assert head.writer_pid != os.getpid()
    finally:
        owner2.release()


def test_restored_hook_keeps_the_owner_generation(tmp_path):
    store = FileSystemCAS(tmp_path)
    run_id = "archive-run"
    run_dir = tmp_path / "runs" / run_id
    owner1 = checkpoint.acquire_run_lock(run_dir, run_id=run_id, mode="run")
    state = ExperimentState(run_id=run_id, params={"phase": "EXECUTE", "step": 0})
    hook = checkpoint.CASCheckpointHook(
        store=store, run_dir=run_dir, run_lock_generation=owner1.generation
    )

    def write(selected_hook, node_number: int):
        state.params["step"] = node_number
        return selected_hook.on_node_complete(
            state=state,
            alias=f"node_{node_number}",
            node_id="scientist.node_noop@1.0.0",
            completed_nodes=[f"node_{i}" for i in range(node_number + 1)],
            workflow_id="wf_owner",
            workflow_fingerprint="a" * 64,
            cache_entry_ref=None,
        )

    try:
        assert write(hook, 0) is not None
        metadata = hook.export_runtime_metadata()
        assert metadata is not None and metadata["owner_generation"] == owner1.generation
        restored = checkpoint.restore_checkpoint_hook_from_runtime_metadata(metadata)
        assert restored is not None and write(restored, 1) is not None
    finally:
        owner1.release()
    owner2 = checkpoint.acquire_run_lock(run_dir, run_id=run_id, mode="resume")
    try:
        before = checkpoint.load_checkpoint_head(run_dir)
        with pytest.raises(checkpoint.RunLockError, match="stale"):
            write(restored, 2)
        removed = dict(metadata)
        removed.pop("owner_generation")
        unbound = checkpoint.restore_checkpoint_hook_from_runtime_metadata(removed)
        assert unbound is not None
        with pytest.raises(checkpoint.RunLockError, match="required"):
            write(unbound, 1)
        assert checkpoint.load_checkpoint_head(run_dir) == before
        (run_dir / checkpoint.CHECKPOINT_HISTORY_FILENAME).unlink()
        with pytest.raises(checkpoint.RunLockError, match="stale"):
            checkpoint.resolve_latest_checkpoint(
                store, run_id, run_dir=run_dir, owner_generation=owner1.generation
            )
        recovered = checkpoint.resolve_latest_checkpoint(
            store, run_id, run_dir=run_dir, owner_generation=owner2.generation
        )
        assert recovered is not None and recovered[0].sequence_number == 1
        assert sorted(
            entry.sequence_number for entry in checkpoint.iter_archived_checkpoint_history(run_dir)
        ) == [0, 1]
    finally:
        owner2.release()


@pytest.mark.asyncio
async def test_async_hook_cannot_publish_after_owner_changes(tmp_path):
    store = FileSystemCAS(tmp_path)
    run_id = "async-archive-run"
    run_dir = tmp_path / "runs" / run_id
    owner1 = checkpoint.acquire_run_lock(run_dir, run_id=run_id, mode="run")
    state = ExperimentState(run_id=run_id, params={"phase": "EXECUTE", "step": 0})
    hook = checkpoint.CASCheckpointHook(
        store=store, run_dir=run_dir, run_lock_generation=owner1.generation
    )

    async def write(index: int):
        state.params["step"] = index
        return await hook.on_node_complete_async(
            state=state,
            alias=f"node_{index}",
            node_id="scientist.node_noop@1.0.0",
            completed_nodes=[f"node_{i}" for i in range(index + 1)],
            workflow_id="wf_async_owner",
            workflow_fingerprint="b" * 64,
            cache_entry_ref=None,
        )

    try:
        assert await write(0) is not None
    finally:
        owner1.release()
    owner2 = checkpoint.acquire_run_lock(run_dir, run_id=run_id, mode="resume")
    try:
        before = checkpoint.load_checkpoint_head(run_dir)
        with pytest.raises(checkpoint.RunLockError, match="stale"):
            await write(1)
        assert checkpoint.load_checkpoint_head(run_dir) == before
    finally:
        owner2.release()


def test_compaction_archives_readable_history_before_removal(tmp_path, monkeypatch):
    owner = checkpoint.acquire_run_lock(tmp_path, run_id="archive-run", mode="run")
    try:
        for index in range(5):
            _publish(tmp_path, index, owner.generation)
        original = checkpoint._write_checkpoint_history_admitted

        def fail_compaction(*args, **kwargs):
            raise OSError("simulated crash before compaction")

        monkeypatch.setattr(checkpoint, "_write_checkpoint_history_admitted", fail_compaction)
        with pytest.raises(OSError, match="simulated crash"):
            checkpoint.gc_checkpoints(
                tmp_path,
                policy=checkpoint.CheckpointGCPolicy(max_checkpoints=1),
                current_head_ref=_ref(4),
                run_id="archive-run",
                owner_generation=owner.generation,
            )
        active = checkpoint.load_checkpoint_history(tmp_path)
        assert active is not None and [entry.sequence_number for entry in active.entries] == list(
            range(5)
        )
        assert sorted(
            entry.sequence_number for entry in checkpoint.iter_archived_checkpoint_history(tmp_path)
        ) == list(range(5))

        monkeypatch.setattr(checkpoint, "_write_checkpoint_history_admitted", original)
        assert (
            checkpoint.gc_checkpoints(
                tmp_path,
                policy=checkpoint.CheckpointGCPolicy(max_checkpoints=1),
                current_head_ref=_ref(4),
                run_id="archive-run",
                owner_generation=owner.generation,
            )
            == 3
        )
        active = checkpoint.load_checkpoint_history(tmp_path)
        assert active is not None and [entry.sequence_number for entry in active.entries] == [3, 4]
        archived = list(checkpoint.iter_archived_checkpoint_history(tmp_path))
        assert sorted(entry.sequence_number for entry in archived) == list(range(5))
        assert len(list((tmp_path / "checkpoint-history-archive").glob("*.json"))) == 5
        segment = next((tmp_path / "checkpoint-history-archive").glob("*.json"))
        segment.write_bytes(segment.read_bytes() + b" ")
        with pytest.raises(checkpoint.CheckpointCorruptedError, match="digest mismatch"):
            list(checkpoint.iter_archived_checkpoint_history(tmp_path))
    finally:
        owner.release()


def test_retention_profile_accepts_more_than_legacy_caps(tmp_path):
    policy = checkpoint.CheckpointGCPolicy(max_checkpoints=1001, max_age_hours=24 * 365)
    assert policy.max_checkpoints == 1001 and policy.max_age_hours == 24 * 365
    with pytest.raises(ValueError):
        checkpoint.CheckpointGCPolicy(max_age_hours=float("inf"))
    _publish(tmp_path, 0, None)
    assert (
        checkpoint.gc_checkpoints(
            tmp_path,
            policy=checkpoint.CheckpointGCPolicy(max_checkpoints=1001, max_age_hours=1e300),
            current_head_ref=_ref(0),
        )
        == 0
    )


def test_run_lock_does_not_write_through_a_symlink(tmp_path):
    target = tmp_path / "existing-file"
    target.write_text("preserve existing content")
    (tmp_path / checkpoint.RUN_LOCK_FILENAME).symlink_to(target)
    with pytest.raises(checkpoint.RunLockError, match="could not be opened"):
        checkpoint.acquire_run_lock(tmp_path, run_id="archive-run", mode="run")
    assert target.read_text() == "preserve existing content"


def test_compaction_archives_distinct_history_for_the_same_reference(tmp_path):
    shared = _ref(0)
    now = datetime.now(UTC)
    heads = [
        checkpoint.CheckpointHead(
            run_id="archive-run",
            checkpoint_ref=shared,
            sequence_number=index,
            node_alias=f"node_{index}",
            writer_pid=os.getpid(),
            writer_hostname="test",
            updated_at=now + timedelta(seconds=index),
        )
        for index in range(2)
    ]
    history = checkpoint.CheckpointHistory(
        entries=[checkpoint._history_entry_from_head(head) for head in heads]
    )
    # Model a legacy index that predates the archive.
    (tmp_path / checkpoint.CHECKPOINT_HISTORY_FILENAME).write_text(history.model_dump_json())
    assert (
        checkpoint.gc_checkpoints(tmp_path, policy=checkpoint.CheckpointGCPolicy(max_checkpoints=1))
        == 1
    )
    archived = list(checkpoint.iter_archived_checkpoint_history(tmp_path))
    assert {entry.node_alias for entry in archived} == {"node_0", "node_1"}


def test_published_head_detects_missing_link_and_entry_without_rewriting_prior_links(tmp_path):
    store = FileSystemCAS(tmp_path)
    run_id = "anchored-history"
    run_dir = tmp_path / "runs" / run_id
    owner = checkpoint.acquire_run_lock(run_dir, run_id=run_id, mode="run")
    hook = checkpoint.CASCheckpointHook(
        store=store, run_dir=run_dir, run_lock_generation=owner.generation
    )
    state = ExperimentState(run_id=run_id, params={"phase": "EXECUTE", "step": 0})
    snapshots = {}
    try:
        for index in range(3):
            state.params["step"] = index
            hook.on_node_complete(
                state=state,
                alias=f"node_{index}",
                node_id="scientist.node_noop@1.0.0",
                completed_nodes=[f"node_{i}" for i in range(index + 1)],
                workflow_id="wf_anchored",
                workflow_fingerprint="c" * 64,
                cache_entry_ref=None,
            )
            head = checkpoint.load_checkpoint_head(run_dir)
            assert head is not None and head.history_tip_sha256 is not None
            link_file = run_dir / "checkpoint-history-links" / f"{head.history_tip_sha256}.json"
            snapshots[link_file] = link_file.read_bytes()
            assert all(path.read_bytes() == data for path, data in snapshots.items())

        assert head.history_count == 3 and head.history_start_sequence == 0
        selected_store = checkpoint.FileSystemCheckpointStore(
            run_dir, owner_generation=owner.generation
        )
        selected_store.write_head(run_id, head)
        assert selected_store.read_head(run_id) == head
        wrong_head = head.model_copy(update={"history_tip_sha256": "f" * 64})
        with pytest.raises(checkpoint.CheckpointMetadataConflictError, match="not selected"):
            selected_store.write_head(run_id, wrong_head)
        altered_writer = head.model_copy(update={"writer_hostname": "another-host"})
        with pytest.raises(checkpoint.CheckpointCorruptedError, match="does not match the head"):
            list(checkpoint.iter_verified_checkpoint_history(run_dir, head=altered_writer))
        assert [
            entry.sequence_number for entry in checkpoint.iter_verified_checkpoint_history(run_dir)
        ] == [2, 1, 0]
        top = checkpoint._read_checkpoint_history_link(run_dir, head.history_tip_sha256)
        assert top.previous_digest is not None
        middle_path = run_dir / "checkpoint-history-links" / f"{top.previous_digest}.json"
        middle = checkpoint._read_checkpoint_history_link(run_dir, top.previous_digest)
        middle_bytes = middle_path.read_bytes()
        middle_path.unlink()
        with pytest.raises(checkpoint.CheckpointCorruptedError, match="history link is missing"):
            list(checkpoint.iter_verified_checkpoint_history(run_dir))
        with pytest.raises(checkpoint.CheckpointCorruptedError, match="history link is missing"):
            checkpoint.resolve_latest_checkpoint(store, run_id, run_dir=run_dir)
        middle_path.write_bytes(middle_bytes)
        assert len(list(checkpoint.iter_verified_checkpoint_history(run_dir))) == 3

        entry_path = run_dir / "checkpoint-history-archive" / f"{middle.history_digest}.json"
        entry_bytes = entry_path.read_bytes()
        entry_path.unlink()
        with pytest.raises(checkpoint.CheckpointCorruptedError, match="history entry is missing"):
            list(checkpoint.iter_verified_checkpoint_history(run_dir))
        entry_path.write_bytes(entry_bytes)
        assert len(list(checkpoint.iter_verified_checkpoint_history(run_dir))) == 3

        history = list(checkpoint.iter_verified_checkpoint_history(run_dir, verify_store=store))
        old_blob, _ = store._paths(history[-1].checkpoint_ref.artifact_id)
        old_bytes = old_blob.read_bytes()
        old_blob.unlink()
        # The pointer archive can still be read, but verifying its archived
        # checkpoint artifacts must report the loss.
        assert len(list(checkpoint.iter_verified_checkpoint_history(run_dir))) == 3
        with pytest.raises(checkpoint.CheckpointCorruptedError, match="artifact unavailable"):
            list(checkpoint.iter_verified_checkpoint_history(run_dir, verify_store=store))
        old_blob.write_bytes(old_bytes)
        assert (
            len(list(checkpoint.iter_verified_checkpoint_history(run_dir, verify_store=store))) == 3
        )
    finally:
        owner.release()


def test_legacy_history_is_explicitly_unanchored_until_new_owned_generation(tmp_path):
    _publish(tmp_path, 0, None)
    with pytest.raises(checkpoint.CheckpointStatusNotEstablishedError, match="not established"):
        list(checkpoint.iter_verified_checkpoint_history(tmp_path))
    owner = checkpoint.acquire_run_lock(tmp_path, run_id="archive-run", mode="resume")
    try:
        _publish(tmp_path, 1, owner.generation)
        head = checkpoint.load_checkpoint_head(tmp_path)
        assert head is not None and head.history_start_sequence == 1 and head.history_count == 1
        assert [
            entry.sequence_number for entry in checkpoint.iter_verified_checkpoint_history(tmp_path)
        ] == [1]
        assert sorted(
            entry.sequence_number for entry in checkpoint.iter_archived_checkpoint_history(tmp_path)
        ) == [0, 1]
    finally:
        owner.release()
