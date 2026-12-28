"""Consumer checkpoint persistence is exact, bounded, and never authoritative."""

from __future__ import annotations

import hashlib
import json
import multiprocessing as mp
import sqlite3
import threading
from pathlib import Path

import pytest

from polisyos.scientist.evidence.claims._pending_checkpoint import (
    ClaimPendingCheckpointStore,
    PendingCheckpointCapacityError,
    PendingCheckpointError,
)

_RESERVE = 3 * 1024**3
_SNAPSHOT = b'{"snapshot":"same exact bytes"}'
_SCHEMA = "policyos.cas.verified-inventory-position.v1"


def _position(snapshot: bytes, count: int) -> bytes:
    return json.dumps(
        {
            "schema_version": _SCHEMA,
            "snapshot_sha256": hashlib.sha256(snapshot).hexdigest(),
            "processed_count": count,
            "last_artifact_id": "sha256:" + f"{count:064x}",
            "prefix_sha256": f"{count:064x}",
            "completion_provenance": "consumer_asserted",
        },
        separators=(",", ":"),
    ).encode()


def _open(
    directory: Path,
    slot_id: str = "claims-a",
    *,
    max_bytes: int = 1_048_576,
) -> ClaimPendingCheckpointStore:
    return ClaimPendingCheckpointStore.open(
        directory,
        slot_id=slot_id,
        max_bytes=max_bytes,
        disk_reserve_bytes=_RESERVE,
    )


def test_checkpoint_round_trip_is_exact_and_slot_local(tmp_path: Path) -> None:
    first = _open(tmp_path, "claims-a")
    second = _open(tmp_path, "claims-b")
    assert first.load() is None
    one = "sha256:" + "1" * 64
    two = "sha256:" + "2" * 64
    position = _position(_SNAPSHOT, 2)
    state = first.commit(
        _SNAPSHOT,
        position,
        iter(((one, b"pending-one"), (two, b"pending-two"))),
        context=b"head/root/packet-v1",
    )

    assert state.snapshot == _SNAPSHOT
    assert state.position == position
    assert state.context == b"head/root/packet-v1"
    assert state.processed_count == 2
    assert state.pending_count == 2
    assert state.predicate_class == "consumer_asserted"
    assert first.get_pending(one) == b"pending-one"
    assert first.count_pending() == 2
    assert list(first.iterate_pending()) == [(one, b"pending-one"), (two, b"pending-two")]
    assert second.load() is None

    first.close()
    with _open(tmp_path, "claims-a") as reopened:
        assert reopened.load() == state
        assert reopened.get_pending(two) == b"pending-two"
        reopened.clear()
        assert reopened.load() is None
    assert second.load() is None
    second.close()


def test_checkpoint_commit_is_atomic_idempotent_and_monotonic(tmp_path: Path) -> None:
    store = _open(tmp_path)
    first_id = "sha256:" + "1" * 64
    second_id = "sha256:" + "2" * 64
    first_position = _position(_SNAPSHOT, 2)
    state = store.commit(_SNAPSHOT, first_position, ((first_id, b"first"),))
    assert state.processed_count == 2

    assert store.commit(_SNAPSHOT, first_position, ((first_id, b"first"),)) == state
    with pytest.raises(PendingCheckpointError, match="entry_conflict"):
        store.commit(_SNAPSHOT, first_position, ((first_id, b"changed"),))
    with pytest.raises(PendingCheckpointError, match="replay_added_entry"):
        store.commit(_SNAPSHOT, first_position, ((second_id, b"late"),))
    with pytest.raises(PendingCheckpointError, match="position_regressed"):
        store.commit(_SNAPSHOT, _position(_SNAPSHOT, 1), ())
    with pytest.raises(PendingCheckpointError, match="snapshot_conflict"):
        store.commit(
            b"a different verified inventory", _position(b"a different verified inventory", 3), ()
        )

    advanced_position = _position(_SNAPSHOT, 3)

    def entries():
        yield second_id, b"second"
        yield "malformed-id", b"must roll back earlier entry"

    with pytest.raises(ValueError, match="artifact_id_invalid"):
        store.commit(_SNAPSHOT, advanced_position, entries())
    assert store.load() == state
    assert store.get_pending(second_id) is None

    advanced = store.commit(_SNAPSHOT, advanced_position, ((second_id, b"second"),))
    assert advanced.processed_count == 3
    assert advanced.pending_count == 2
    store.close()


def test_checkpoint_rejects_symlinks_and_private_path_violations(tmp_path: Path) -> None:
    real_directory = tmp_path / "real"
    real_directory.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real_directory, target_is_directory=True)
    with pytest.raises(OSError):
        _open(link)

    slot = tmp_path / "claims-a"
    slot.mkdir(mode=0o700)
    outside = tmp_path / "outside.sqlite3"
    outside.touch(mode=0o600)
    (slot / "checkpoint.sqlite3").symlink_to(outside)
    with pytest.raises(OSError):
        _open(tmp_path)

    with pytest.raises(ValueError, match="slot_invalid"):
        ClaimPendingCheckpointStore.open(
            tmp_path,
            slot_id="../escape",
            max_bytes=1_048_576,
            disk_reserve_bytes=_RESERVE,
        )


