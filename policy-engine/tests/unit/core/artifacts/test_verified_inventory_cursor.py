"""Full inventory verification before a bounded consumer sees any identity."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactIntegrityError,
    ArtifactRef,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
)
from polisyos.core.artifacts import store as store_module
from polisyos.core.artifacts._integrity_ops import ArtifactReadBoundsError
from polisyos.core.artifacts.store import _has_stock_verified_inventory_cursor


def _put(store: FileSystemCAS, value: bytes, producer: str = "test.first") -> ArtifactRef:
    return store.put_bytes(
        value,
        PutOptions(
            kind="test.verified.inventory",
            media_type="text/plain",
            producer=ProducerInfo(component=producer, version="1"),
        ),
        return_selected_profile=True,
    )


def test_verified_cursor_matches_complete_snapshot_without_full_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = FileSystemCAS(tmp_path / "cas")
    own = root.for_tenant("tenant-a", cell_id="cell-a")
    foreign = root.for_tenant("tenant-b", cell_id="cell-b")
    refs = [_put(own, f"row-{index}".encode()) for index in range(8)]
    alias = _put(own, b"row-0", "test.second")
    _put(foreign, b"foreign")
    assert alias.artifact_id == refs[0].artifact_id
    expected = [str(item) for item in own.iter_artifact_ids()]
    assert len(expected) == 8

    def no_full_map(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("verified cursor must not construct a full name map")

    monkeypatch.setattr(own, "_capture_inventory_member_paths", no_full_map)
    actual = [str(item) for item in own._iter_verified_artifact_ids()]
    assert actual == expected


@pytest.mark.parametrize(
    "method",
    [
        "iter_artifact_ids",
        "_bulk_inventory_artifact_ids",
        "inventory_snapshot",
        "_inventory_snapshot",
        "_capture_inventory_membership",
        "_capture_inventory_member_paths",
        "_resolve_owner",
        "_capture_inventory_ownership",
        "_owner_generation_token",
        "open_member",
        "verify",
        "get_manifest",
        "_manifest_path_for_ref",
        "_read_cas_file_no_follow",
        "_member_path",
        "_paths",
        "_can_use_verified_inventory_cursor",
        "_iter_verified_artifact_ids",
        "_open_inventory_database",
        "_capture_inventory_names_disk",
        "_capture_verified_inventory_disk",
    ],
)
def test_custom_inventory_dispatch_is_not_silently_bypassed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    assert _has_stock_verified_inventory_cursor(store)
    monkeypatch.setattr(store, method, lambda *_args, **_kwargs: None)
    assert not _has_stock_verified_inventory_cursor(store)


@pytest.mark.parametrize(
    "method",
    ["_can_use_verified_inventory_cursor", "_iter_verified_artifact_ids", "open_member", "verify"],
)
def test_class_level_cursor_replacement_keeps_legacy_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    assert _has_stock_verified_inventory_cursor(store)
    monkeypatch.setattr(FileSystemCAS, method, lambda *_args, **_kwargs: None)
    assert not _has_stock_verified_inventory_cursor(store)


def test_subclass_keeps_its_existing_inventory_dispatch(tmp_path: Path) -> None:
    class SpecializedStore(FileSystemCAS):
        pass

    assert not SpecializedStore(tmp_path / "cas")._can_use_verified_inventory_cursor()


def test_profile_owner_override_keeps_legacy_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    assert _has_stock_verified_inventory_cursor(store)
    monkeypatch.setattr(store._manifests, "profile_sha256", lambda _manifest: "sha256:" + "0" * 64)
    assert not _has_stock_verified_inventory_cursor(store)


def test_scratch_owner_override_keeps_legacy_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    assert _has_stock_verified_inventory_cursor(store)
    monkeypatch.setattr(
        store_module._inventory_scratch_module,
        "_inventory_scratch_workspace",
        lambda *_args, **_kwargs: None,
    )
    assert not _has_stock_verified_inventory_cursor(store)


def test_stream_verifier_override_refuses_stock_and_requires_blob_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    ref = _put(store, b"valid")
    blob = store._member_path(ref.artifact_id, "blob", None)
    blob.write_bytes(b"wrong")
    original = store_module._VerifiedCASMemberStream.finish

    def bypass_blob(stream: store_module._VerifiedCASMemberStream) -> object:
        if stream._member.endswith(".blob"):
            return None
        return original(stream)

    monkeypatch.setattr(store_module._VerifiedCASMemberStream, "finish", bypass_blob)
    assert not _has_stock_verified_inventory_cursor(store)
    with pytest.raises(ArtifactIntegrityError, match="bulk_cas_inventory_not_established"):
        list(store._iter_verified_artifact_ids())
    with pytest.raises(RuntimeError, match="cas_member_stream_not_verified"):
        store.iter_artifact_ids()


@pytest.mark.parametrize("method", ["paths", "view_manifest_path", "_profile_hex"])
def test_layout_override_keeps_legacy_inventory_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    assert _has_stock_verified_inventory_cursor(store)
    monkeypatch.setattr(store._layout, method, lambda *_args, **_kwargs: None)
    assert not _has_stock_verified_inventory_cursor(store)


def test_changed_layout_base_keeps_legacy_inventory_dispatch(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    assert _has_stock_verified_inventory_cursor(store)
    store._layout.base = tmp_path / "other"
    assert not _has_stock_verified_inventory_cursor(store)


@pytest.mark.parametrize("member", ["blob", "default_manifest", "profile_manifest"])
def test_corruption_of_any_visible_member_fails_before_first_yield(
    tmp_path: Path, member: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    refs = [_put(store, f"row-{index}".encode()) for index in range(8)]
    target = max(refs, key=lambda ref: ref.artifact_id.hex)
    if member == "blob":
        path = store._member_path(target.artifact_id, "blob", None)
    elif member == "default_manifest":
        path = store._member_path(target.artifact_id, "manifest", None)
    else:
        path = store._member_path(target.artifact_id, "manifest", target.manifest_profile_sha256)
    path.write_bytes(b"corrupted member")
    cursor = store._iter_verified_artifact_ids()
    with pytest.raises(ArtifactIntegrityError):
        next(cursor)


@pytest.mark.parametrize("change", ["new_member", "foreign_owner"])
def test_complete_cut_detects_member_and_owner_generation_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a")
    target = _put(store, b"existing")
    coordinator = store._coordinator
    original = coordinator.root_exclusive
    changed = False

    @contextmanager
    def change_after_capture() -> Iterator[None]:
        nonlocal changed
        with original():
            yield
        if not changed:
            changed = True
            if change == "new_member":
                _put(store, b"added after capture")
            else:
                store._ownership_index.record_owner(target.artifact_id, tenant_id="tenant-b")

    monkeypatch.setattr(coordinator, "root_exclusive", change_after_capture)
    cursor = store._iter_verified_artifact_ids()
    with pytest.raises(ArtifactIntegrityError, match="cas_verified_inventory_changed_during_scan"):
        next(cursor)
    assert changed


def test_default_manifest_change_after_verification_is_not_silently_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    ref = _put(store, b"one")
    manifest_path = store._member_path(ref.artifact_id, "manifest", None)
    original = store._capture_verified_inventory_disk
    changed = False

    def mutate_before_recheck(*args: object, **kwargs: object) -> object:
        nonlocal changed
        if kwargs["save_ids"] is False:
            document = json.loads(manifest_path.read_bytes())
            document["kind"] = "test.modified"
            manifest_path.write_text(json.dumps(document), encoding="utf-8")
            changed = True
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "_capture_verified_inventory_disk", mutate_before_recheck)
    with pytest.raises(ArtifactIntegrityError, match="cas_verified_inventory_changed_during_scan"):
        next(store._iter_verified_artifact_ids())
    assert changed


def test_new_member_during_yield_cannot_establish_complete_inventory(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    for index in range(8):
        _put(store, f"row-{index}".encode())
    cursor = store._iter_verified_artifact_ids()
    first = next(cursor)
    _put(store, b"added during traversal")
    with pytest.raises(
        ArtifactIntegrityError, match="cas_verified_inventory_changed_during_iteration"
    ):
        list(cursor)
    assert first is not None


def test_small_scratch_budget_fails_closed_and_cleans_temporary_index(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    _put(store, b"one")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with pytest.raises(ArtifactIntegrityError):
        next(store._iter_verified_artifact_ids(scratch_directory=scratch, scratch_max_bytes=4096))
    assert list(scratch.iterdir()) == []


def test_each_manifest_is_bounded_on_selection_and_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    refs = [_put(store, f"row-{index}".encode()) for index in range(8)]
    paths = [
        store._member_path(ref.artifact_id, "manifest", profile)
        for ref in refs
        for profile in (None, ref.manifest_profile_sha256)
    ]
    ceiling = max(path.stat().st_size for path in paths)
    original = Path.read_bytes

    def no_unbounded_manifest(path: Path) -> bytes:
        if path.name.endswith(".manifest.json"):
            raise AssertionError("bounded inventory must not read an unbounded manifest")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", no_unbounded_manifest)
    with pytest.raises(ArtifactIntegrityError) as refused:
        next(store._iter_verified_artifact_ids(max_manifest_bytes=ceiling - 1))
    assert isinstance(refused.value.__cause__, ArtifactReadBoundsError)
    assert refused.value.__cause__.bytes_read == 0
    assert len(list(store._iter_verified_artifact_ids(max_manifest_bytes=ceiling))) == 8


@pytest.mark.parametrize("failure", ["directory", "database"])
def test_unavailable_scratch_is_a_typed_inventory_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    _put(store, b"one")
    scratch = tmp_path / "scratch"
    if failure == "database":
        scratch.mkdir()

        def fail_connect(*_args: object, **_kwargs: object) -> None:
            raise sqlite3.OperationalError("storage unavailable")

        monkeypatch.setattr(sqlite3, "connect", fail_connect)
    with pytest.raises(ArtifactIntegrityError, match="scratch_unavailable"):
        next(store._iter_verified_artifact_ids(scratch_directory=scratch))
    assert not scratch.exists() or list(scratch.iterdir()) == []


def test_verified_cursor_uses_operation_profile_and_bounded_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.core.contracts import resource_policy

    store = FileSystemCAS(tmp_path / "cas")
    for index in range(8):
        _put(store, f"row-{index}".encode())
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    observed: list[str] = []
    resolve = resource_policy.resolve_limit

    def observe(**kwargs: object) -> object:
        observed.append(str(kwargs["operation"]))
        return resolve(**kwargs)

    monkeypatch.setattr(resource_policy, "resolve_limit", observe)
    list(store._authenticated_default_inventory_cursor(scratch_directory=scratch))
    cursor = store._iter_verified_artifact_ids(
        scratch_directory=scratch, scratch_max_bytes=256 * 1024
    )
    first = next(cursor)
    [index_directory] = scratch.iterdir()
    index_file = index_directory / "inventory.sqlite3"
    assert index_file.stat().st_size <= 256 * 1024
    with sqlite3.connect(index_file) as connection:
        plans = [
            connection.execute("EXPLAIN QUERY PLAN " + query).fetchall()
            for query in (
                "SELECT artifact, selector FROM members WHERE kind = 'manifest.json' "
                "ORDER BY artifact, selector",
                "SELECT artifact, selector, manifest_hash, kind, media_type "
                "FROM verified_views ORDER BY artifact, selector",
                "SELECT artifact FROM stable_ids ORDER BY artifact",
            )
        ]
    assert all("TEMP B-TREE" not in str(row) for plan in plans for row in plan)
    assert len([first, *cursor]) == 8
    assert list(scratch.iterdir()) == []
    assert observed == ["cas.batch.inventory", "cas.verified.inventory"]
