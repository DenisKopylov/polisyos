"""Exercise bounded scans of the real epoch owner-index directories."""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactIntegrityError,
    FileSystemCAS,
    InventoryResourceProfile,
    PutOptions,
)
from polisyos.core.contracts.decision_validity import (
    DecisionValidityStatus,
    EpochValidityBatchTarget,
    EpochValidityPendingBatch,
)
from polisyos.core.resources import WorkResourceProfile
from polisyos.runtime.http.resilience import (
    GuardedDependencyProxy,
    build_runtime_cas_guard,
    guard_runtime_cas,
)
from polisyos.scientist.validation._epoch_index_scan import (
    EpochIndexOwnerToken,
    EpochIndexRecordBytes,
    scan_epoch_owner_index,
)
from polisyos.scientist.validation.decision_validity import DecisionValidityService


def _profile(tmp_path: Path, *, index_bytes: int = 128 * 1024) -> InventoryResourceProfile:
    return InventoryResourceProfile(
        version="test.epoch-index.v1",
        work=WorkResourceProfile(
            owner="test.epoch-index",
            work_unit="bounded-record-and-sqlite-cache",
            memory_bytes_per_unit=256 * 1024,
            memory_capacity_bytes=1024 * 1024,
            memory_estimate_source="test.epoch-index.v1",
            capacity_source="test.epoch-index.v1",
        ),
        max_manifest_bytes=8192,
        max_index_bytes=index_bytes,
        minimum_free_bytes=3 * 1024**3,
        sqlite_cache_bytes=4096,
        reservation_directory=tmp_path / "leases",
    )


def _fixture(tmp_path: Path) -> tuple[Path, FileSystemCAS, Path]:
    root = tmp_path / "decision_validity"
    (root / "epoch_receipts").mkdir(parents=True)
    (root / "epoch_pending").mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    store = FileSystemCAS(tmp_path / "cas")
    store.put_bytes(
        b"epoch-index-scratch-owner",
        PutOptions(kind="test.epoch-index", media_type="text/plain"),
    )
    return root, store, scratch


def test_decision_validity_uses_only_the_registered_receiver_bound_cas_port(
    tmp_path: Path,
) -> None:
    _root, backend, scratch = _fixture(tmp_path)
    profile = _profile(tmp_path)
    registered = guard_runtime_cas(backend)
    unregistered = GuardedDependencyProxy(target=backend, guard=build_runtime_cas_guard())

    class ShadowProxy:
        def __init__(self, delegate: object) -> None:
            self._delegate = delegate

        def __getattr__(self, name: str) -> object:
            return getattr(self._delegate, name)

    ShadowProxy.__name__ = "GuardedDependencyProxy"
    ShadowProxy.__module__ = "polisyos.runtime.http.resilience"
    shadow = ShadowProxy(registered)
    assert type(shadow).__name__ == "GuardedDependencyProxy"
    assert type(shadow).__module__ == "polisyos.runtime.http.resilience"

    def service(store: object) -> DecisionValidityService:
        return DecisionValidityService(
            store,  # type: ignore[arg-type]
            epoch_index_resource_profile=profile,
            epoch_index_scratch_directory=scratch,
        )

    try:
        with service(registered).hold_completed_epoch_snapshot() as snapshot:
            assert snapshot.completed == ()
            assert snapshot.pending == ()

        with pytest.raises(
            ValueError,
            match="decision_validity_epoch_index_owner_not_established",
        ):
            with service(unregistered).hold_completed_epoch_snapshot():
                pytest.fail("unregistered CAS guard must not scan the owner index")

        with pytest.raises(
            ValueError,
            match="decision_validity_epoch_index_owner_not_established",
        ):
            with service(shadow).hold_completed_epoch_snapshot():
                pytest.fail("same-named local adapter must not scan the owner index")
    finally:
        registered.close()
        unregistered.close()


def _assert_scratch_slots_reclaimed(scratch: Path) -> None:
    """Persistent named slots keep only their lock marker after each scan."""
    for slot in scratch.iterdir():
        assert slot.is_dir()
        assert slot.name.startswith("polisyos-cas-inventory-slot-")
        assert {item.name for item in slot.iterdir()} == {".policyos-inventory-lock"}


def _name(batch_id: str) -> str:
    return hashlib.sha256(batch_id.strip().encode()).hexdigest() + ".json"


