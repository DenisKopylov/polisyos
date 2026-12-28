"""A resumed Claim scan reconciles saved results against a fresh CAS prefix."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactIntegrityError, ArtifactWriteOptions, FileSystemCAS
from polisyos.scientist.evidence.claims._pending_checkpoint_scan import (
    scan_claim_pending_with_checkpoint,
)


def _fixture(tmp_path: Path):
    store = FileSystemCAS(tmp_path / "cas")
    selected = []
    for index in range(8):
        kind = "fixture.pending" if index in {1, 3, 5, 7} else "fixture.other"
        ref = store.put_bytes(
            f"pending-input-{index}".encode(),
            ArtifactWriteOptions(kind=kind, media_type="text/plain"),
        )
        if kind == "fixture.pending":
            selected.append(str(ref.artifact_id))
    directory = tmp_path / "checkpoints"
    directory.mkdir(mode=0o700)
    return store, directory, tuple(sorted(selected))


def _scan(store, directory, evaluate, accept, *, context=b"owner-and-head-a") -> None:
    scan_claim_pending_with_checkpoint(
        store=store,
        checkpoint_directory=directory,
        checkpoint_slot="owner-a",
        checkpoint_max_bytes=1_048_576,
        disk_reserve_bytes=3 * 1024**3,
        checkpoint_every=1,
        context=context,
        scratch_directory=directory,
        scratch_max_bytes=1_048_576,
        resource_profile=None,
        evaluate=evaluate,
        accept=accept,
    )


def test_resume_rechecks_saved_results_and_replays_after_interruption(tmp_path: Path) -> None:
    store, directory, expected = _fixture(tmp_path)
    visited = 0

    def interrupted(artifact_id, kind):
        nonlocal visited
        visited += 1
        if visited == 6:
            raise RuntimeError("simulated consumer interruption")
        return str(artifact_id).encode() if kind == "fixture.pending" else None

    with pytest.raises(RuntimeError, match="simulated consumer interruption"):
        _scan(store, directory, interrupted, lambda _artifact_id, _payload: None)
    restored: list[str] = []
    _scan(
        store,
        directory,
        lambda artifact_id, kind: str(artifact_id).encode() if kind == "fixture.pending" else None,
        lambda artifact_id, _payload: restored.append(str(artifact_id)),
    )
    assert tuple(restored) == expected


def test_changed_cas_snapshot_restarts_the_consumer_from_zero(tmp_path: Path) -> None:
    store, directory, expected = _fixture(tmp_path)

    def evaluate(artifact_id, kind):
        return str(artifact_id).encode() if kind == "fixture.pending" else None

    _scan(store, directory, evaluate, lambda _artifact_id, _payload: None)
    added = store.put_bytes(
        b"new-pending-input",
        ArtifactWriteOptions(kind="fixture.pending", media_type="text/plain"),
    )
    observed: list[str] = []
    _scan(
        store, directory, evaluate, lambda artifact_id, _payload: observed.append(str(artifact_id))
    )
    assert tuple(observed) == tuple(sorted((*expected, str(added.artifact_id))))


def test_changed_owner_context_restarts_without_a_cas_change(tmp_path: Path) -> None:
    store, directory, expected = _fixture(tmp_path)

    def evaluate(artifact_id, kind):
        return str(artifact_id).encode() if kind == "fixture.pending" else None

    _scan(store, directory, evaluate, lambda _artifact_id, _payload: None)
    observed: list[str] = []
    _scan(
        store,
        directory,
        evaluate,
        lambda artifact_id, _payload: observed.append(str(artifact_id)),
        context=b"owner-and-head-b",
    )
    assert tuple(observed) == expected


@pytest.mark.parametrize("tamper", ["missing", "extra"])
def test_resume_rejects_missing_or_extra_saved_consumer_result(tmp_path: Path, tamper: str) -> None:
    store, directory, expected = _fixture(tmp_path)
    _scan(
        store,
        directory,
        lambda artifact_id, kind: str(artifact_id).encode() if kind == "fixture.pending" else None,
        lambda _artifact_id, _payload: None,
    )
    database = directory / "owner-a" / "checkpoint.sqlite3"
    with sqlite3.connect(database) as db:
        if tamper == "missing":
            removed = db.execute(
                "SELECT artifact_id, payload_bytes FROM pending_entries ORDER BY artifact_id LIMIT 1"
            ).fetchone()
            assert removed is not None
            db.execute("DELETE FROM pending_entries WHERE artifact_id = ?", (removed[0],))
            db.execute(
                "UPDATE checkpoint_state SET pending_count = pending_count - 1, pending_payload_bytes = pending_payload_bytes - ?",
                (removed[1],),
            )
        else:
            extra_id = "sha256:" + "0" * 64
            assert extra_id not in expected
            payload = b"forged"
            db.execute(
                "INSERT INTO pending_entries VALUES (?, ?, ?, ?)",
                (extra_id, payload, hashlib.sha256(payload).hexdigest(), len(payload)),
            )
            db.execute(
                "UPDATE checkpoint_state SET pending_count = pending_count + 1, pending_payload_bytes = pending_payload_bytes + ?",
                (len(payload),),
            )
    accepted: list[str] = []
    with pytest.raises((ArtifactIntegrityError, RuntimeError), match="checkpoint|consumer"):
        _scan(
            store,
            directory,
            lambda artifact_id, kind: str(artifact_id).encode()
            if kind == "fixture.pending"
            else None,
            lambda artifact_id, _payload: accepted.append(str(artifact_id)),
        )
