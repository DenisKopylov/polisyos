"""Restart a verified inventory against a bound snapshot and durable prefix."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactIntegrityError,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
)
from polisyos.core.artifacts._inventory_resume import (
    _InventoryCursorPosition,
    _InventorySnapshotAnchor,
)
from polisyos.core.artifacts._inventory_scratch import _inventory_scratch_workspace


def _put(store: FileSystemCAS, payload: bytes, producer: str = "test.first") -> str:
    ref = store.put_bytes(
        payload,
        PutOptions(
            kind="test.inventory.resume",
            media_type="text/plain",
            producer=ProducerInfo(component=producer, version="1"),
        ),
        return_selected_profile=True,
    )
    return str(ref.artifact_id)


def test_verified_resume_replays_lost_last_checkpoint_across_processes(tmp_path: Path) -> None:
    """A killed producer's last durable output is replayed, never silently skipped."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        work = Path(directory)
        store = FileSystemCAS(work / "cas")
        payloads = {
            _put(store, payload): payload for payload in (f"row-{i}".encode() for i in range(8))
        }
        assert _put(store, b"row-0", "test.second") in payloads
        scratch = work / "scratch"
        scratch.mkdir()
        result = work / "processed.txt"
        result.touch()
        checkpoint = work / "checkpoint.json"
        worker = work / "worker.py"
        worker.write_text(
            textwrap.dedent(
                """
                import json, os, sys
                from pathlib import Path
                from polisyos.core.artifacts._atomic_write import AtomicFileWriter
                from polisyos.core.artifacts._inventory_resume import (
                    _InventoryCursorPosition, _InventorySnapshotAnchor,
                )
                from polisyos.core.artifacts import InventoryResourceProfile
                from polisyos.core.artifacts.store import FileSystemCAS
                from polisyos.core.resources import WorkResourceProfile

                root, scratch, checkpoint, result = map(Path, sys.argv[1:5])
                mode = sys.argv[5]
                expected = position = None
                if mode == "resume":
                    raw = json.loads(checkpoint.read_text())
                    expected = _InventorySnapshotAnchor.model_validate_json(raw["snapshot"])
                    position = _InventoryCursorPosition.model_validate_json(raw["position"])

                def acknowledge(snapshot, cursor):
                    raw = json.dumps({
                        "snapshot": snapshot.model_dump_json(),
                        "position": cursor.model_dump_json(),
                    }).encode()
                    AtomicFileWriter.write_atomic(checkpoint, raw, durable_parent=True)

                store = FileSystemCAS(root)
                capacity = 262144 if mode == "first" else 524288
                profile = InventoryResourceProfile(
                    version="restart-profile.v1",
                    work=WorkResourceProfile(
                        owner="test.restart", work_unit="manifest-and-index",
                        memory_bytes_per_unit=262144, memory_capacity_bytes=1048576,
                        memory_estimate_source="test.v1", capacity_source="test.v1",
                    ),
                    max_manifest_bytes=65536, max_index_bytes=capacity,
                    minimum_free_bytes=3 * 1024**3, sqlite_cache_bytes=65536,
                    reservation_directory=scratch / "leases",
                )
                cursor = store._iter_verified_artifact_ids(
                    scratch_directory=scratch,
                    scratch_slot_id="policy-test-42",
                    resource_profile=profile,
                    expected_snapshot=expected,
                    resume_position=position,
                    on_checkpoint=acknowledge,
                )
                for index, artifact_id in enumerate(cursor, 1):
                    with result.open("a", encoding="utf-8") as out:
                        out.write(str(artifact_id) + "\\n")
                        out.flush()
                        os.fsync(out.fileno())
                    if mode == "first" and index == 3:
                        os._exit(77)
                """
            ),
            encoding="utf-8",
        )

        def run(mode: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(worker),
                    str(store.root),
                    str(scratch),
                    str(checkpoint),
                    str(result),
                    mode,
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )

        first = run("first")
        assert first.returncode == 77, first.stderr
        initial = result.read_text().splitlines()
        assert len(initial) == 3
        checkpoint_before = checkpoint.read_bytes()
        raw = json.loads(checkpoint_before)
        snapshot = _InventorySnapshotAnchor.model_validate_json(raw["snapshot"])
        position = _InventoryCursorPosition.model_validate_json(raw["position"])
        assert (snapshot.default_count, snapshot.views_count, position.processed_count) == (
            8,
            17,
            2,
        )
        assert snapshot.captured_at_provenance == "consumer_asserted"
        assert position.completion_provenance == "consumer_asserted"
        assert position.snapshot_sha256 == snapshot.digest()
        slot = next(path for path in scratch.iterdir() if path.name.startswith("polisyos-"))
        assert (slot / "inventory.sqlite3").is_file()
        assert (slot / "inventory.sqlite3").stat().st_size <= 262144

        # The missing final source member must stop a fresh process before output.
        missing_id = max(payloads)
        target = store._member_path(ArtifactID.model_validate(missing_id), "blob", None)
        target.unlink()
        failed = run("resume")
        assert failed.returncode != 0
        assert result.read_text().splitlines() == initial
        assert checkpoint.read_bytes() == checkpoint_before
        assert not (slot / "inventory.sqlite3").exists()
        target.write_bytes(payloads[missing_id])

        resumed = run("resume")
        assert resumed.returncode == 0, resumed.stderr
        all_rows = result.read_text().splitlines()
        assert len(all_rows) == 9
        assert all_rows[2] == all_rows[3]
        assert set(all_rows) == set(payloads)
        assert len(set(all_rows)) == 8
        final = json.loads(checkpoint.read_bytes())
        final_position = _InventoryCursorPosition.model_validate_json(final["position"])
        assert final_position.processed_count == 8
        assert list(slot.iterdir()) == [slot / ".policyos-inventory-lock"]
        assert not list((scratch / "leases").glob("*.lease"))


