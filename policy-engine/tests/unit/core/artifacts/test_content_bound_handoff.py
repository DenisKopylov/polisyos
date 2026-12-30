"""Bound a complete profile census to the actual same-owner read."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    ArtifactUnavailableError,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
)

_PROTECTED = frozenset({"test.protected.segment", "test.protected.index"})


def _put(
    store: FileSystemCAS,
    kind: str,
    producer: str = "first",
    schema: SchemaInfo | None = None,
) -> ArtifactRef:
    return store.put_bytes(
        b"shared bytes",
        PutOptions(
            kind=kind,
            media_type="application/octet-stream",
            producer=ProducerInfo(component=producer, version="1"),
            schema=schema,
        ),
        return_selected_profile=True,
    )


def _apply(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    allowed: ArtifactRef | None = None,
    same_schema: SchemaInfo | None = None,
    probe=lambda: None,
    action=lambda: "accepted",
    **limits: int,
):
    return store.apply_if_unprotected_artifact(
        ref,
        protected_kinds=_PROTECTED,
        allowed_protected_ref=allowed,
        allowed_same_kind_schema=same_schema,
        max_manifest_bytes=limits.get("manifest", 8192),
        max_total_manifest_bytes=limits.get("total", 65536),
        max_scanned_entries=limits.get("entries", 10000),
        stop_probe=probe,
        apply=action,
    )


def _import_exact_views(
    source: FileSystemCAS, tmp_path: Path, refs: tuple[ArtifactRef, ...]
) -> FileSystemCAS:
    archive = tmp_path / "transfer"
    source.export_subgraph(refs, archive, compress=False)
    destination = FileSystemCAS(tmp_path / "restored").for_tenant("tenant-a", "cell-a")
    destination.import_subgraph(archive, verify_integrity=True)
    _, default_manifest = destination._paths(refs[0].artifact_id)
    assert not default_manifest.exists()
    return destination


def test_census_delivers_exact_owned_import_without_default_manifest(tmp_path: Path) -> None:
    source = FileSystemCAS(tmp_path / "source").for_tenant("tenant-a", "cell-a")
    selected = _put(source, "test.ordinary")
    restored = _import_exact_views(source, tmp_path, (selected,))
    owners = restored._ownership_index.owners_for(selected.artifact_id)
    assert [claim.get("manifest_profile_sha256") for claim in owners] == [
        selected.manifest_profile_sha256
    ]
    assert (
        _apply(restored, selected, action=lambda: restored.get_bytes(selected)) == b"shared bytes"
    )
    assert restored._ownership_index.owners_for(selected.artifact_id) == owners


@pytest.mark.parametrize("control", ["bare", "other-cell", "missing-view", "substituted-view"])
def test_census_refuses_unproved_exact_import_delivery(tmp_path: Path, control: str) -> None:
    source = FileSystemCAS(tmp_path / "source").for_tenant("tenant-a", "cell-a")
    selected = _put(source, "test.ordinary")
    restored = _import_exact_views(source, tmp_path, (selected,))
    ref = selected
    reader = restored
    view_path = restored._member_path(
        selected.artifact_id, "manifest", selected.manifest_profile_sha256
    )
    if control == "bare":
        ref = selected.model_copy(update={"manifest_profile_sha256": None})
    elif control == "other-cell":
        reader = restored.for_tenant("tenant-a", "cell-b")
    elif control == "missing-view":
        view_path.unlink()
    else:
        alternate = _put(source, "test.ordinary", producer="substituted")
        assert alternate.artifact_id == selected.artifact_id
        assert alternate.manifest_profile_sha256 != selected.manifest_profile_sha256
        other_path = source._member_path(
            alternate.artifact_id, "manifest", alternate.manifest_profile_sha256
        )
        view_path.write_bytes(other_path.read_bytes())
    called: list[bool] = []
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(reader, ref, action=lambda: called.append(True))
    assert called == []


def test_census_refuses_missing_claimed_default_for_exact_selection(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a", "cell-a")
    selected = _put(store, "test.ordinary")
    _, default_manifest = store._paths(selected.artifact_id)
    assert _apply(store, selected) == "accepted"
    default_manifest.unlink()
    called: list[bool] = []
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, selected, action=lambda: called.append(True))
    assert called == []


def test_census_refuses_protected_sibling_of_exact_only_import(tmp_path: Path) -> None:
    source = FileSystemCAS(tmp_path / "source").for_tenant("tenant-a", "cell-a")
    selected = _put(source, "test.ordinary")
    protected = _put(source, "test.protected.segment", producer="sibling")
    restored = _import_exact_views(source, tmp_path, (selected, protected))
    called: list[bool] = []
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(restored, selected, action=lambda: called.append(True))
    assert called == []


def test_census_denies_allowed_profile_with_protected_sibling(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a")
    ordinary = _put(store, "test.ordinary")
    assert _apply(store, ordinary, action=lambda: store.get_bytes(ordinary)) == b"shared bytes"
    protected = _put(store, "test.protected.segment")
    called: list[bool] = []
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, ordinary, action=lambda: called.append(True))
    assert called == []
    assert _apply(store, protected, allowed=protected) == "accepted"
    _put(store, "test.protected.index", producer="second-protected")
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, protected, allowed=protected, action=lambda: called.append(True))
    assert called == []


def test_same_kind_schema_requires_exact_independent_admission(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a")
    schema = SchemaInfo(name="decision-root", version="1")
    first = _put(store, "test.protected.segment", schema=schema)
    selected = _put(store, "test.protected.segment", producer="other", schema=schema)
    assert first.manifest_profile_sha256 != selected.manifest_profile_sha256
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, selected, allowed=selected)
    assert _apply(store, selected, allowed=selected, same_schema=schema) == "accepted"
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, selected, same_schema=schema)
    wrong = SchemaInfo(name="decision-root", version="2")
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, selected, allowed=selected, same_schema=wrong)
    _put(store, "test.protected.segment", producer="third", schema=wrong)
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, selected, allowed=selected, same_schema=schema)


def test_hidden_other_tenant_sibling_has_uniform_denial(tmp_path: Path) -> None:
    root = FileSystemCAS(tmp_path / "cas")
    a = root.for_tenant("tenant-a")
    b = root.for_tenant("tenant-b")
    ordinary = _put(a, "test.ordinary")
    assert _apply(a, ordinary) == "accepted"
    _put(b, "test.protected.segment")
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$") as failure:
        _apply(a, ordinary)
    assert str(failure.value) == "artifact_unavailable"


@pytest.mark.parametrize("limits", [{"manifest": 1}, {"total": 1}, {"entries": 1}])
def test_census_budgets_refuse_before_callback(tmp_path: Path, limits: dict[str, int]) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a")
    ref = _put(store, "test.ordinary")
    called: list[bool] = []
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, ref, action=lambda: called.append(True), **limits)
    assert called == []


def test_cancelled_probe_never_invokes_callback(tmp_path: Path) -> None:
    class HandoffClosedError(Exception):
        pass

    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a")
    ref = _put(store, "test.ordinary")
    attempts = 0
    called: list[bool] = []

    def stop() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise HandoffClosedError("closed")

    with pytest.raises(HandoffClosedError, match="closed"):
        _apply(store, ref, probe=stop, action=lambda: called.append(True))
    assert called == []
    assert _apply(store, ref) == "accepted"


def test_deferred_callback_result_cannot_escape_the_lease(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a")
    ref = _put(store, "test.ordinary")
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, ref, action=lambda: iter([b"late"]))


def test_cancellation_after_census_before_callback_is_propagated(tmp_path: Path) -> None:
    class HandoffClosedError(Exception):
        pass

    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a")
    ref = _put(store, "test.ordinary")
    shard = store.base / ref.artifact_id.hex[:2] / ref.artifact_id.hex[2:4]
    last_probe = (
        len(list(shard.iterdir())) + len(store._ownership_index.owners_for(ref.artifact_id)) + 2
    )
    attempts = 0
    called: list[bool] = []

    def stop() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == last_probe:
            raise HandoffClosedError("closed after census")

    with pytest.raises(HandoffClosedError, match="closed after census"):
        _apply(store, ref, probe=stop, action=lambda: called.append(True))
    assert called == []


def test_new_view_cannot_commit_while_read_callback_holds_lease(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a")
    ordinary = _put(store, "test.ordinary")
    started = threading.Event()
    completed = threading.Event()
    failures: list[Exception] = []

    def writer() -> None:
        started.set()
        try:
            _put(store, "test.protected.segment")
        except Exception as exc:
            failures.append(exc)
        finally:
            completed.set()

    thread = threading.Thread(target=writer)

    def read() -> bytes:
        thread.start()
        assert started.wait(2)
        assert not completed.wait(0.2)
        return store.get_bytes(ordinary)

    assert _apply(store, ordinary, action=read) == b"shared bytes"
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert not failures
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, ordinary)


def test_unenforced_store_refuses_without_read(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    ref = _put(store, "test.ordinary")
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, ref)


@pytest.mark.parametrize("target", ["lease", "owner", "manifest"])
def test_replaced_owner_or_lease_boundary_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a")
    ref = _put(store, "test.ordinary")
    if target == "lease":
        monkeypatch.setattr(store._coordinator, "artifact_lease", lambda *_a, **_k: None)
    elif target == "owner":
        monkeypatch.setattr(store._ownership_index, "require_blob_reader", lambda *_a, **_k: None)
    else:
        monkeypatch.setattr(
            store._manifests, "profile_sha256", lambda *_a, **_k: "sha256:" + "0" * 64
        )
    called: list[bool] = []
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, ref, action=lambda: called.append(True))
    assert called == []


def test_corrupt_hidden_manifest_refuses_without_leaking_reason(tmp_path: Path) -> None:
    root = FileSystemCAS(tmp_path / "cas")
    a = root.for_tenant("tenant-a")
    b = root.for_tenant("tenant-b")
    ordinary = _put(a, "test.ordinary")
    hidden = _put(b, "test.protected.segment")
    path = root._member_path(hidden.artifact_id, "manifest", hidden.manifest_profile_sha256)
    path.write_bytes(b"{")
    called: list[bool] = []
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$") as failure:
        _apply(a, ordinary, action=lambda: called.append(True))
    assert str(failure.value) == "artifact_unavailable"
    assert called == []


def test_missing_hidden_manifest_claim_refuses_without_leaking_reason(tmp_path: Path) -> None:
    root = FileSystemCAS(tmp_path / "cas")
    a = root.for_tenant("tenant-a")
    b = root.for_tenant("tenant-b")
    ordinary = _put(a, "test.ordinary")
    hidden = _put(b, "test.protected.segment")
    path = root._member_path(hidden.artifact_id, "manifest", hidden.manifest_profile_sha256)
    path.unlink()
    called: list[bool] = []
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$") as failure:
        _apply(a, ordinary, action=lambda: called.append(True))
    assert str(failure.value) == "artifact_unavailable"
    assert called == []


def test_noncanonical_exact_id_file_refuses_instead_of_skipping(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a")
    ref = _put(store, "test.ordinary")
    shard = store.base / ref.artifact_id.hex[:2] / ref.artifact_id.hex[2:4]
    (shard / ref.artifact_id.hex).write_bytes(b"unexpected")
    with pytest.raises(ArtifactUnavailableError, match=r"^artifact_unavailable$"):
        _apply(store, ref)
