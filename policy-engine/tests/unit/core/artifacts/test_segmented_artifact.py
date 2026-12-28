"""Verify a real segmented CAS tree and its missing-member controls."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactIntegrityError,
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    SegmentedArtifactCheckpoint,
    SegmentedArtifactProfile,
    iter_segmented_artifact,
    read_segmented_artifact_metadata,
    write_segmented_artifact,
)
from polisyos.core.artifacts.segmented import _SegmentPage

_ROOT_KIND = "scientist.decision_grade_export"
_SEGMENT_KIND = "scientist.decision_grade_export.segment"
_INDEX_KIND = "scientist.decision_grade_export.segment_index"
_CONTEXT = {"audience": "reviewer", "head": "current-7", "run": "run-1"}


def _profile(segment_size: int = 25) -> SegmentedArtifactProfile:
    return SegmentedArtifactProfile(
        max_segment_bytes=segment_size,
        max_node_bytes=8192,
        max_manifest_bytes=16384,
        fanout=3,
        max_depth=12,
    )


def _write(store: FileSystemCAS, payload: bytes, profile: SegmentedArtifactProfile):
    return write_segmented_artifact(
        store,
        (payload[:7], payload[7:]),
        options=PutOptions(kind=_ROOT_KIND, media_type="application/json"),
        profile=profile,
        context=_CONTEXT,
        segment_kind=_SEGMENT_KIND,
        index_kind=_INDEX_KIND,
    )


def _read(store: FileSystemCAS, ref: object, profile: SegmentedArtifactProfile):
    return iter_segmented_artifact(
        store,
        ref,
        profile=profile,
        expected_context=_CONTEXT,
        segment_kind=_SEGMENT_KIND,
        index_kind=_INDEX_KIND,
    )


def test_eight_keys_roundtrip_as_one_object_and_three_verified_segments(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    data = {f"key-{i}": i for i in range(8)}
    payload = json.dumps(data, separators=(",", ":")).encode()
    profile = _profile((len(payload) + 2) // 3)
    legacy = store.put_json(data, PutOptions(kind=_ROOT_KIND, media_type="application/json"))
    ref = _write(store, payload, profile)
    meta = read_segmented_artifact_metadata(store, ref, profile=profile)
    assert meta.segment_count == 3
    assert meta.byte_size == len(payload)
    assert json.loads(store.get_bytes(legacy)) == json.loads(b"".join(_read(store, ref, profile)))
    manifest = store.get_manifest(ref)
    assert manifest.artifact_schema == SchemaInfo(
        name="polisyos.core.segmented_artifact.root", version="1"
    )
    assert manifest.inputs[-1].artifact_id == meta.root.ref.artifact_id
    # Both JSON members must reproduce their selected profile at the HTTP reader.
    from polisyos.core.canon import CanonSpec, to_canonical_bytes

    for ref_to_check in (ref, meta.root.ref):
        member = store.get_manifest(ref_to_check)
        assert member.canon is not None
        assert member.canon == type(member.canon).from_spec(CanonSpec())
        raw = store.get_bytes(ref_to_check)
        assert to_canonical_bytes(json.loads(raw)) == raw
    leaf = _SegmentPage.model_validate_json(store.get_bytes(meta.root.ref)).children[0]
    assert store.get_manifest(leaf.ref).canon is None
    assert manifest.inputs[-1].manifest_profile_sha256 == meta.root.ref.manifest_profile_sha256
    page_manifest = store.get_manifest(meta.root.ref)
    page = _SegmentPage.model_validate_json(store.get_bytes(meta.root.ref))
    assert [item.artifact_id for item in page_manifest.inputs] == [
        child.ref.artifact_id for child in page.children
    ]
    assert [item.manifest_profile_sha256 for item in page_manifest.inputs] == [
        child.ref.manifest_profile_sha256 for child in page.children
    ]


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_last_segment_damage_refuses_before_first_output(tmp_path: Path, damage: str) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    profile = _profile(12)
    ref = _write(store, b"abcdefghijklmnoPQRSTUVWXYZ!123456", profile)
    meta = read_segmented_artifact_metadata(store, ref, profile=profile)
    page = _SegmentPage.model_validate_json(store.get_bytes(meta.root.ref))
    last = page.children[-1].ref
    blob = store._member_path(last.artifact_id, "blob", None)
    if damage == "missing":
        blob.unlink()
    else:
        blob.write_bytes(b"!" * blob.stat().st_size)
    with pytest.raises((ArtifactIntegrityError, OSError)):
        next(_read(store, ref, profile))


def test_wrong_owner_context_cannot_begin_segment_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    profile = _profile()
    ref = _write(store, b"data that spans several segments", profile)
    opened: list[str] = []
    original = store.open_member_bounded

    def observe(selected, *args, **kwargs):
        opened.append(selected.kind)
        return original(selected, *args, **kwargs)

    monkeypatch.setattr(store, "open_member_bounded", observe)
    cursor = iter_segmented_artifact(
        store,
        ref,
        profile=profile,
        expected_context={**_CONTEXT, "audience": "public"},
        segment_kind=_SEGMENT_KIND,
        index_kind=_INDEX_KIND,
    )
    with pytest.raises(ArtifactIntegrityError, match="context_mismatch"):
        next(cursor)
    assert opened == [_ROOT_KIND]


def test_segment_lost_after_first_byte_prevents_completed_read(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    profile = _profile(12)
    ref = _write(store, b"abcdefghijklmnoPQRSTUVWXYZ!123456", profile)
    meta = read_segmented_artifact_metadata(store, ref, profile=profile)
    page = _SegmentPage.model_validate_json(store.get_bytes(meta.root.ref))
    last = page.children[-1].ref
    cursor = _read(store, ref, profile)
    assert next(cursor) == b"abcdefghijkl"
    store._member_path(last.artifact_id, "blob", None).unlink()
    with pytest.raises((ArtifactIntegrityError, OSError)):
        list(cursor)


def test_failed_prepublication_verification_never_writes_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    profile = _profile(12)
    original = store.put_bytes
    kinds: list[str] = []
    segments = 0

    def write_and_remove_last(data, opts, **kwargs):
        nonlocal segments
        result = original(data, opts, **kwargs)
        kinds.append(opts.kind)
        if opts.kind == _SEGMENT_KIND:
            segments += 1
            if segments == 3:
                store._member_path(result.artifact_id, "blob", None).unlink()
        return result

    monkeypatch.setattr(store, "put_bytes", write_and_remove_last)
    with pytest.raises((ArtifactIntegrityError, OSError)):
        _write(store, b"abcdefghijklmnoPQRSTUVWXYZ!123456", profile)
    assert segments == 3
    assert _ROOT_KIND not in kinds


def test_attempt_record_failure_prevents_any_segment_write(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    data = b"unpublished"
    observed: list[SegmentedArtifactCheckpoint] = []

    def fail(checkpoint: SegmentedArtifactCheckpoint) -> None:
        observed.append(checkpoint)
        raise OSError("attempt log unavailable")

    with pytest.raises(ArtifactIntegrityError, match="checkpoint_consumer_failed"):
        write_segmented_artifact(
            store,
            [data],
            options=PutOptions(kind=_ROOT_KIND, media_type="application/json"),
            profile=_profile(),
            context=_CONTEXT,
            segment_kind=_SEGMENT_KIND,
            index_kind=_INDEX_KIND,
            expected_content_sha256=hashlib.sha256(data).hexdigest(),
            on_checkpoint=fail,
        )
    assert len(observed) == 1
    assert observed[0].segment_count == 0
    assert observed[0].logical_segment_bytes == 0
    assert observed[0].physical_new_bytes == "unknown"
    assert not list(store.base.rglob("*.blob"))


def test_interrupted_segment_publication_retains_attempt_bytes_and_reuses_piece(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    data = b"segment one, then segment two"
    profile = _profile(8)
    checkpoints: list[SegmentedArtifactCheckpoint] = []

    def stop_after_piece(checkpoint: SegmentedArtifactCheckpoint) -> None:
        if checkpoint.segment_count == 1:
            raise OSError("checkpoint handoff interrupted after piece write")
        checkpoints.append(checkpoint)

    with pytest.raises(ArtifactIntegrityError, match="checkpoint_consumer_failed"):
        write_segmented_artifact(
            store,
            [data],
            options=PutOptions(kind=_ROOT_KIND, media_type="application/json"),
            profile=profile,
            context=_CONTEXT,
            segment_kind=_SEGMENT_KIND,
            index_kind=_INDEX_KIND,
            expected_content_sha256=hashlib.sha256(data).hexdigest(),
            on_checkpoint=stop_after_piece,
        )

    attempt = checkpoints[-1]
    assert attempt.segment_count == 0
    assert attempt.logical_segment_bytes == 0
    assert attempt.attempted_segment_bytes == profile.max_segment_bytes
    orphan = next(store.base.rglob("*.blob"))
    inode = orphan.stat().st_ino
    completed: list[SegmentedArtifactCheckpoint] = []
    ref = write_segmented_artifact(
        store,
        [data],
        options=PutOptions(kind=_ROOT_KIND, media_type="application/json"),
        profile=profile,
        context=_CONTEXT,
        segment_kind=_SEGMENT_KIND,
        index_kind=_INDEX_KIND,
        expected_content_sha256=hashlib.sha256(data).hexdigest(),
        resume_checkpoint=attempt,
        on_checkpoint=completed.append,
    )

    assert orphan.stat().st_ino == inode
    assert completed[-1].attempted_segment_bytes >= attempt.attempted_segment_bytes
    assert b"".join(_read(store, ref, profile)) == data


def test_checkpoint_observer_cannot_mutate_active_frontier(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    data = b"a complete segmented payload"
    profile = _profile(8)

    def mutate(checkpoint: SegmentedArtifactCheckpoint) -> None:
        checkpoint.context["run"] = "changed"
        for level in checkpoint.frontier:
            for node in level:
                node.ref.kind = "changed"

    ref = write_segmented_artifact(
        store,
        [data],
        options=PutOptions(kind=_ROOT_KIND, media_type="application/json"),
        profile=profile,
        context=_CONTEXT,
        segment_kind=_SEGMENT_KIND,
        index_kind=_INDEX_KIND,
        expected_content_sha256=hashlib.sha256(data).hexdigest(),
        on_checkpoint=mutate,
    )
    assert b"".join(_read(store, ref, profile)) == data


def test_valid_index_with_omitted_segment_cannot_claim_original_total(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    profile = _profile(12)
    ref = _write(store, b"abcdefghijklmnoPQRSTUVWXYZ!123456", profile)
    meta = read_segmented_artifact_metadata(store, ref, profile=profile)
    page = _SegmentPage.model_validate_json(store.get_bytes(meta.root.ref))
    omitted = _SegmentPage(children=page.children[:-1])
    forged_index = store.put_bytes(
        omitted.model_dump_json().encode(),
        PutOptions(
            kind=_INDEX_KIND,
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.segmented_artifact.index", version="1"),
        ),
        return_selected_profile=True,
    )
    forged_meta = meta.model_copy(
        update={"root": meta.root.model_copy(update={"ref": forged_index})}
    )
    forged_root = store.put_bytes(
        forged_meta.model_dump_json().encode(),
        PutOptions(
            kind=_ROOT_KIND,
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.segmented_artifact.root", version="1"),
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ArtifactIntegrityError, match="index_denominator_mismatch"):
        next(_read(store, forged_root, profile))


def test_nested_segments_preserve_order_and_owner_profile_boundaries(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas").for_tenant("tenant-a")
    profile = _profile(8)
    payload = bytes(range(100))
    ref = _write(store, payload, profile)
    meta = read_segmented_artifact_metadata(store, ref, profile=profile)
    assert meta.segment_count == 13
    assert meta.root.height >= 2
    assert b"".join(_read(store, ref, profile)) == payload
    foreign = store.for_tenant("tenant-b")
    with pytest.raises((ArtifactIntegrityError, PermissionError, ValueError)):
        next(_read(foreign, ref, profile))


def test_empty_content_has_one_verified_empty_segment(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    profile = _profile()
    ref = _write(store, b"", profile)
    metadata = read_segmented_artifact_metadata(store, ref, profile=profile)
    assert (metadata.byte_size, metadata.segment_count) == (0, 1)
    assert b"".join(_read(store, ref, profile)) == b""


def test_restart_rechecks_saved_prefix_and_reuses_lost_last_record(tmp_path: Path) -> None:
    payload = bytes(range(100))
    root = tmp_path / "cas"
    checkpoint_path = tmp_path / "checkpoint.json"
    result_path = tmp_path / "result.json"
    worker = tmp_path / "worker.py"
    worker.write_text(
        textwrap.dedent(
            """
            import hashlib, json, os, sys
            from pathlib import Path
            from polisyos.core.artifacts import (
                FileSystemCAS, PutOptions, SegmentedArtifactCheckpoint,
                SegmentedArtifactProfile, write_segmented_artifact,
            )
            from polisyos.core.artifacts._atomic_write import AtomicFileWriter

            root, saved, result = map(Path, sys.argv[1:4])
            mode = sys.argv[4]
            original = bytes(range(100))
            if mode == "bad":
                data = b"X" + original[1:]
            elif mode == "bad_tail":
                data = original[:50] + b"X" + original[51:]
            else:
                data = original
            store = FileSystemCAS(root)
            original_put = store.put_bytes
            segment_writes = 0
            def observed_put(data, options, **kwargs):
                global segment_writes
                if options.kind == "scientist.decision_grade_export.segment":
                    segment_writes += 1
                return original_put(data, options, **kwargs)
            store.put_bytes = observed_put
            profile = SegmentedArtifactProfile(
                max_segment_bytes=12, max_node_bytes=8192,
                max_manifest_bytes=16384, fanout=3, max_depth=12,
            )
            def save(position):
                if mode == "first" and position.segment_count == 4:
                    os._exit(77)
                AtomicFileWriter.write_atomic(
                    saved, position.model_dump_json().encode(), durable_parent=True,
                )
            checkpoint = None if mode == "first" else SegmentedArtifactCheckpoint.model_validate_json(
                saved.read_bytes()
            )
            ref = write_segmented_artifact(
                store, (data[:17], data[17:]),
                options=PutOptions(kind="scientist.decision_grade_export", media_type="application/json"),
                profile=profile,
                context={"audience":"reviewer", "head":"current-7", "run":"run-1"},
                segment_kind="scientist.decision_grade_export.segment",
                index_kind="scientist.decision_grade_export.segment_index",
                expected_content_sha256=hashlib.sha256(original).hexdigest(),
                resume_checkpoint=checkpoint,
                on_checkpoint=None if mode == "bad_tail" else save,
            )
            result.write_text(json.dumps({"ref":ref.model_dump(mode="json"), "writes":segment_writes}))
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
                str(root),
                str(checkpoint_path),
                str(result_path),
                mode,
            ],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )

    first = run("first")
    assert first.returncode == 77, first.stderr
    checkpoint_bytes = checkpoint_path.read_bytes()
    checkpoint = SegmentedArtifactCheckpoint.model_validate_json(checkpoint_bytes)
    assert checkpoint.segment_count == 3
    assert checkpoint.logical_segment_bytes == 36
    assert checkpoint.logical_index_bytes > 0
    assert checkpoint.physical_new_bytes == "unknown"
    store = FileSystemCAS(root)
    old_blobs = set(store.base.rglob("*.blob"))
    lost_digest = hashlib.sha256(payload[36:48]).hexdigest()
    lost_blob = store.base / lost_digest[:2] / lost_digest[2:4] / f"{lost_digest}.blob"
    lost_inode = lost_blob.stat().st_ino
    bad = run("bad")
    assert bad.returncode != 0
    assert "segmented_artifact_source_prefix_changed" in bad.stderr
    assert checkpoint_path.read_bytes() == checkpoint_bytes
    assert set(store.base.rglob("*.blob")) == old_blobs
    bad_tail = run("bad_tail")
    assert bad_tail.returncode != 0
    assert "segmented_artifact_source_digest_mismatch" in bad_tail.stderr
    assert checkpoint_path.read_bytes() == checkpoint_bytes
    assert not result_path.exists()
    resumed = run("resume")
    assert resumed.returncode == 0, resumed.stderr
    result = json.loads(result_path.read_text())
    assert result["writes"] == 6
    assert lost_blob.stat().st_ino == lost_inode
    ref = ArtifactRef.model_validate(result["ref"])
    assert b"".join(_read(store, ref, _profile(12))) == payload
