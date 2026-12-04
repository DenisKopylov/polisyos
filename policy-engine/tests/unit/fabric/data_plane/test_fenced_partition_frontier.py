"""Exercise conditional partition advancement with actual CAP source material."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, artifact_manifest_profile_sha256
from polisyos.core.contracts.cursor import PartitionCursorState
from polisyos.core.security import AccessScope, reset_current_access_scope, set_current_access_scope
from polisyos.fabric.connectors.base import ConnectionConfig
from polisyos.fabric.data_plane.cursor_store import CursorStore, CursorStoreConflict
from polisyos.fabric.data_plane.orchestrator import (
    advance_bounded_source_partition,
    build_partitioned_ingestion_plan,
)
from polisyos.fabric.ingestion.partition_capture import (
    capture_verified_partition_source,
    resolve_partition_capture_scope,
)
from polisyos.fabric.storage.tenant_cas import tenant_scoped_cas_root
from tests._helpers.source_progress import finite_source_reader, write_source_history

if TYPE_CHECKING:
    from pathlib import Path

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
    scope = resolve_partition_capture_scope(reader=source, connection=connection)
    old = _state("3", 1)
    start = cursors.begin_partition_attempt(old, expected_prior_ref=None, capture_scope=scope)
    old_capture = capture_verified_partition_source(
        cas, reader=source, connection=connection, attempt_id=start.attempt_id
    )
    old_head = cursors.compare_and_commit_partition_state(
        old, expected_prior_ref=None, attempt_fence=start, verified_receipt=old_capture
    )

    restarted = CursorStore(cas)
    assert restarted.find_partition_frontier(old.plan_id, old.partition_id) == old_head
    assert restarted.find_partition_state(old.plan_id, old.partition_id) == old
    assert (
        restarted.compare_and_commit_partition_state(
            old, expected_prior_ref=None, attempt_fence=start, verified_receipt=old_capture
        )
        == old_head
    )

    with pytest.raises(CursorStoreConflict, match="already has a partition owner"):
        restarted.begin_partition_attempt(
            old.model_copy(update={"plan_id": "parallel-plan-label"}),
            expected_prior_ref=None,
            capture_scope=scope,
        )

    write_source_history(source, _HISTORY)
    assert scope == resolve_partition_capture_scope(reader=source, connection=connection)
    new = _state("9", 2)
    paused = restarted.begin_partition_attempt(
        new, expected_prior_ref=old_head, capture_scope=scope
    )
    paused_capture = capture_verified_partition_source(
        cas, reader=source, connection=connection, attempt_id=paused.attempt_id
    )
    active = cursors.begin_partition_attempt(new, expected_prior_ref=old_head, capture_scope=scope)
    new_capture = capture_verified_partition_source(
        cas, reader=source, connection=connection, attempt_id=active.attempt_id
    )

    with pytest.raises(CursorStoreConflict, match="attempt or prior commit was superseded"):
        restarted.compare_and_commit_partition_state(
            new, expected_prior_ref=old_head, attempt_fence=paused, verified_receipt=paused_capture
        )
    with pytest.raises(CursorStoreConflict, match="CAP partition receipt is unavailable"):
        restarted.compare_and_commit_partition_state(
            new,
            expected_prior_ref=old_head,
            attempt_fence=active,
            verified_receipt=new_capture.model_copy(update={"manifest_profile_sha256": None}),
        )
    with pytest.raises(CursorStoreConflict, match="expected prior"):
        restarted.compare_and_commit_partition_state(
            new,
            expected_prior_ref=old_head.model_copy(update={"manifest_profile_sha256": None}),
            attempt_fence=active,
            verified_receipt=new_capture,
        )
    with pytest.raises(CursorStoreConflict):
        restarted.compare_and_commit_partition_state(
            new, expected_prior_ref=None, attempt_fence=active, verified_receipt=new_capture
        )
    with pytest.raises(CursorStoreConflict):
        restarted.compare_and_commit_partition_state(
            new.model_copy(update={"expected_cardinality": 3}),
            expected_prior_ref=old_head,
            attempt_fence=active,
            verified_receipt=new_capture,
        )
    assert restarted.find_partition_frontier(old.plan_id, old.partition_id) == old_head

    new_head = cursors.compare_and_commit_partition_state(
        new, expected_prior_ref=old_head, attempt_fence=active, verified_receipt=new_capture
    )
    with pytest.raises(CursorStoreConflict):
        restarted.compare_and_commit_partition_state(
            new, expected_prior_ref=old_head, attempt_fence=paused, verified_receipt=paused_capture
        )
    with pytest.raises(CursorStoreConflict):
        restarted.save_partition_state(old)

    fresh = CursorStore(cas)
    assert fresh.find_partition_frontier(new.plan_id, new.partition_id) == new_head
    assert fresh.find_partition_state(new.plan_id, new.partition_id) == new
    assert fresh.list_partition_states(plan_id=new.plan_id) == [new]
    assert fresh.load_partition_commit(new_head).capture_ref == new_capture
    assert fresh.load_partition_commit(new_head).attempt.expected_prior_ref == old_head
    assert fresh.load_partition_commit(old_head).capture_ref == old_capture


def test_staged_receipt_is_not_published_before_atomic_update(
    tmp_path: Path,
    source_reader: FiniteSourceProgressReader,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    cursors = CursorStore(cas)
    connection = ConnectionConfig(url=source_reader.transport_path.as_uri())
    state = _state("3", 1)
    start = cursors.begin_partition_attempt(
        state,
        expected_prior_ref=None,
        capture_scope=resolve_partition_capture_scope(reader=source_reader, connection=connection),
    )
    capture_ref = capture_verified_partition_source(
        cas, reader=source_reader, connection=connection, attempt_id=start.attempt_id
    )

    def fail_index_update(_index: object) -> None:
        raise OSError("interrupted before index replace")

    with monkeypatch.context() as patch:
        patch.setattr(cursors, "_save_partition_index_unlocked", fail_index_update)
        with pytest.raises(OSError, match="before index replace"):
            cursors.compare_and_commit_partition_state(
                state, expected_prior_ref=None, attempt_fence=start, verified_receipt=capture_ref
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
    assert (
        restarted.compare_and_commit_partition_state(
            state, expected_prior_ref=None, attempt_fence=start, verified_receipt=capture_ref
        )
        == staged_ref
    )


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
    current = cursors.find_partition_state(plan.plan_id, "whole")
    assert current is not None
    assert (current.source_cursor, current.expected_cardinality) == ("9", 2)
    assert cursors.find_partition_frontier(plan.plan_id, "whole") == second
    assert cursors.load_partition_commit(second).attempt.expected_prior_ref == first


def test_legacy_resume_records_remain_usable_without_promoting_their_cursor(tmp_path: Path) -> None:
    cursors = CursorStore(FileSystemCAS(tmp_path / "cas"))
    old = _state("3", 1)
    legacy_ref = cursors.save_partition_state(old)

    with pytest.raises(CursorStoreConflict, match="legacy partition state"):
        cursors.begin_partition_attempt(old, expected_prior_ref=legacy_ref, capture_scope="b" * 64)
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
    token = set_current_access_scope(owner_scope)
    try:
        ref = advance_bounded_source_partition(
            plan=plan,
            source_reader=source_reader,
            connection_config=ConnectionConfig(url=source_reader.transport_path.as_uri()),
            cas_root=cas_root,
            expected_prior_ref=None,
        )
        cursors = CursorStore(FileSystemCAS(tenant_scoped_cas_root(cas_root, tenant_id)))
        receipt = cursors.load_partition_commit(ref)
        assert (receipt.attempt.tenant_id, receipt.attempt.cell_id) == (tenant_id, cell_id)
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