def _write(root: Path, phase: str, batch_id: str, *, marker: str | None = None) -> Path:
    payload = json.dumps(
        {"batch_id": batch_id, "marker": marker or batch_id},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    path = root / ("epoch_receipts" if phase == "completed" else "epoch_pending") / _name(batch_id)
    path.write_bytes(payload)
    return path


def _scanner(
    *,
    root: Path,
    store: FileSystemCAS,
    scratch: Path,
    records: list[EpochIndexRecordBytes],
    generation: list[int],
    profile: InventoryResourceProfile,
    slot: str = "test-epoch-owner-index",
    max_record_bytes: int = 16 * 1024,
    stop_probe=None,
):
    return scan_epoch_owner_index(
        owner_root=root,
        scratch_owner=store,
        scratch_directory=scratch,
        scratch_slot_id=slot,
        scratch_max_bytes=None,
        resource_profile=profile,
        max_record_bytes=max_record_bytes,
        capture_owner_token=lambda: EpochIndexOwnerToken("test-owner", str(generation[0])),
        process_record=records.append,
        stop_probe=stop_probe,
    )


def test_scan_is_deterministic_bounded_and_independent_of_two_index_profiles(
    tmp_path: Path,
) -> None:
    root, store, scratch = _fixture(tmp_path)
    _write(root, "completed", "completed-z")
    _write(root, "completed", "completed-a")
    _write(root, "pending", "pending-z")
    _write(root, "pending", "pending-a")
    generation = [4]
    summaries = []

    for index_bytes, slot in ((128 * 1024, "profile-small"), (256 * 1024, "profile-large")):
        seen: list[EpochIndexRecordBytes] = []
        summary = _scanner(
            root=root,
            store=store,
            scratch=scratch,
            records=seen,
            generation=generation,
            profile=_profile(tmp_path, index_bytes=index_bytes),
            slot=slot,
        )
        summaries.append(summary)
        assert [(row.phase, row.name) for row in seen] == sorted(
            (row.phase, row.name) for row in seen
        )
        assert [row.phase for row in seen] == [
            "completed",
            "completed",
            "pending",
            "pending",
        ]
        assert all(json.loads(row.raw_bytes)["batch_id"] for row in seen)
        assert summary.completed_count == 2
        assert summary.pending_count == 2
        assert summary.owner_token.generation == "4"
        _assert_scratch_slots_reclaimed(scratch)

    assert summaries[0].records_sha256 == summaries[1].records_sha256
    _assert_scratch_slots_reclaimed(scratch)


def test_scan_refuses_record_over_user_selected_byte_ceiling(tmp_path: Path) -> None:
    root, store, scratch = _fixture(tmp_path)
    _write(root, "completed", "too-large", marker="x" * 256)
    records: list[EpochIndexRecordBytes] = []

    with pytest.raises(ArtifactIntegrityError, match="epoch_index_record_limit_exceeded"):
        scan_epoch_owner_index(
            owner_root=root,
            scratch_owner=store,
            scratch_directory=scratch,
            scratch_slot_id="record-ceiling",
            scratch_max_bytes=None,
            resource_profile=_profile(tmp_path),
            max_record_bytes=32,
            capture_owner_token=lambda: EpochIndexOwnerToken("test-owner", "1"),
            process_record=records.append,
        )

    assert records == []
    _assert_scratch_slots_reclaimed(scratch)


def test_scan_rejects_symlinked_owner_record_without_following_it(tmp_path: Path) -> None:
    root, store, scratch = _fixture(tmp_path)
    target = tmp_path / "outside.json"
    target.write_text('{"batch_id":"outside"}', encoding="utf-8")
    link = root / "epoch_receipts" / (_name("linked"))
    link.symlink_to(target)
    records: list[EpochIndexRecordBytes] = []

    with pytest.raises(ArtifactIntegrityError, match="epoch_index_member_not_regular"):
        _scanner(
            root=root,
            store=store,
            scratch=scratch,
            records=records,
            generation=[1],
            profile=_profile(tmp_path),
            slot="symlink-member",
        )

    assert records == []
    _assert_scratch_slots_reclaimed(scratch)


def test_scan_rejects_owner_generation_change_during_processing(tmp_path: Path) -> None:
    root, store, scratch = _fixture(tmp_path)
    _write(root, "completed", "first")
    records: list[EpochIndexRecordBytes] = []
    generation = [8]

    def process(record: EpochIndexRecordBytes) -> None:
        records.append(record)
        generation[0] += 1

    with pytest.raises(ArtifactIntegrityError, match="epoch_index_owner_changed_during_scan"):
        scan_epoch_owner_index(
            owner_root=root,
            scratch_owner=store,
            scratch_directory=scratch,
            scratch_slot_id="generation-race",
            scratch_max_bytes=None,
            resource_profile=_profile(tmp_path),
            max_record_bytes=16 * 1024,
            capture_owner_token=lambda: EpochIndexOwnerToken("test-owner", str(generation[0])),
            process_record=process,
        )

    assert len(records) == 1
    _assert_scratch_slots_reclaimed(scratch)


def test_scan_rejects_owner_identity_change(tmp_path: Path) -> None:
    root, store, scratch = _fixture(tmp_path)
    _write(root, "pending", "first")
    tokens = iter(
        (
            EpochIndexOwnerToken("owner-before", "1"),
            EpochIndexOwnerToken("owner-after", "1"),
        )
    )

    with pytest.raises(ArtifactIntegrityError, match="epoch_index_owner_changed_during_scan"):
        scan_epoch_owner_index(
            owner_root=root,
            scratch_owner=store,
            scratch_directory=scratch,
            scratch_slot_id="identity-race",
            scratch_max_bytes=None,
            resource_profile=_profile(tmp_path),
            max_record_bytes=16 * 1024,
            capture_owner_token=lambda: next(tokens),
            process_record=lambda _: None,
        )

    _assert_scratch_slots_reclaimed(scratch)


def test_scan_refuses_concurrent_directory_membership_change(tmp_path: Path) -> None:
    root, store, scratch = _fixture(tmp_path)
    _write(root, "completed", "first")
    records: list[EpochIndexRecordBytes] = []
    generation = [3]
    ready = threading.Event()
    written = threading.Event()
    writer_errors: list[BaseException] = []

    def writer() -> None:
        try:
            assert ready.wait(5)
            _write(root, "pending", "late-batch")
        except BaseException as error:
            writer_errors.append(error)
        finally:
            written.set()

    worker = threading.Thread(target=writer)
    worker.start()

    def process(record: EpochIndexRecordBytes) -> None:
        records.append(record)
        ready.set()
        assert written.wait(5)

    with pytest.raises(ArtifactIntegrityError, match="epoch_index_names_changed_during_scan"):
        scan_epoch_owner_index(
            owner_root=root,
            scratch_owner=store,
            scratch_directory=scratch,
            scratch_slot_id="membership-race",
            scratch_max_bytes=None,
            resource_profile=_profile(tmp_path),
            max_record_bytes=16 * 1024,
            capture_owner_token=lambda: EpochIndexOwnerToken("test-owner", str(generation[0])),
            process_record=process,
        )

    worker.join(timeout=5)
    assert not worker.is_alive()
    assert writer_errors == []
    assert len(records) == 1
    _assert_scratch_slots_reclaimed(scratch)


def test_scan_refuses_changed_bytes_and_callback_failure_without_summary(tmp_path: Path) -> None:
    root, store, scratch = _fixture(tmp_path)
    original = _write(root, "pending", "target", marker="before")
    original_bytes = original.read_bytes()
    records: list[EpochIndexRecordBytes] = []
    changed = False

    def process_and_change(record: EpochIndexRecordBytes) -> None:
        nonlocal changed
        records.append(record)
        if not changed:
            changed = True
            _write(root, "pending", "target", marker="after")

    with pytest.raises(ArtifactIntegrityError, match="epoch_index_bytes_changed_during_scan"):
        scan_epoch_owner_index(
            owner_root=root,
            scratch_owner=store,
            scratch_directory=scratch,
            scratch_slot_id="bytes-race",
            scratch_max_bytes=None,
            resource_profile=_profile(tmp_path),
            max_record_bytes=16 * 1024,
            capture_owner_token=lambda: EpochIndexOwnerToken("test-owner", "same-token"),
            process_record=process_and_change,
        )

    assert len(records) == 1
    assert original_bytes != (root / "epoch_pending" / _name("target")).read_bytes()
    _assert_scratch_slots_reclaimed(scratch)

    with pytest.raises(ArtifactIntegrityError, match="epoch_index_record_consumer_failed"):
        scan_epoch_owner_index(
            owner_root=root,
            scratch_owner=store,
            scratch_directory=scratch,
            scratch_slot_id="consumer-failure",
            scratch_max_bytes=None,
            resource_profile=_profile(tmp_path),
            max_record_bytes=16 * 1024,
            capture_owner_token=lambda: EpochIndexOwnerToken("test-owner", "same-token"),
            process_record=lambda _: (_ for _ in ()).throw(RuntimeError("stop consumer")),
        )
    _assert_scratch_slots_reclaimed(scratch)


def test_scan_cancellation_and_scratch_exhaustion_return_no_summary(tmp_path: Path) -> None:
    root, store, scratch = _fixture(tmp_path)
    _write(root, "completed", "first")
    records: list[EpochIndexRecordBytes] = []
    calls = 0

    def stop_after_start() -> None:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise RuntimeError("cancel scan")

    with pytest.raises(ArtifactIntegrityError, match="epoch_index_scan_cancelled"):
        _scanner(
            root=root,
            store=store,
            scratch=scratch,
            records=records,
            generation=[1],
            profile=_profile(tmp_path),
            slot="cancelled-scan",
            stop_probe=stop_after_start,
        )
    _assert_scratch_slots_reclaimed(scratch)
    with pytest.raises(ArtifactIntegrityError):
        _scanner(
            root=root,
            store=store,
            scratch=scratch,
            records=[],
            generation=[1],
            profile=_profile(tmp_path, index_bytes=1),
            slot="exhausted-scratch",
        )
    _assert_scratch_slots_reclaimed(scratch)


def test_decision_validity_owner_uses_bounded_scan_for_both_epoch_phases(
    tmp_path: Path,
) -> None:
    """The canonical validity owner consumes pending and completed indexes atomically."""
    store = FileSystemCAS(tmp_path / "owner-cas")
    scratch = tmp_path / "owner-scratch"
    scratch.mkdir()
    transition_ref = store.put_bytes(
        b"transition source",
        PutOptions(kind="test.epoch-transition", media_type="text/plain"),
    )
    pending = EpochValidityPendingBatch(
        batch_id="owner-scan-batch",
        transition_artifact_ref=transition_ref,
        transition_content_hash=str(transition_ref.artifact_id),
        requested_query_context_ref="sha256:" + "1" * 64,
        verifier_provenance_ref=transition_ref,
        dependency_denominator_ref="sha256:" + "2" * 64,
        adjudication_denominator_ref="sha256:" + "3" * 64,
        targets=(
            EpochValidityBatchTarget(
                packet_ref=str(transition_ref.artifact_id),
                decision_lineage_key="lineage-owner-scan",
                dependency_key="dependency-owner-scan",
                status=DecisionValidityStatus.STALE,
                reason="synthetic owner-index test",
            ),
        ),
    )
    owner = DecisionValidityService(
        store,
        epoch_index_resource_profile=_profile(tmp_path),
        epoch_index_scratch_directory=scratch,
    )
    owner._state.save_epoch_pending(pending)

    with owner.hold_completed_epoch_snapshot() as snapshot:
        assert snapshot.completed == ()
        assert snapshot.pending == (pending,)

    _assert_scratch_slots_reclaimed(scratch)


def test_decision_validity_runtime_proxy_uses_registered_epoch_scan_bridge(
    tmp_path: Path,
) -> None:
    """The canonical owner scans its indexes through the runtime's exact CAS binding."""
    from polisyos.runtime.http.resilience import guard_runtime_cas

    backend = FileSystemCAS(tmp_path / "runtime-owner-cas")
    scratch = tmp_path / "runtime-owner-scratch"
    scratch.mkdir()
    guarded = guard_runtime_cas(backend)
    owner = DecisionValidityService(
        guarded,
        epoch_index_resource_profile=_profile(tmp_path),
        epoch_index_scratch_directory=scratch,
    )
    transition_ref = backend.put_bytes(
        b"runtime transition source",
        PutOptions(kind="test.epoch-transition", media_type="text/plain"),
    )
    provenance_ref = backend.put_bytes(
        b"runtime verifier provenance",
        PutOptions(kind="test.epoch-provenance", media_type="text/plain"),
    )
    pending = EpochValidityPendingBatch(
        batch_id="runtime-owner-scan-batch",
        transition_artifact_ref=transition_ref,
        transition_content_hash="sha256:" + "4" * 64,
        requested_query_context_ref="sha256:" + "5" * 64,
        verifier_provenance_ref=provenance_ref,
        dependency_denominator_ref="sha256:" + "6" * 64,
        adjudication_denominator_ref="sha256:" + "7" * 64,
        targets=(
            EpochValidityBatchTarget(
                packet_ref=str(transition_ref.artifact_id),
                decision_lineage_key="lineage-runtime-owner-scan",
                dependency_key="dependency-runtime-owner-scan",
                status=DecisionValidityStatus.STALE,
                reason="synthetic runtime owner-index test",
            ),
        ),
    )
    owner._state.save_epoch_pending(pending)

    with owner.hold_completed_epoch_snapshot() as snapshot:
        assert snapshot.completed == ()
        assert snapshot.pending == (pending,)

    _assert_scratch_slots_reclaimed(scratch)
