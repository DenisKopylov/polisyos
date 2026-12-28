"""Read selected source-owner progress from the published epoch chain."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.security import AccessScope, reset_current_access_scope, set_current_access_scope
from polisyos.fabric.connectors.base import ConnectionConfig
from polisyos.fabric.data_plane.cursor_store import CursorStore
from polisyos.fabric.data_plane.epoch_source_progress import (
    SourceCutFrontierError,
    SourceCutProgressMember,
    read_source_cut_frontier,
)
from polisyos.fabric.data_plane.orchestrator import (
    PartitionedIngestionPlan,
    advance_bounded_source_partition,
    build_partitioned_ingestion_plan,
)
from polisyos.fabric.ingestion.partition_capture import (
    read_verified_partition_capture,
    resolve_partition_capture_actor,
    resolve_partition_capture_scope,
)
from polisyos.fabric.ingestion.source_progress import FiniteSourceProgressReader
from polisyos.fabric.storage.tenant_cas import TenantSidecarScope, tenant_scoped_cas_root
from polisyos.ir.connectors import VersionStrategy
from tests._helpers.source_progress import finite_source_reader, write_source_history

if TYPE_CHECKING:
    from pathlib import Path


_OLD = {
    "event_id": "metered",
    "source_version": "1",
    "cursor": 1,
    "representation_bytes_sha256": (
        "sha256:3b9db1dcd279628e27d5274026143e99c87384555d14e937e535aa8e87443254"
    ),
    "owner_recorded_at": "2026-12-04T14:16:10.816482+00:00",
}
_CORRECTED = {
    "event_id": "metered",
    "source_version": "2",
    "cursor": 2,
    "representation_bytes_sha256": (
        "sha256:fbd8ea52cb6cab5f521e35c163d0d9728e7dd3073ba1fd0ef7c888a8731396b7"
    ),
    "owner_recorded_at": "2026-12-04T14:16:27.429667+00:00",
}
_HISTORY = [
    ("1", [_OLD]),
    ("2", [_OLD, _CORRECTED]),
]


def _jsonl_row(row: dict[str, object]) -> bytes:
    return json.dumps(row, ensure_ascii=False).encode("utf-8")


def _write_transport(path: Path, rows: list[dict[str, object]]) -> None:
    path.write_bytes(b"".join(_jsonl_row(row) + b"\n" for row in rows))


def _source_case(
    tmp_path: Path,
    *,
    owner_history: list[tuple[str, list[dict[str, object]]]],
    transport_rows: list[dict[str, object]],
) -> tuple[FiniteSourceProgressReader, ConnectionConfig, Path]:
    source_root = tmp_path / "source"
    source_root.mkdir(parents=True)
    transport = source_root / "progress" / "municipal.jsonl"
    transport.parent.mkdir(parents=True)
    _write_transport(transport, transport_rows)
    reader = finite_source_reader(
        source_root,
        connector_id="l14_municipal_stream",
        dataset_id="controlled_metered_panel",
        schema_id="l14.source_event",
        snapshots=owner_history,
        event_fields=("event_id",),
        version_fields=("source_version",),
        transport_path=transport,
        version_strategy=VersionStrategy.REVISION,
    )
    return reader, ConnectionConfig(url=transport.as_uri()), transport


def _plan(*, tenant_id: str | None = None) -> PartitionedIngestionPlan:
    return build_partitioned_ingestion_plan(
        connector_id="l14_municipal_stream",
        dataset_id="controlled_metered_panel",
        partition_key="default",
        partitions=[{"partition_id": "whole"}],
        tenant_id=tenant_id,
    )


def _advance(
    *,
    plan: PartitionedIngestionPlan,
    reader: FiniteSourceProgressReader,
    connection: ConnectionConfig,
    cas_root: Path,
    expected_prior_ref: ArtifactRef | None,
) -> ArtifactRef:
    return advance_bounded_source_partition(
        plan=plan,
        source_reader=reader,
        connection_config=connection,
        cas_root=cas_root,
        expected_prior_ref=expected_prior_ref,
    )


def test_frontier_reads_every_published_source_cut_and_exact_ordered_rows(
    tmp_path: Path,
) -> None:
    reader, connection, transport = _source_case(
        tmp_path,
        owner_history=_HISTORY[:1],
        transport_rows=[_OLD],
    )
    cas_root = tmp_path / "cas"
    plan = _plan()
    first_ref = _advance(
        plan=plan,
        reader=reader,
        connection=connection,
        cas_root=cas_root,
        expected_prior_ref=None,
    )

    write_source_history(reader, _HISTORY)
    _write_transport(transport, [_OLD, _CORRECTED])
    current_ref = _advance(
        plan=plan,
        reader=reader,
        connection=connection,
        cas_root=cas_root,
        expected_prior_ref=first_ref,
    )

    store = FileSystemCAS(cas_root)
    cursors = CursorStore(store)
    expected_scope = resolve_partition_capture_scope(reader=reader, connection=connection)
    frontier_index_path = store.root / "partition_frontier_index.json"
    index_before = frontier_index_path.read_bytes()
    members = read_source_cut_frontier(
        cursors,
        store,
        plan_id=plan.plan_id,
        partition_id="whole",
        expected_scope_sha256=expected_scope,
    )

    assert all(isinstance(member, SourceCutProgressMember) for member in members)
    assert tuple(member.commit_ref for member in members) == (first_ref, current_ref)
    assert tuple(member.expected_prior_ref for member in members) == (None, first_ref)
    assert tuple(member.source_cursor for member in members) == ("1", "2")
    assert tuple(member.source_versions for member in members) == (
        ("1",),
        ("1", "2"),
    )
    first_row_sha = hashlib.sha256(_jsonl_row(_OLD)).hexdigest()
    corrected_row_sha = hashlib.sha256(_jsonl_row(_CORRECTED)).hexdigest()
    assert tuple(member.raw_jsonl_row_sha256s for member in members) == (
        (first_row_sha,),
        (first_row_sha, corrected_row_sha),
    )
    assert tuple(member.raw_representation_sha256s for member in members) == (
        (_OLD["representation_bytes_sha256"],),
        (_OLD["representation_bytes_sha256"], _CORRECTED["representation_bytes_sha256"]),
    )
    assert members[0].raw_jsonl_row_sha256s == members[1].raw_jsonl_row_sha256s[:1]
    assert members[0].raw_representation_sha256s == members[1].raw_representation_sha256s[:1]
    assert members[0].capture_ref != members[1].capture_ref
    assert members[0].witness_ref != members[1].witness_ref
    assert members[1].cardinality == 2
    for member in members:
        receipt = cursors.load_partition_commit(member.commit_ref)
        capture = read_verified_partition_capture(store, member.capture_ref)
        assert member.progress_ref == receipt.progress_ref
        assert member.capture_ref == receipt.capture_ref
        assert member.witness_ref == capture.witness_ref
        assert member.committed_at == receipt.committed_at
        assert member.committed_at is not None
        assert member.committed_at >= member.recorded_at

    # The frontier reader is a retained-evidence read. A later fixture change
    # cannot silently change the already published source epoch it returns.
    third = {
        "cursor": 3,
        "event_id": "another-case",
        "owner_recorded_at": "2026-12-04T14:16:36.000000+00:00",
        "representation_bytes_sha256": "sha256:" + "c" * 64,
        "source_version": "3",
    }
    write_source_history(reader, [*_HISTORY, ("3", [*_HISTORY[-1][1], third])])
    _write_transport(transport, [*_HISTORY[-1][1], third])
    assert (
        read_source_cut_frontier(
            cursors,
            store,
            plan_id=plan.plan_id,
            partition_id="whole",
            expected_scope_sha256=expected_scope,
        )
        == members
    )
    assert frontier_index_path.read_bytes() == index_before


@pytest.mark.parametrize(
    ("owner_history", "transport_rows", "reason", "rejected_at_binding"),
    [
        (
            _HISTORY[:1],
            [_OLD | {"representation_bytes_sha256": "sha256:" + "0" * 64}],
            "owner rows",
            True,
        ),
        (_HISTORY[:1], [_OLD, _OLD], "denominator", False),
        (_HISTORY, [_CORRECTED, _OLD], "owner rows", False),
    ],
)
def test_frontier_rejects_jsonl_rows_that_preserve_markers_but_not_owner_rows(
    tmp_path: Path,
    owner_history: list[tuple[str, list[dict[str, object]]]],
    transport_rows: list[dict[str, object]],
    reason: str,
    rejected_at_binding: bool,
) -> None:
    reader, connection, _transport = _source_case(
        tmp_path,
        owner_history=owner_history,
        transport_rows=transport_rows,
    )
    if rejected_at_binding:
        with pytest.raises(ValueError, match="actual JSONL source row differs from owner content"):
            resolve_partition_capture_scope(reader=reader, connection=connection)
        return

    cas_root = tmp_path / "cas"
    plan = _plan()
    _advance(
        plan=plan,
        reader=reader,
        connection=connection,
        cas_root=cas_root,
        expected_prior_ref=None,
    )

    store = FileSystemCAS(cas_root)
    with pytest.raises(SourceCutFrontierError, match=reason):
        read_source_cut_frontier(
            CursorStore(store),
            store,
            plan_id=plan.plan_id,
            partition_id="whole",
            expected_scope_sha256=resolve_partition_capture_scope(
                reader=reader, connection=connection
            ),
        )


def test_frontier_binds_owner_version_field_to_each_opaque_source_boundary(
    tmp_path: Path,
) -> None:
    wrong = _OLD | {"source_version": "different-boundary"}
    reader, connection, _transport = _source_case(
        tmp_path,
        owner_history=[("1", [wrong])],
        transport_rows=[wrong],
    )
    cas_root = tmp_path / "cas"
    plan = _plan()
    _advance(
        plan=plan,
        reader=reader,
        connection=connection,
        cas_root=cas_root,
        expected_prior_ref=None,
    )

    store = FileSystemCAS(cas_root)
    with pytest.raises(SourceCutFrontierError, match="row version differs"):
        read_source_cut_frontier(
            CursorStore(store),
            store,
            plan_id=plan.plan_id,
            partition_id="whole",
            expected_scope_sha256=resolve_partition_capture_scope(
                reader=reader, connection=connection
            ),
        )


def test_frontier_rejects_scope_and_cas_root_mismatch(tmp_path: Path) -> None:
    reader, connection, _transport = _source_case(
        tmp_path,
        owner_history=_HISTORY[:1],
        transport_rows=[_OLD],
    )
    cas_root = tmp_path / "cas"
    plan = _plan()
    _advance(
        plan=plan,
        reader=reader,
        connection=connection,
        cas_root=cas_root,
        expected_prior_ref=None,
    )
    expected_scope = resolve_partition_capture_scope(reader=reader, connection=connection)
    store = FileSystemCAS(cas_root)
    cursors = CursorStore(store)

    with pytest.raises(SourceCutFrontierError, match="scope"):
        read_source_cut_frontier(
            cursors,
            store,
            plan_id=plan.plan_id,
            partition_id="whole",
            expected_scope_sha256="0" * 64,
        )
    with pytest.raises(SourceCutFrontierError, match="same CAS root"):
        read_source_cut_frontier(
            cursors,
            FileSystemCAS(tmp_path / "foreign-cas"),
            plan_id=plan.plan_id,
            partition_id="whole",
            expected_scope_sha256=expected_scope,
        )


def test_frontier_keeps_historical_capture_actors_without_matching_current_actor(
    tmp_path: Path,
) -> None:
    tenant_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    cell_id = "018f47a0-0000-7000-8000-000000000001"
    reader, connection, transport = _source_case(
        tmp_path,
        owner_history=_HISTORY[:1],
        transport_rows=[_OLD],
    )
    cas_root = tmp_path / "cas"
    plan = _plan(tenant_id=tenant_id)
    actor_a = AccessScope.for_service(
        tenant_id=tenant_id,
        cell_id=cell_id,
        spiffe_id="spiffe://policyos.test/epoch-source-a",
    )
    actor_b = AccessScope.for_service(
        tenant_id=tenant_id,
        cell_id=cell_id,
        spiffe_id="spiffe://policyos.test/epoch-source-b",
    )

    token = set_current_access_scope(actor_a)
    try:
        actor_a_sha256 = resolve_partition_capture_actor()
        first_ref = _advance(
            plan=plan,
            reader=reader,
            connection=connection,
            cas_root=cas_root,
            expected_prior_ref=None,
        )
    finally:
        reset_current_access_scope(token)

    write_source_history(reader, _HISTORY)
    _write_transport(transport, [_OLD, _CORRECTED])
    token = set_current_access_scope(actor_b)
    try:
        actor_b_sha256 = resolve_partition_capture_actor()
        current_ref = _advance(
            plan=plan,
            reader=reader,
            connection=connection,
            cas_root=cas_root,
            expected_prior_ref=first_ref,
        )
        store = FileSystemCAS(tenant_scoped_cas_root(cas_root, tenant_id))
        sidecar_scope = TenantSidecarScope.for_base_root(cas_root, tenant_id, cell_id=cell_id)
        foreign = TenantSidecarScope.for_base_root(cas_root, tenant_id, cell_id="other-cell")
        for wrong_root in (foreign.cursor_index_root, store.root):
            with pytest.raises(SourceCutFrontierError, match="same CAS root and cell"):
                read_source_cut_frontier(
                    CursorStore(store, index_root=wrong_root),
                    store,
                    plan_id=plan.plan_id,
                    partition_id="whole",
                    expected_scope_sha256=resolve_partition_capture_scope(
                        reader=reader, connection=connection
                    ),
                )
        members = read_source_cut_frontier(
            CursorStore(store, index_root=sidecar_scope.cursor_index_root),
            store,
            plan_id=plan.plan_id,
            partition_id="whole",
            expected_scope_sha256=resolve_partition_capture_scope(
                reader=reader, connection=connection
            ),
        )
    finally:
        reset_current_access_scope(token)

    assert tuple(member.commit_ref for member in members) == (first_ref, current_ref)
    assert members[0].actor_sha256 == actor_a_sha256
    assert members[1].actor_sha256 == actor_b_sha256
    assert members[0].actor_sha256 != members[1].actor_sha256


def test_empty_frontier_is_distinct_from_a_configured_source_cut(tmp_path: Path) -> None:
    reader, connection, _transport = _source_case(
        tmp_path,
        owner_history=_HISTORY[:1],
        transport_rows=[_OLD],
    )
    store = FileSystemCAS(tmp_path / "cas")
    plan = _plan()

    assert (
        read_source_cut_frontier(
            CursorStore(store),
            store,
            plan_id=plan.plan_id,
            partition_id="whole",
            expected_scope_sha256=resolve_partition_capture_scope(
                reader=reader, connection=connection
            ),
        )
        == ()
    )
