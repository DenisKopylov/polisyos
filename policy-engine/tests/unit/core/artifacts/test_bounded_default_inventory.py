"""Behavioral coverage for the disk-indexed default inventory cursor."""

from __future__ import annotations

import inspect
import sqlite3
import tempfile
import tracemalloc
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactIntegrityError, FileSystemCAS, PutOptions
from polisyos.core.artifacts import store as store_module
from polisyos.core.artifacts.signing import Ed25519Signer, Ed25519Verifier, KeyPair


def _add(store: FileSystemCAS, number: int) -> str:
    ref = store.put_bytes(
        f"row-{number}".encode(),
        PutOptions(kind="test.inventory", media_type="text/plain"),
    )
    return str(ref.artifact_id)


def test_batch_consumer_uses_disk_index_and_reads_every_stable_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Signing and verification consume all records without the old full-map scanner."""
    store = FileSystemCAS(tmp_path / "cas")
    expected = {_add(store, index) for index in range(8)}

    def forbid_full_map(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("batch must not construct the complete in-memory member map")

    monkeypatch.setattr(store, "_capture_inventory_member_paths", forbid_full_map)
    cursor = store._authenticated_default_inventory_cursor()
    assert {str(item) for item in cursor} == expected

    pair = KeyPair.generate()
    signer = Ed25519Signer.from_pem(pair.private_pem())
    verifier = Ed25519Verifier()
    verifier.add_trusted_key(pair.public_key, key_id=pair.key_id)
    signed = store.sign_all_artifacts(signer, max_workers=1, pending_window=2)
    assert (signed.state, signed.inventory_exhausted, signed.signed) == ("complete", True, 8)
    verified = store.verify_all_signatures(verifier, max_workers=1, pending_window=2)
    assert (verified.state, verified.inventory_exhausted, verified.valid) == ("complete", True, 8)
    assert {row.artifact_id for row in verified.details} == expected


@pytest.mark.parametrize("operation", ["add", "remove", "malformed"])
def test_mutation_during_iteration_refuses_a_complete_inventory(
    tmp_path: Path, operation: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    expected = {_add(store, index) for index in range(8)}
    cursor = store._authenticated_default_inventory_cursor()
    first = next(cursor)
    if operation == "add":
        _add(store, 9)
    elif operation == "remove":
        store._member_path(first, "blob", None).unlink()
    else:
        (store.base / "invalid-file").write_bytes(b"not a member")

    with pytest.raises(
        ArtifactIntegrityError,
        match=r"cas_batch_inventory_(changed_during_scan|recheck_failed)",
    ):
        list(cursor)
    if operation == "add":
        assert expected < {str(item) for item in store._authenticated_default_inventory_cursor()}


def test_scope_changes_are_reconciled_without_counting_foreign_items(tmp_path: Path) -> None:
    root = FileSystemCAS(tmp_path / "cas")
    own = root.for_tenant("tenant-a", cell_id="cell-a")
    other = root.for_tenant("tenant-b", cell_id="cell-b")
    expected = {_add(own, index) for index in range(8)}
    cursor = own._authenticated_default_inventory_cursor()
    first = next(cursor)
    _add(other, 10)
    assert {str(first), *(str(item) for item in cursor)} == expected

    cursor = own._authenticated_default_inventory_cursor()
    next(cursor)
    added = _add(own, 11)
    with pytest.raises(ArtifactIntegrityError, match="cas_batch_inventory_changed_during_scan"):
        list(cursor)
    assert added in {str(item) for item in own._authenticated_default_inventory_cursor()}


def test_early_close_removes_scratch_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    _add(store, 0)
    original = tempfile.TemporaryDirectory

    def local_scratch(*args: object, **kwargs: object) -> tempfile.TemporaryDirectory:
        kwargs.pop("dir", None)
        return original(*args, dir=tmp_path, **kwargs)

    monkeypatch.setattr(store_module.tempfile, "TemporaryDirectory", local_scratch)
    cursor = store._authenticated_default_inventory_cursor()
    next(cursor)
    assert len(list(tmp_path.glob("polisyos-cas-inventory-*"))) == 1
    cursor.close()
    assert list(tmp_path.glob("polisyos-cas-inventory-*")) == []


def test_scratch_budget_is_shared_with_the_real_batch_consumer(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    for index in range(8):
        _add(store, index)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    pair = KeyPair.generate()
    signer = Ed25519Signer.from_pem(pair.private_pem())

    blocked = store.sign_all_artifacts(
        signer,
        max_workers=1,
        inventory_scratch_directory=scratch,
        inventory_scratch_max_bytes=4096,
    )
    assert (blocked.state, blocked.inventory_exhausted, blocked.abort_reason) == (
        "aborted",
        False,
        "inventory_failed",
    )
    assert blocked.signed == 0
    assert list(scratch.iterdir()) == []

    cursor = store._authenticated_default_inventory_cursor(
        scratch_directory=scratch,
        scratch_max_bytes=256 * 1024,
    )
    next(cursor)
    [index_directory] = scratch.iterdir()
    index_file = index_directory / "inventory.sqlite3"
    assert index_file.stat().st_size <= 256 * 1024
    with sqlite3.connect(index_file) as connection:
        plans = [
            connection.execute("EXPLAIN QUERY PLAN " + query).fetchall()
            for query in (
                "SELECT artifact, SUM(selector = 'default' AND kind = 'blob') "
                "FROM members GROUP BY artifact HAVING "
                "SUM(selector = 'default' AND kind = 'blob') != 1 "
                "OR SUM(kind = 'manifest.json') = 0 LIMIT 1",
                "SELECT artifact FROM members WHERE selector = 'default' "
                "AND kind = 'manifest.json' ORDER BY artifact",
                "SELECT artifact FROM visible ORDER BY artifact",
            )
        ]
    assert all("TEMP B-TREE" not in str(row) for plan in plans for row in plan)
    cursor.close()
    assert list(scratch.iterdir()) == []
    completed = store.sign_all_artifacts(
        signer,
        max_workers=1,
        inventory_scratch_directory=scratch,
        inventory_scratch_max_bytes=256 * 1024,
    )
    assert (completed.state, completed.inventory_exhausted, completed.signed) == (
        "complete",
        True,
        8,
    )
    assert list(scratch.iterdir()) == []


def test_large_shard_does_not_keep_every_member_path_in_python_memory(tmp_path: Path) -> None:
    """Measure the metadata scanner alone, excluding native SQLite and OS caches."""
    from polisyos.core.contracts.resource_policy import resolve_limit

    assert resolve_limit(operation="test", unit="bytes", constraints={"scratch": 1}).effective == 1
    with tempfile.TemporaryDirectory(dir=tmp_path) as cas_directory:
        store = FileSystemCAS(Path(cas_directory) / "cas")
        shard = store.base / "aa" / "bb"
        shard.mkdir(parents=True)
        for index in range(1024):
            artifact = "aabb" + f"{index:060x}"
            (shard / f"{artifact}.blob").touch()
            (shard / f"{artifact}.manifest.json").touch()

        tracemalloc.start()
        try:
            count = sum(1 for _ in store._authenticated_default_inventory_cursor())
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert count == 1024
    assert peak < 1_500_000


def test_cooperative_stop_from_sqlite_scan_keeps_its_cause_and_cleans_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SQLite progress callback preserves cancellation, not an inventory failure."""
    store = FileSystemCAS(tmp_path / "cas")
    for index in range(30):
        _add(store, index)
    original = tempfile.TemporaryDirectory

    def local_scratch(*args: object, **kwargs: object) -> tempfile.TemporaryDirectory:
        kwargs.pop("dir", None)
        return original(*args, dir=tmp_path, **kwargs)

    class StopRequestedError(Exception):
        pass

    def stop_in_sql() -> None:
        frame = inspect.currentframe()
        assert frame is not None and frame.f_back is not None and frame.f_back.f_back is not None
        if frame.f_back.f_back.f_code.co_name == "progress":
            raise StopRequestedError

    monkeypatch.setattr(store_module.tempfile, "TemporaryDirectory", local_scratch)
    with pytest.raises(StopRequestedError):
        list(store._authenticated_default_inventory_cursor(stop_probe=stop_in_sql))
    assert list(tmp_path.glob("polisyos-cas-inventory-*")) == []
