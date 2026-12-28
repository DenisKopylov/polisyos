"""Exercise the owner-selected inventory resource envelope on real CAS paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactIntegrityError,
    FileSystemCAS,
    PutOptions,
    open_inventory_scratch_index,
)
from polisyos.core.artifacts._integrity_ops import ArtifactReadBoundsError
from polisyos.core.artifacts._inventory_scratch import _InventoryResourceProfile
from polisyos.core.resources import WorkResourceProfile, reserve_work


def _profile(
    tmp_path: Path,
    *,
    manifest_bytes: int = 8192,
    index_bytes: int = 256 * 1024,
    minimum_free: int = 3 * 1024**3,
    work_capacity: int = 128 * 1024,
) -> _InventoryResourceProfile:
    work = WorkResourceProfile(
        owner="test.inventory",
        work_unit="manifest-and-index-cache",
        memory_bytes_per_unit=32 * 1024,
        memory_capacity_bytes=work_capacity,
        memory_estimate_source="test.profile.v1",
        capacity_source="test.profile.v1",
    )
    return _InventoryResourceProfile(
        version="test.inventory.v1",
        work=work,
        max_manifest_bytes=manifest_bytes,
        max_index_bytes=index_bytes,
        minimum_free_bytes=minimum_free,
        sqlite_cache_bytes=4096,
        reservation_directory=tmp_path / "leases",
    )


def _populated(tmp_path: Path) -> FileSystemCAS:
    store = FileSystemCAS(tmp_path / "cas")
    for number in range(8):
        store.put_bytes(
            f"row-{number}".encode(),
            PutOptions(kind="test.inventory", media_type="text/plain"),
        )
    return store


def test_profile_preallocates_index_and_releases_real_reservation(tmp_path: Path) -> None:
    store = _populated(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    profile = _profile(tmp_path)
    cursor = store._iter_verified_artifact_ids(
        scratch_directory=scratch,
        resource_profile=profile,
    )
    first = next(cursor)
    [directory] = scratch.iterdir()
    index = directory / "inventory.sqlite3"
    before = index.stat()
    assert before.st_size == profile.max_index_bytes
    assert before.st_blocks * 512 >= profile.max_index_bytes
    assert len([first, *cursor]) == 8
    assert list(scratch.iterdir()) == []
    assert not list((tmp_path / "leases").glob("*.lease"))


def test_manifest_profile_applies_to_selection_and_cannot_be_widened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _populated(tmp_path)
    manifest_size = max(path.stat().st_size for path in store.base.rglob("*.manifest.json"))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    original = Path.read_bytes

    def no_unbounded_manifest(path: Path) -> bytes:
        if path.name.endswith(".manifest.json"):
            raise AssertionError("resource-profile inventory read an unbounded manifest")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", no_unbounded_manifest)
    with pytest.raises(ArtifactIntegrityError) as refused:
        list(
            store._iter_verified_artifact_ids(
                scratch_directory=scratch,
                resource_profile=_profile(tmp_path, manifest_bytes=manifest_size - 1),
                max_manifest_bytes=manifest_size + 1024,
            )
        )
    assert isinstance(refused.value.__cause__, ArtifactReadBoundsError)
    assert refused.value.__cause__.bytes_read == 0
    assert list(scratch.iterdir()) == []
    assert (
        len(
            list(
                store._iter_verified_artifact_ids(
                    scratch_directory=scratch,
                    resource_profile=_profile(tmp_path, manifest_bytes=manifest_size),
                )
            )
        )
        == 8
    )


def test_insufficient_free_floor_refuses_before_index_creation(tmp_path: Path) -> None:
    store = _populated(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with pytest.raises(ArtifactIntegrityError, match="scratch_exhausted"):
        list(
            store._iter_verified_artifact_ids(
                scratch_directory=scratch,
                resource_profile=_profile(tmp_path, minimum_free=2**63 - 1),
            )
        )
    assert list(scratch.iterdir()) == []


def test_shared_work_reservation_refuses_overcommit_before_read(tmp_path: Path) -> None:
    store = _populated(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    profile = _profile(tmp_path, work_capacity=48 * 1024)
    with reserve_work(
        profile=profile.work,
        requested_units=1,
        reservation_dir=profile.reservation_directory,
    ):
        with pytest.raises(ArtifactIntegrityError, match="memory_capacity_exhausted"):
            list(
                store._iter_verified_artifact_ids(
                    scratch_directory=scratch,
                    resource_profile=profile,
                )
            )
    assert list(scratch.iterdir()) == []
    assert not list((tmp_path / "leases").glob("*.lease"))


def test_profile_revalidates_mutated_nested_work_and_deny_widening(tmp_path: Path) -> None:
    store = _populated(tmp_path)
    profile = _profile(tmp_path)
    object.__setattr__(profile, "max_manifest_bytes", True)
    with pytest.raises(ArtifactIntegrityError, match="resource_profile_invalid"):
        list(store._iter_verified_artifact_ids(resource_profile=profile))


def test_owner_index_reuses_reserved_scratch_and_rejects_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _populated(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    args = {
        "operation": "test.owner.index",
        "scratch_directory": scratch,
        "scratch_max_bytes": None,
        "scratch_slot_id": None,
        "resource_profile": _profile(tmp_path),
    }
    with open_inventory_scratch_index(store, **args) as db:
        db.execute("CREATE TABLE ids (id TEXT PRIMARY KEY) WITHOUT ROWID")
        db.executemany("INSERT INTO ids VALUES (?)", [("b",), ("a",)])
        assert db.execute("SELECT id FROM ids ORDER BY id").fetchall() == [("a",), ("b",)]
    assert list(scratch.iterdir()) == []
    monkeypatch.setattr(store, "_open_inventory_database", lambda *_a, **_k: None)
    with pytest.raises(ArtifactIntegrityError, match="scratch_owner_invalid"):
        with open_inventory_scratch_index(store, **args):
            pass
