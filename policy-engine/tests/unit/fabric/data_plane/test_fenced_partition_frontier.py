"""Exercise conditional partition advancement with actual CAP source material."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from multiprocessing import get_context
from typing import TYPE_CHECKING, TypedDict

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    artifact_manifest_profile_sha256,
)
from polisyos.core.contracts.cursor import PartitionCursorState, PartitionSourceProgress
from polisyos.core.security import AccessScope, reset_current_access_scope, set_current_access_scope
from polisyos.fabric.connectors.base import ConnectionConfig
from polisyos.fabric.data_plane.cursor_store import (
    CursorStore,
    CursorStoreConflict,
    CursorStoreError,
)
from polisyos.fabric.data_plane.orchestrator import (
    IngestionResult,
    advance_bounded_source_partition,
    build_partitioned_ingestion_plan,
    run_partitioned_ingestion,
)
from polisyos.fabric.ingestion.partition_capture import (
    capture_verified_partition_source,
    resolve_partition_capture_scope,
)
from polisyos.fabric.storage.tenant_cas import (
    TenantSidecarScope,
    tenant_scoped_cas_root,
)
from tests._helpers.source_progress import finite_source_reader, write_source_history

if TYPE_CHECKING:
    from multiprocessing.connection import Connection
    from pathlib import Path

    from polisyos.core.contracts.cursor import PartitionAttemptFence
    from polisyos.fabric.data_plane.orchestrator import IngestionPartition
    from polisyos.fabric.ingestion.source_progress import FiniteSourceProgressReader

_HISTORY = [
    ("3", [{"event_id": "A", "source_version": "old"}]),
    (
        "9",
        [
            {"event_id": "A", "source_version": "old"},
            {"event_id": "A", "source_version": "corrected"},
        ],
    ),
]


def _state(cursor: str, cardinality: int) -> PartitionCursorState:
    return PartitionCursorState(
        plan_id="registered-bounded-source",
        partition_id="only-partition",
        connector_id="owner.finite",
        dataset_id="records",
        partition_key="default",
        status="succeeded",
        source_cursor=cursor,
        expected_cardinality=cardinality,
        updated_at=datetime(2026, 10, 21, tzinfo=UTC),
    )


def _progress(state: PartitionCursorState) -> PartitionSourceProgress:
    assert state.source_cursor is not None and state.expected_cardinality is not None
    return PartitionSourceProgress(
        plan_id=state.plan_id,
        partition_id=state.partition_id,
        connector_id=state.connector_id,
        dataset_id=state.dataset_id,
        partition_key=state.partition_key,
        source_cursor=state.source_cursor,
        cardinality=state.expected_cardinality,
        recorded_at=state.updated_at,
    )


def _publish_held_frontier_successor(
    cas_root: Path,
    source_reader: FiniteSourceProgressReader,
    scope: AccessScope,
    prior: ArtifactRef,
    attempt: PartitionAttemptFence,
    capture_ref: ArtifactRef,
    peer: Connection,
) -> None:
    import fcntl

    token = set_current_access_scope(scope)
    try:
        sidecar_scope = TenantSidecarScope.for_pre_scoped_store_root(
            cas_root, scope.tenant_id, cell_id=scope.cell_id
        )
        owner = CursorStore(FileSystemCAS(cas_root), index_root=sidecar_scope.cursor_index_root)
        peer.send("ready")
        if not peer.poll(10) or peer.recv() != "publish":
            raise RuntimeError("successor writer did not receive the publish instruction")
        with owner._partition_lock_path.open("r+b") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                peer.send("frontier lock held")
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                peer.send("frontier lock missing")
        committed = owner.compare_and_commit_partition_state(
            _progress(_state("9", 2)),
            expected_prior_ref=prior,
            attempt_fence=attempt,
            verified_receipt=capture_ref,
            source_reader=source_reader,
            connection=ConnectionConfig(url=source_reader.transport_path.as_uri()),
        )
        peer.send(committed)
    finally:
        reset_current_access_scope(token)
        peer.close()


class _SourceBinding(TypedDict):
    source_reader: FiniteSourceProgressReader
    connection: ConnectionConfig


class _FrontierSelection(TypedDict):
    plan_id: str
    partition_id: str
    expected_ref: ArtifactRef
    expected_scope_sha256: str


@pytest.fixture
def source_reader(tmp_path: Path) -> FiniteSourceProgressReader:
    return finite_source_reader(
        tmp_path / "capture",
        connector_id="owner.finite",
        dataset_id="records",
        schema_id="owner.finite.records",
        snapshots=_HISTORY[:1],
    )


def test_actual_source_successor_cannot_be_replaced_by_stale_attempt(
    tmp_path: Path, source_reader: FiniteSourceProgressReader
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    cursors = CursorStore(cas)
    source = source_reader
    connection = ConnectionConfig(url=source.transport_path.as_uri())
    binding: _SourceBinding = {"source_reader": source, "connection": connection}
    scope = resolve_partition_capture_scope(reader=source, connection=connection)
    old = _state("3", 1)
    start = cursors.begin_partition_attempt(old, expected_prior_ref=None, **binding)
    old_capture = capture_verified_partition_source(
        cas, reader=source, connection=connection, attempt_id=start.attempt_id
    )
    old_head = cursors.compare_and_commit_partition_state(
        _progress(old),
        expected_prior_ref=None,
        attempt_fence=start,
        verified_receipt=old_capture,
        **binding,
    )

    restarted = CursorStore(cas)
    assert restarted.find_partition_frontier(old.plan_id, old.partition_id) == old_head
    assert restarted.find_partition_frontier_state(old.plan_id, old.partition_id) == _progress(old)
    assert (
        restarted.compare_and_commit_partition_state(
            _progress(old),
            expected_prior_ref=None,
            attempt_fence=start,
            verified_receipt=old_capture,
            **binding,
        )
        == old_head
    )

    with pytest.raises(CursorStoreConflict, match="already has a partition owner"):
        restarted.begin_partition_attempt(
            old.model_copy(update={"plan_id": "parallel-plan-label"}),
            expected_prior_ref=None,
            **binding,
        )

    write_source_history(source, _HISTORY)
    assert scope == resolve_partition_capture_scope(reader=source, connection=connection)
    new = _state("9", 2)
    paused = restarted.begin_partition_attempt(new, expected_prior_ref=old_head, **binding)
    paused_capture = capture_verified_partition_source(
        cas, reader=source, connection=connection, attempt_id=paused.attempt_id
    )
    active = cursors.begin_partition_attempt(new, expected_prior_ref=old_head, **binding)
    new_capture = capture_verified_partition_source(
        cas, reader=source, connection=connection, attempt_id=active.attempt_id
    )

    with pytest.raises(CursorStoreConflict, match="attempt or prior commit was superseded"):
        restarted.compare_and_commit_partition_state(
            _progress(new),
            expected_prior_ref=old_head,
            attempt_fence=paused,
            verified_receipt=paused_capture,
            **binding,
        )
    with pytest.raises(CursorStoreConflict, match="CAP partition receipt is unavailable"):
        restarted.compare_and_commit_partition_state(
            _progress(new),
            expected_prior_ref=old_head,
            attempt_fence=active,
            verified_receipt=new_capture.model_copy(update={"manifest_profile_sha256": None}),
            **binding,
        )
    with pytest.raises(CursorStoreConflict, match="expected prior"):
        restarted.compare_and_commit_partition_state(
            _progress(new),
            expected_prior_ref=old_head.model_copy(update={"manifest_profile_sha256": None}),
            attempt_fence=active,
            verified_receipt=new_capture,
            **binding,
        )
    with pytest.raises(CursorStoreConflict):
        restarted.compare_and_commit_partition_state(
            _progress(new),
            expected_prior_ref=None,
            attempt_fence=active,
            verified_receipt=new_capture,
            **binding,
        )
    with pytest.raises(CursorStoreConflict):
        restarted.compare_and_commit_partition_state(
            _progress(new).model_copy(update={"cardinality": 3}),
            expected_prior_ref=old_head,
            attempt_fence=active,
            verified_receipt=new_capture,
            **binding,
        )
    assert restarted.find_partition_frontier(old.plan_id, old.partition_id) == old_head

    new_head = cursors.compare_and_commit_partition_state(
        _progress(new),
        expected_prior_ref=old_head,
        attempt_fence=active,
        verified_receipt=new_capture,
        **binding,
    )
    with pytest.raises(CursorStoreConflict):
        restarted.compare_and_commit_partition_state(
            _progress(new),
            expected_prior_ref=old_head,
            attempt_fence=paused,
            verified_receipt=paused_capture,
            **binding,
        )
    restarted.save_partition_state(old)

    fresh = CursorStore(cas)
    assert fresh.find_partition_frontier(new.plan_id, new.partition_id) == new_head
    assert fresh.find_partition_frontier_state(new.plan_id, new.partition_id) == _progress(new)
    assert fresh.find_partition_state(new.plan_id, new.partition_id) == old
    assert fresh.list_partition_states(plan_id=new.plan_id) == [old]
    assert fresh.load_partition_commit(new_head).capture_ref == new_capture
    assert fresh.load_partition_commit(new_head).attempt.expected_prior_ref == old_head
    assert fresh.load_partition_commit(old_head).capture_ref == old_capture


def test_held_committed_frontier_serializes_an_independent_successor(tmp_path: Path) -> None:
    pytest.importorskip("fcntl")
    source = finite_source_reader(
        tmp_path / "capture",
        connector_id="owner.finite",
        dataset_id="records",
        schema_id="owner.finite.records",
        snapshots=_HISTORY[:1],
    )
    scope = AccessScope.for_service(
        tenant_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        cell_id="018f47a0-0000-7000-8000-000000000001",
        spiffe_id="spiffe://local.test/owner/cap",
    )
    connection = ConnectionConfig(url=source.transport_path.as_uri())
    binding: _SourceBinding = {"source_reader": source, "connection": connection}
    cas_root = tenant_scoped_cas_root(tmp_path / "cas", scope.tenant_id)
    sidecar_scope = TenantSidecarScope.for_pre_scoped_store_root(
        cas_root, scope.tenant_id, cell_id=scope.cell_id
    )
    cas = FileSystemCAS(cas_root)
    owner = CursorStore(cas, index_root=sidecar_scope.cursor_index_root)
    token = set_current_access_scope(scope)
    try:
        old = _state("3", 1)
        first = owner.begin_partition_attempt(old, expected_prior_ref=None, **binding)
        first_capture = capture_verified_partition_source(
            cas, reader=source, connection=connection, attempt_id=first.attempt_id
        )
        prior = owner.compare_and_commit_partition_state(
            _progress(old),
            expected_prior_ref=None,
            attempt_fence=first,
            verified_receipt=first_capture,
            **binding,
        )
        prior_receipt = owner.load_partition_commit(prior)
        assert prior_receipt.committed_at is not None

        write_source_history(source, _HISTORY)
        successor = owner.begin_partition_attempt(
            _state("9", 2), expected_prior_ref=prior, **binding
        )
        successor_capture = capture_verified_partition_source(
            cas, reader=source, connection=connection, attempt_id=successor.attempt_id
        )
        selection: _FrontierSelection = {
            "plan_id": old.plan_id,
            "partition_id": old.partition_id,
            "expected_ref": prior,
            "expected_scope_sha256": first.capture_scope_sha256,
        }
        with (
            pytest.raises(CursorStoreConflict, match="exact selected commit"),
            owner.hold_committed_partition_frontier(
                **{
                    **selection,
                    "expected_ref": prior.model_copy(update={"manifest_profile_sha256": None}),
                }
            ),
        ):
            pytest.fail("profileless commit entered the hold")
        with (
            pytest.raises(CursorStoreConflict, match="capture scope"),
            owner.hold_committed_partition_frontier(
                **{**selection, "expected_scope_sha256": "f" * 64}
            ),
        ):
            pytest.fail("foreign capture scope entered the hold")
        other_actor = AccessScope.for_service(
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            spiffe_id="spiffe://local.test/owner/other",
        )
        other = set_current_access_scope(other_actor)
        try:
            with (
                pytest.raises(CursorStoreConflict, match="capture actor"),
                owner.hold_committed_partition_frontier(**selection),
            ):
                pytest.fail("foreign actor entered the hold")
        finally:
            reset_current_access_scope(other)

        other_cell = AccessScope.for_service(
            tenant_id=scope.tenant_id,
            cell_id="018f47a0-0000-7000-8000-000000000002",
            spiffe_id=scope.spiffe_id,
        )
        wrong_cell = set_current_access_scope(other_cell)
        try:
            with (
                pytest.raises(CursorStoreConflict, match="access scope"),
                owner.hold_committed_partition_frontier(**selection),
            ):
                pytest.fail("same actor from a different cell entered the hold")
        finally:
            reset_current_access_scope(wrong_cell)

        process_context = get_context("spawn")
        caller, peer = process_context.Pipe()
        writer = process_context.Process(
            target=_publish_held_frontier_successor,
            args=(cas_root, source, scope, prior, successor, successor_capture, peer),
        )
        before = owner._partition_frontier_path.read_bytes()
        try:
            writer.start()
            peer.close()
            assert caller.poll(10) and caller.recv() == "ready"
            with (
                pytest.raises(RuntimeError, match="abort held effect"),
                owner.hold_committed_partition_frontier(**selection) as held,
            ):
                assert held == prior_receipt
                assert held.attempt.capture_scope_sha256 == first.capture_scope_sha256
                assert held.attempt.actor_sha256 == first.actor_sha256
                assert held.committed_at == prior_receipt.committed_at
                caller.send("publish")
                assert caller.poll(10) and caller.recv() == "frontier lock held"
                assert not caller.poll(0.1)
                assert owner._partition_frontier_path.read_bytes() == before
                raise RuntimeError("abort held effect")
            assert caller.poll(10)
            current = caller.recv()
            assert isinstance(current, ArtifactRef)
        finally:
            caller.close()
            peer.close()
            if writer.pid is not None:
                writer.join(5)
                if writer.is_alive():
                    writer.terminate()
                    writer.join(5)
                if writer.is_alive():
                    writer.kill()
                    writer.join(5)
        assert writer.exitcode == 0
        assert owner.find_partition_frontier(old.plan_id, old.partition_id) == current
        assert owner.load_partition_commit(prior) == prior_receipt
        with (
            pytest.raises(CursorStoreConflict, match="committed partition frontier changed"),
            owner.hold_committed_partition_frontier(**selection),
        ):
            pytest.fail("superseded commit entered a current frontier hold")
    finally:
        reset_current_access_scope(token)


def test_staged_receipt_is_not_published_before_atomic_update(
    tmp_path: Path,
    source_reader: FiniteSourceProgressReader,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    cursors = CursorStore(cas)
    connection = ConnectionConfig(url=source_reader.transport_path.as_uri())
    binding: _SourceBinding = {"source_reader": source_reader, "connection": connection}
    state = _state("3", 1)
    start = cursors.begin_partition_attempt(state, expected_prior_ref=None, **binding)
    capture_ref = capture_verified_partition_source(
        cas, reader=source_reader, connection=connection, attempt_id=start.attempt_id
    )

    def fail_index_update(_index: object) -> None:
        raise OSError("interrupted before index replace")

    with monkeypatch.context() as patch:
        patch.setattr(cursors, "_save_partition_frontier_unlocked", fail_index_update)
        with pytest.raises(OSError, match="before index replace"):
            cursors.compare_and_commit_partition_state(
                _progress(state),
                expected_prior_ref=None,
                attempt_fence=start,
                verified_receipt=capture_ref,
                **binding,
            )

    staged_manifest = next(
        manifest
        for artifact_id in cas.iter_artifact_ids()
        if (manifest := cas.get_manifest(artifact_id)).kind == "fabric.partition_commit_receipt"
    )
    staged_ref = ArtifactRef(
        artifact_id=staged_manifest.artifact_id,
        kind=staged_manifest.kind,
        media_type=staged_manifest.media_type,
        manifest_profile_sha256=artifact_manifest_profile_sha256(staged_manifest),
    )
    restarted = CursorStore(cas)
    assert restarted.find_partition_frontier(state.plan_id, state.partition_id) is None
    with pytest.raises(CursorStoreConflict, match="outside the published history"):
        restarted.load_partition_commit(staged_ref)
    committed = restarted.compare_and_commit_partition_state(
        _progress(state),
        expected_prior_ref=None,
        attempt_fence=start,
        verified_receipt=capture_ref,
        **binding,
    )
    receipt = restarted.load_partition_commit(committed)
    assert receipt.capture_ref == capture_ref and receipt.committed_at is not None
    assert receipt.committed_at > state.updated_at
    assert restarted.find_partition_frontier(state.plan_id, state.partition_id) == committed
    if committed != staged_ref:
        with pytest.raises(CursorStoreConflict, match="outside the published history"):
            restarted.load_partition_commit(staged_ref)


def test_orchestrator_commits_whole_selected_source_cut(
    tmp_path: Path, source_reader: FiniteSourceProgressReader
) -> None:
    cas_root = tmp_path / "cas"
    connection = ConnectionConfig(url=source_reader.transport_path.as_uri())
    plan = build_partitioned_ingestion_plan(
        plan_id="retained-source-plan",
        connector_id="owner.finite",
        dataset_id="records",
        partition_key="default",
        partitions=[{"partition_id": "whole"}],
    )

    first = advance_bounded_source_partition(
        plan=plan,
        source_reader=source_reader,
        connection_config=connection,
        cas_root=cas_root,
        expected_prior_ref=None,
    )
    write_source_history(source_reader, _HISTORY)
    rebuilt_plan = build_partitioned_ingestion_plan(
        plan_id=plan.plan_id,
        connector_id=plan.connector_id,
        dataset_id=plan.dataset_id,
        partition_key=plan.partition_key,
        partitions=[{"partition_id": "whole", "source_cursor": "3", "expected_cardinality": 2}],
    )
    second = advance_bounded_source_partition(
        plan=rebuilt_plan,
        source_reader=source_reader,
        connection_config=connection,
        cas_root=cas_root,
        expected_prior_ref=first,
    )

    cursors = CursorStore(FileSystemCAS(cas_root))
    current = cursors.find_partition_frontier_state(plan.plan_id, "whole")
    assert current is not None
    assert (current.source_cursor, current.cardinality) == ("9", 2)
    assert cursors.find_partition_frontier(plan.plan_id, "whole") == second
    assert cursors.load_partition_commit(second).attempt.expected_prior_ref == first
    digest = first.artifact_id.hex
    predecessor_blob = (
        cas_root / "artifacts" / "sha256" / digest[:2] / digest[2:4] / f"{digest}.blob"
    )
    offline = predecessor_blob.with_suffix(".offline")
    predecessor_blob.rename(offline)
    try:
        with pytest.raises(CursorStoreError, match="selected partition predecessor is unavailable"):
            cursors.find_partition_frontier(plan.plan_id, "whole")
    finally:
        offline.rename(predecessor_blob)
    assert cursors.find_partition_frontier(plan.plan_id, "whole") == second


def test_same_plan_runs_ordinary_ingestion_after_source_progress(
    tmp_path: Path, source_reader: FiniteSourceProgressReader
) -> None:
    cas_root = tmp_path / "cas"
    cas = FileSystemCAS(cas_root)
    plan = build_partitioned_ingestion_plan(
        plan_id="shared-registered-plan",
        connector_id="owner.finite",
        dataset_id="records",
        partition_key="default",
        partitions=[{"partition_id": "whole"}],
    )
    receipt = advance_bounded_source_partition(
        plan=plan,
        source_reader=source_reader,
        connection_config=ConnectionConfig(url=source_reader.transport_path.as_uri()),
        cas_root=cas_root,
        expected_prior_ref=None,
    )
    cursors = CursorStore(cas)

    def ingest_owned_rows(partition: IngestionPartition) -> IngestionResult:
        source_history = json.loads(source_reader.fixture_path.read_bytes())
        rows = source_history["snapshots"][-1]["rows"]
        result_ref = cas.put_json(
            {"partition": partition.partition_id, "rows": rows},
            PutOptions(kind="test.partition_ingestion_result", media_type="application/json"),
        )
        return IngestionResult(datasets_fetched=1, cursor_ref=str(result_ref.artifact_id))

    [result] = run_partitioned_ingestion(
        plan=plan,
        connector_manifest={},
        source="owned-finite-fixture",
        license_name="test-fixture",
        cas_root=cas_root,
        partition_handler=ingest_owned_rows,
    )
    assert result.status == "succeeded" and result.cursor_ref is not None
    assert json.loads(cas.get_bytes(result.cursor_ref)) == {
        "partition": "whole",
        "rows": _HISTORY[0][1],
    }
    execution = cursors.find_partition_state(plan.plan_id, "whole")
    assert execution is not None and execution.source_cursor == result.cursor_ref
    assert cursors.find_partition_frontier(plan.plan_id, "whole") == receipt


def test_changed_actual_transport_cannot_publish_an_authentic_retained_capture(
    tmp_path: Path,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    cursors = CursorStore(cas)
    rows = [{"event_id": "A", "source_version": "old", "numerator": 18}]
    transport = tmp_path / "events.jsonl"
    actual = (json.dumps(rows[0]) + "\n").encode()
    transport.write_bytes(actual)
    source = finite_source_reader(
        tmp_path / "source",
        connector_id="owner.finite",
        dataset_id="records",
        schema_id="owner.finite.records",
        snapshots=[("3", rows)],
        transport_path=transport,
    )
    connection = ConnectionConfig(url=transport.as_uri())
    binding: _SourceBinding = {"source_reader": source, "connection": connection}
    state = _state("3", 1)
    attempt = cursors.begin_partition_attempt(state, expected_prior_ref=None, **binding)
    capture_ref = capture_verified_partition_source(
        cas, reader=source, connection=connection, attempt_id=attempt.attempt_id
    )
    transport.write_bytes(actual.replace(b"18", b"25"))
    assert resolve_partition_capture_scope(reader=source, connection=connection) == (
        attempt.capture_scope_sha256
    )

    with pytest.raises(CursorStoreConflict, match="differs from the live source owner"):
        cursors.compare_and_commit_partition_state(
            _progress(state),
            expected_prior_ref=None,
            attempt_fence=attempt,
            verified_receipt=capture_ref,
            **binding,
        )
    assert cursors.find_partition_frontier(state.plan_id, state.partition_id) is None

    transport.write_bytes(actual)
    restored = cursors.compare_and_commit_partition_state(
        _progress(state),
        expected_prior_ref=None,
        attempt_fence=attempt,
        verified_receipt=capture_ref,
        **binding,
    )
    transport.write_bytes(actual.replace(b"18", b"25"))
    assert cursors.load_partition_commit(restored).capture_ref == capture_ref


def test_legacy_resume_records_remain_usable_without_promoting_their_cursor(
    tmp_path: Path, source_reader: FiniteSourceProgressReader
) -> None:
    cursors = CursorStore(FileSystemCAS(tmp_path / "cas"))
    old = _state("3", 1)
    legacy_ref = cursors.save_partition_state(old)

    with pytest.raises(CursorStoreConflict, match="expected prior partition commit"):
        cursors.begin_partition_attempt(
            old,
            expected_prior_ref=legacy_ref,
            source_reader=source_reader,
            connection=ConnectionConfig(url=source_reader.transport_path.as_uri()),
        )
    assert cursors.find_partition_frontier(old.plan_id, old.partition_id) is None
    assert cursors.find_partition_state(old.plan_id, old.partition_id) == old
    new = _state("9", 2)
    assert cursors.save_partition_state(new) != legacy_ref
    assert cursors.list_partition_states(plan_id=new.plan_id) == [new]


def test_access_scope_alone_controls_capture_fence_and_restart_read(
    tmp_path: Path, source_reader: FiniteSourceProgressReader
) -> None:
    tenant_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    cell_id = "018f47a0-0000-7000-8000-000000000001"
    cas_root = tmp_path / "cas"
    plan = build_partitioned_ingestion_plan(
        plan_id="scoped-bounded-plan",
        connector_id="owner.finite",
        dataset_id="records",
        partition_key="default",
        tenant_id=tenant_id,
        partitions=[{"partition_id": "whole"}],
    )
    owner_scope = AccessScope.for_service(
        tenant_id=tenant_id, cell_id=cell_id, spiffe_id="spiffe://policyos.test/owner"
    )
    connection = ConnectionConfig(url=source_reader.transport_path.as_uri())
    binding: _SourceBinding = {"source_reader": source_reader, "connection": connection}
    proposed = _state("9", 2).model_copy(update={"plan_id": plan.plan_id, "partition_id": "whole"})
    token = set_current_access_scope(owner_scope)
    try:
        ref = advance_bounded_source_partition(
            plan=plan,
            source_reader=source_reader,
            connection_config=connection,
            cas_root=cas_root,
            expected_prior_ref=None,
        )
        cas = FileSystemCAS(tenant_scoped_cas_root(cas_root, tenant_id))
        sidecar_scope = TenantSidecarScope.for_base_root(cas_root, tenant_id, cell_id=cell_id)
        cursors = CursorStore(cas, index_root=sidecar_scope.cursor_index_root)
        receipt = cursors.load_partition_commit(ref)
        assert (receipt.attempt.tenant_id, receipt.attempt.cell_id) == (tenant_id, cell_id)
        write_source_history(source_reader, _HISTORY)
        attempt = cursors.begin_partition_attempt(proposed, expected_prior_ref=ref, **binding)
        capture_ref = capture_verified_partition_source(
            cas, reader=source_reader, connection=connection, attempt_id=attempt.attempt_id
        )
    finally:
        reset_current_access_scope(token)

    peer_actor = AccessScope.for_service(
        tenant_id=tenant_id, cell_id=cell_id, spiffe_id="spiffe://policyos.test/peer"
    )
    token = set_current_access_scope(peer_actor)
    try:
        assert cursors.load_partition_commit(ref) == receipt
        with pytest.raises(CursorStoreConflict, match="different capture actor"):
            cursors.compare_and_commit_partition_state(
                _progress(proposed),
                expected_prior_ref=ref,
                attempt_fence=attempt,
                verified_receipt=capture_ref,
                **binding,
            )
        second = advance_bounded_source_partition(
            plan=plan,
            source_reader=source_reader,
            connection_config=connection,
            cas_root=cas_root,
            expected_prior_ref=ref,
        )
        assert cursors.load_partition_commit(second).attempt.actor_sha256 != attempt.actor_sha256
    finally:
        reset_current_access_scope(token)

    wrong_cell = AccessScope.for_service(
        tenant_id=tenant_id,
        cell_id="018f47a0-0000-7000-8000-000000000002",
        spiffe_id="spiffe://policyos.test/owner",
    )
    token = set_current_access_scope(wrong_cell)
    try:
        with pytest.raises(CursorStoreConflict, match="access scope"):
            cursors.load_partition_commit(ref)
    finally:
        reset_current_access_scope(token)
