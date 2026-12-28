from __future__ import annotations

import multiprocessing
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

from polisyos.runtime.http.services._run_cursor_leases import (
    RunCursorLeaseStore,
    RunCursorStoreError,
)


def _issue_from_process(arguments: tuple[str, str, str, tuple[str, ...]]) -> str:
    path, namespace, generation_ref, run_ids = arguments
    store = RunCursorLeaseStore(Path(path), namespace=namespace, ttl_seconds=30, capacity=8)
    return store.issue(generation_ref, run_ids)


def test_issue_and_read_preserve_complete_ordered_run_ids(tmp_path: Path) -> None:
    store = RunCursorLeaseStore(
        tmp_path / "run-cursors.sqlite3",
        namespace="runtime-a",
        ttl_seconds=60,
        capacity=4,
    )
    expected_ids = ("run/first", "run/second", "run/last")

    key = store.issue("a" * 64, iter(expected_ids))

    assert len(key) == 64
    assert key == key.lower()
    assert all(character in "0123456789abcdef" for character in key)
    assert store.is_live(key)
    assert store.read(key) == ("a" * 64, expected_ids)


def test_empty_lease_round_trips_and_unknown_key_is_missing(tmp_path: Path) -> None:
    store = RunCursorLeaseStore(
        tmp_path / "run-cursors.sqlite3",
        namespace="runtime-a",
        ttl_seconds=60,
        capacity=4,
    )

    key = store.issue("0" * 64, ())

    assert store.read(key) == ("0" * 64, ())
    assert store.is_live(key)
    assert store.read("f" * 64) is None
    assert not store.is_live("f" * 64)


def test_live_issue_reuses_fixed_expiry_and_expired_issue_gets_a_new_key(
    tmp_path: Path,
) -> None:
    now = [100.0]
    store = RunCursorLeaseStore(
        tmp_path / "run-cursors.sqlite3",
        namespace="runtime-a",
        ttl_seconds=5,
        capacity=4,
        _clock=lambda: now[0],
    )
    generation = "b" * 64
    run_ids = ("one", "two")

    first = store.issue(generation, run_ids)
    now[0] = 104.0
    assert store.issue(generation, run_ids) == first
    assert store.is_live(first)

    now[0] = 105.0
    assert store.read(first) is None
    assert not store.is_live(first)
    second = store.issue(generation, run_ids)
    assert second != first
    assert store.read(first) is None
    assert store.read(second) == (generation, run_ids)


def test_namespace_isolation_and_capacity_eviction_are_explicit(tmp_path: Path) -> None:
    path = tmp_path / "run-cursors.sqlite3"
    first_namespace = RunCursorLeaseStore(path, namespace="runtime-a", ttl_seconds=60, capacity=2)
    other_namespace = RunCursorLeaseStore(path, namespace="runtime-b", ttl_seconds=60, capacity=2)
    first = first_namespace.issue("c" * 64, ("a",))
    second = first_namespace.issue("d" * 64, ("b",))
    other = other_namespace.issue("c" * 64, ("a",))

    assert first != other
    assert other_namespace.read(first) is None
    assert first_namespace.is_live(first)
    third = first_namespace.issue("e" * 64, ("c",))
    assert first_namespace.read(first) is None
    assert not first_namespace.is_live(first)
    assert first_namespace.read(second) == ("d" * 64, ("b",))
    assert first_namespace.read(third) == ("e" * 64, ("c",))
    assert other_namespace.read(other) == ("c" * 64, ("a",))

    renewed = first_namespace.issue("c" * 64, ("a",))
    assert renewed != first
    assert first_namespace.read(renewed) == ("c" * 64, ("a",))


def test_reusing_generation_with_different_ordered_ids_fails_closed(tmp_path: Path) -> None:
    store = RunCursorLeaseStore(
        tmp_path / "run-cursors.sqlite3",
        namespace="runtime-a",
        ttl_seconds=60,
        capacity=4,
    )
    key = store.issue("f" * 64, ("first", "second"))

    with pytest.raises(RunCursorStoreError, match="different run IDs"):
        store.issue("f" * 64, ("second", "first"))

    assert store.read(key) == ("f" * 64, ("first", "second"))


def test_duplicate_run_ids_roll_back_the_new_lease(tmp_path: Path) -> None:
    path = tmp_path / "run-cursors.sqlite3"
    store = RunCursorLeaseStore(
        path,
        namespace="runtime-a",
        ttl_seconds=60,
        capacity=4,
    )

    with pytest.raises(ValueError, match="run IDs must be unique"):
        store.issue("6" * 64, iter(("same", "different", "same")))

    with sqlite3.connect(path) as connection:
        row_count = connection.execute(
            "SELECT COUNT(*) FROM run_cursor_leases_v1 WHERE namespace = ?",
            ("runtime-a",),
        ).fetchone()[0]
    assert row_count == 0