def test_checkpoint_budget_and_disk_reserve_fail_closed(tmp_path: Path, monkeypatch) -> None:
    import polisyos.scientist.evidence.claims._pending_checkpoint as module

    store = _open(tmp_path, max_bytes=32_768)
    payload_id = "sha256:" + "a" * 64
    with pytest.raises(PendingCheckpointCapacityError, match="budget_exceeded"):
        store.commit(_SNAPSHOT, _position(_SNAPSHOT, 1), ((payload_id, b"x" * 100_000),))
    assert store.load() is None

    class Usage:
        free = _RESERVE - 1

    monkeypatch.setattr(module.shutil, "disk_usage", lambda _: Usage())
    with pytest.raises(PendingCheckpointError, match="disk_reserve_unavailable"):
        store.commit(_SNAPSHOT, _position(_SNAPSHOT, 1), ((payload_id, b"small"),))
    assert store.load() is None
    store.close()

    zero_reserve = ClaimPendingCheckpointStore.open(
        tmp_path,
        slot_id="zero-reserve",
        max_bytes=1_048_576,
        disk_reserve_bytes=0,
    )
    zero_reserve.close()
    with pytest.raises(ValueError, match="disk_reserve_invalid"):
        ClaimPendingCheckpointStore.open(
            tmp_path,
            slot_id="negative-reserve",
            max_bytes=1_048_576,
            disk_reserve_bytes=-1,
        )


def test_checkpoint_validates_payload_hashes_on_all_read_paths(tmp_path: Path) -> None:
    store = _open(tmp_path)
    artifact_id = "sha256:" + "b" * 64
    store.commit(_SNAPSHOT, _position(_SNAPSHOT, 1), ((artifact_id, b"good bytes"),))
    with sqlite3.connect(store._database_path) as connection:
        connection.execute("UPDATE pending_entries SET payload = ?", (b"tampered",))
    with pytest.raises(PendingCheckpointError, match="entry_corrupt"):
        store.get_pending(artifact_id)
    with pytest.raises(PendingCheckpointError, match="entry_corrupt"):
        list(store.iterate_pending())
    store.close()


def test_checkpoint_context_is_bound_and_digest_checked(tmp_path: Path) -> None:
    store = _open(tmp_path)
    position = _position(_SNAPSHOT, 1)
    state = store.commit(_SNAPSHOT, position, (), context=b"head-a/root-a/packet-a")
    assert state.context == b"head-a/root-a/packet-a"

    with pytest.raises(PendingCheckpointError, match="context_conflict"):
        store.commit(_SNAPSHOT, position, (), context=b"head-b/root-a/packet-a")
    assert store.load() == state

    with sqlite3.connect(store._database_path) as connection:
        connection.execute(
            "UPDATE checkpoint_state SET context = ? WHERE singleton = 1",
            (b"tampered-context",),
        )
    with pytest.raises(PendingCheckpointError, match="context_corrupt"):
        store.load()
    store.close()


def test_checkpoint_serializes_independent_handles_in_one_process(tmp_path: Path) -> None:
    first = _open(tmp_path)
    second = _open(tmp_path)
    started, finished = threading.Event(), threading.Event()

    def write() -> None:
        started.set()
        second.commit(_SNAPSHOT, _position(_SNAPSHOT, 2), ())
        finished.set()

    first.commit(_SNAPSHOT, _position(_SNAPSHOT, 1), ())
    worker = threading.Thread(target=write)
    worker.start()
    assert started.wait(2)
    worker.join(timeout=5)
    assert finished.is_set() and not worker.is_alive()
    assert first.load() is not None and first.load().processed_count == 2
    first.close()
    second.close()


def _cross_process_checkpoint_writer(directory: str, started, finished, results) -> None:
    started.set()
    try:
        with _open(Path(directory)) as store:
            store.commit(_SNAPSHOT, _position(_SNAPSHOT, 2), ())
        results.put("saved")
    except BaseException as error:
        results.put(str(error))
    finally:
        finished.set()


def test_checkpoint_serializes_separate_processes(tmp_path: Path) -> None:
    store = _open(tmp_path)
    store.commit(_SNAPSHOT, _position(_SNAPSHOT, 1), ())
    context = mp.get_context("spawn")
    started = context.Event()
    finished = context.Event()
    results = context.Queue()
    worker = context.Process(
        target=_cross_process_checkpoint_writer,
        args=(str(tmp_path), started, finished, results),
    )
    with store._connection():
        worker.start()
        assert started.wait(10)
        assert not finished.wait(0.2)
    worker.join(timeout=15)
    assert worker.exitcode == 0 and finished.is_set()
    assert results.get(timeout=2) == "saved"
    assert store.load() is not None and store.load().processed_count == 2
    store.close()


def test_checkpoint_identity_and_modes_are_private(tmp_path: Path) -> None:
    store = _open(tmp_path)
    slot = tmp_path / store.slot_id
    assert slot.stat().st_mode & 0o777 == 0o700
    assert (slot / "checkpoint.lock").stat().st_mode & 0o777 == 0o600
    assert (slot / "checkpoint.sqlite3").stat().st_mode & 0o777 == 0o600
    store.close()