def test_resume_checks_source_scope_snapshot_and_every_acknowledged_id(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    for number in range(8):
        _put(store, f"row-{number}".encode())
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    checkpoints: list[tuple[_InventorySnapshotAnchor, _InventoryCursorPosition]] = []
    list(
        store._iter_verified_artifact_ids(
            scratch_directory=scratch,
            scratch_slot_id="job-1",
            on_checkpoint=lambda anchor, position: checkpoints.append((anchor, position)),
        )
    )
    anchor, position = checkpoints[2]
    assert position.processed_count == 3
    corrupted = position.model_copy(update={"prefix_sha256": "0" * 64})
    with pytest.raises(ArtifactIntegrityError, match="cas_verified_resume_prefix_invalid"):
        next(
            store._iter_verified_artifact_ids(
                scratch_directory=scratch,
                scratch_slot_id="job-1",
                expected_snapshot=anchor,
                resume_position=corrupted,
            )
        )

    with pytest.raises(ArtifactIntegrityError, match="cas_verified_resume_snapshot_changed"):
        next(
            store._iter_verified_artifact_ids(
                scratch_directory=scratch,
                scratch_slot_id="other-job",
                expected_snapshot=anchor,
                resume_position=position,
            )
        )
    foreign = store.for_tenant("tenant-b")
    with pytest.raises(ArtifactIntegrityError, match="cas_verified_resume_snapshot_changed"):
        next(
            foreign._iter_verified_artifact_ids(
                scratch_directory=scratch,
                scratch_slot_id="job-1",
                expected_snapshot=anchor,
                resume_position=position,
            )
        )
    _put(store, b"new-member")
    with pytest.raises(ArtifactIntegrityError, match="cas_verified_resume_snapshot_changed"):
        next(
            store._iter_verified_artifact_ids(
                scratch_directory=scratch,
                scratch_slot_id="job-1",
                expected_snapshot=anchor,
                resume_position=position,
            )
        )


def test_resume_observer_receives_verified_prefix_only_after_prefix_check(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    for number in range(8):
        _put(store, f"row-{number}".encode())
    store.put_bytes(
        b"different kind",
        PutOptions(kind="test.other", media_type="text/plain"),
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    saved: list[tuple[_InventorySnapshotAnchor, _InventoryCursorPosition]] = []
    all_ids = list(
        store._iter_verified_artifact_ids(
            scratch_directory=scratch,
            scratch_slot_id="job",
            on_checkpoint=lambda anchor, position: saved.append((anchor, position)),
        )
    )
    anchor, position = saved[3]
    observed: list[tuple[ArtifactID, str]] = []
    rest = list(
        store._iter_verified_artifact_ids(
            scratch_directory=scratch,
            scratch_slot_id="job",
            expected_snapshot=anchor,
            resume_position=position,
            on_resume_prefix=lambda artifact_id, kind: observed.append((artifact_id, kind)),
        )
    )
    assert [artifact_id for artifact_id, _ in observed] == all_ids[:4]
    assert [kind for _, kind in observed] == [store.get_manifest(aid).kind for aid in all_ids[:4]]
    assert rest == all_ids[4:]

    observed.clear()
    corrupt = position.model_copy(update={"prefix_sha256": "0" * 64})
    with pytest.raises(ArtifactIntegrityError, match="cas_verified_resume_prefix_invalid"):
        list(
            store._iter_verified_artifact_ids(
                scratch_directory=scratch,
                scratch_slot_id="job",
                expected_snapshot=anchor,
                resume_position=corrupt,
                on_resume_prefix=lambda artifact_id, kind: observed.append((artifact_id, kind)),
            )
        )
    assert observed == []

    def reject(_artifact_id: ArtifactID, _kind: str) -> None:
        raise OSError("prefix state unavailable")

    with pytest.raises(ArtifactIntegrityError, match="cas_verified_resume_consumer_failed"):
        list(
            store._iter_verified_artifact_ids(
                scratch_directory=scratch,
                scratch_slot_id="job",
                expected_snapshot=anchor,
                resume_position=position,
                on_resume_prefix=reject,
            )
        )


def test_scratch_slot_refuses_concurrency_and_unknown_files(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with _inventory_scratch_workspace(scratch, "shared") as slot:
        with pytest.raises(ArtifactIntegrityError, match="scratch_slot_busy"):
            with _inventory_scratch_workspace(scratch, "shared"):
                pass
    (slot / "unknown").write_text("keep", encoding="utf-8")
    with pytest.raises(ArtifactIntegrityError, match="scratch_unknown_member"):
        with _inventory_scratch_workspace(scratch, "shared"):
            pass
    assert (slot / "unknown").read_text(encoding="utf-8") == "keep"

    with _inventory_scratch_workspace(scratch, "linked") as linked_slot:
        pass
    valuable = tmp_path / "valuable.txt"
    valuable.write_text("preserve", encoding="utf-8")
    (linked_slot / "inventory.sqlite3").hardlink_to(valuable)
    with pytest.raises(ArtifactIntegrityError, match="scratch_member_invalid"):
        with _inventory_scratch_workspace(scratch, "linked"):
            pass
    assert valuable.read_text(encoding="utf-8") == "preserve"
    assert (linked_slot / "inventory.sqlite3").is_file()


def test_resume_rejects_lost_profile_with_unchanged_default_ids(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    first_id = _put(store, b"shared")
    second = store.put_bytes(
        b"shared",
        PutOptions(
            kind="test.inventory.resume",
            media_type="text/plain",
            producer=ProducerInfo(component="test.second", version="1"),
        ),
        return_selected_profile=True,
    )
    assert str(second.artifact_id) == first_id
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    saved: list[tuple[_InventorySnapshotAnchor, _InventoryCursorPosition]] = []
    list(
        store._iter_verified_artifact_ids(
            scratch_directory=scratch,
            scratch_slot_id="job",
            on_checkpoint=lambda anchor, position: saved.append((anchor, position)),
        )
    )
    anchor, position = saved[-1]
    assert anchor.default_count == 1
    assert anchor.views_count == 3
    store._member_path(second.artifact_id, "manifest", second.manifest_profile_sha256).unlink()
    with pytest.raises(ArtifactIntegrityError, match="cas_verified_resume_snapshot_changed"):
        next(
            store._iter_verified_artifact_ids(
                scratch_directory=scratch,
                scratch_slot_id="job",
                expected_snapshot=anchor,
                resume_position=position,
            )
        )


@pytest.mark.parametrize("observer", ["snapshot", "checkpoint"])
@pytest.mark.parametrize("failure", [OSError, sqlite3.OperationalError])
def test_consumer_failure_is_not_reported_as_scratch_failure(
    tmp_path: Path, observer: str, failure: type[Exception]
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    _put(store, b"one")
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    def fail(*_args: object) -> None:
        raise failure("consumer storage unavailable")

    cursor = store._iter_verified_artifact_ids(
        scratch_directory=scratch,
        scratch_slot_id="job",
        on_snapshot=fail if observer == "snapshot" else None,
        on_checkpoint=fail if observer == "checkpoint" else None,
    )
    if observer == "checkpoint":
        next(cursor)
    with pytest.raises(ArtifactIntegrityError, match=f"cas_verified_{observer}_consumer_failed"):
        next(cursor)
    [slot] = scratch.iterdir()
    assert list(slot.iterdir()) == [slot / ".policyos-inventory-lock"]