def test_read_checks_row_count_and_digest_before_returning_ids(tmp_path: Path) -> None:
    path = tmp_path / "run-cursors.sqlite3"
    store = RunCursorLeaseStore(path, namespace="runtime-a", ttl_seconds=60, capacity=4)
    key = store.issue("1" * 64, ("one", "two", "three"))
    with sqlite3.connect(path) as connection:
        connection.execute(
            "DELETE FROM run_cursor_lease_run_ids_v1 "
            "WHERE namespace = ? AND lease_key = ? AND ordinal = ?",
            ("runtime-a", key, 1),
        )

    with pytest.raises(RunCursorStoreError, match="run-ID count is corrupt"):
        store.read(key)
    with pytest.raises(RunCursorStoreError, match="run-ID count is corrupt"):
        store.issue("1" * 64, ("one", "two", "three"))


def test_read_detects_changed_run_id_even_when_the_row_count_is_unchanged(
    tmp_path: Path,
) -> None:
    path = tmp_path / "run-cursors.sqlite3"
    store = RunCursorLeaseStore(path, namespace="runtime-a", ttl_seconds=60, capacity=4)
    key = store.issue("5" * 64, ("one", "two", "three"))
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE run_cursor_lease_run_ids_v1 SET run_id = ? "
            "WHERE namespace = ? AND lease_key = ? AND ordinal = ?",
            ("changed", "runtime-a", key, 1),
        )

    with pytest.raises(RunCursorStoreError, match="run-ID binding is corrupt"):
        store.read(key)
    with pytest.raises(RunCursorStoreError, match="run-ID binding is corrupt"):
        store.is_live(key)


def test_issue_classifies_invalid_persisted_ids_as_store_corruption(tmp_path: Path) -> None:
    path = tmp_path / "run-cursors.sqlite3"
    store = RunCursorLeaseStore(path, namespace="runtime-a", ttl_seconds=60, capacity=4)
    key = store.issue("7" * 64, ("one",))
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE run_cursor_lease_run_ids_v1 SET run_id = ? "
            "WHERE namespace = ? AND lease_key = ? AND ordinal = ?",
            ("", "runtime-a", key, 0),
        )

    with pytest.raises(RunCursorStoreError, match="run IDs are corrupt"):
        store.issue("7" * 64, ("one",))


def test_expiry_is_bound_to_key_and_detects_metadata_corruption(tmp_path: Path) -> None:
    path = tmp_path / "run-cursors.sqlite3"
    store = RunCursorLeaseStore(path, namespace="runtime-a", ttl_seconds=60, capacity=4)
    key = store.issue("2" * 64, ("one",))
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE run_cursor_leases_v1 SET expires_at = expires_at + 60 "
            "WHERE namespace = ? AND lease_key = ?",
            ("runtime-a", key),
        )

    with pytest.raises(RunCursorStoreError, match="lease metadata is corrupt"):
        store.is_live(key)
    with pytest.raises(RunCursorStoreError, match="lease metadata is corrupt"):
        store.read(key)


def test_missing_database_is_an_operational_error_without_recreation(tmp_path: Path) -> None:
    path = tmp_path / "run-cursors.sqlite3"
    store = RunCursorLeaseStore(path, namespace="runtime-a", ttl_seconds=60, capacity=4)
    key = store.issue("3" * 64, ("one",))
    path.unlink()

    with pytest.raises(RunCursorStoreError, match="lease read failed"):
        store.read(key)
    assert not path.exists()


def test_concurrent_processes_share_one_atomic_generation_lease(tmp_path: Path) -> None:
    path = tmp_path / "run-cursors.sqlite3"
    RunCursorLeaseStore(path, namespace="runtime-a", ttl_seconds=60, capacity=4)
    arguments = (str(path), "runtime-a", "4" * 64, tuple(f"run-{i:04}" for i in range(1200)))
    context = multiprocessing.get_context("spawn")

    with ProcessPoolExecutor(max_workers=4, mp_context=context) as pool:
        keys = list(pool.map(_issue_from_process, [arguments] * 8))

    assert len(set(keys)) == 1
    store = RunCursorLeaseStore(path, namespace="runtime-a", ttl_seconds=60, capacity=4)
    assert store.read(keys[0]) == (arguments[2], arguments[3])
