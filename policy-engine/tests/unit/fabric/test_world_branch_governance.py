from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier

import pytest

from polisyos.fabric.world.store import (
    WorldBranchHeadConflictError,
    WorldBranchRecord,
    WorldSegmentError,
    WorldSnapshotRecord,
    create_world_branch,
    delete_world_branch,
    emit_attr_fact,
    export_world_branch_governance,
    gc_world_snapshots,
    parse_world_mutation_notes,
    register_world_snapshot_record,
    resolve_world_snapshot,
    snapshots,
    stable_world_provenance_v1,
    update_world_branch_head,
)


def test_world_correction_mutation_requires_provenance_and_is_parseable() -> None:
    fact = emit_attr_fact(
        subject_id="node.phase7",
        predicate_id="world.label",
        object_value="Corrected label",
        provenance=stable_world_provenance_v1(),
        valid_time="2024-01-01T00:00:00Z",
        mutation_kind="correction",
        corrects_fact_ref="world.fact:old",
        reason="late_arriving_source_revision",
        source_evidence_refs=("cas://sha256/source_revision",),
        lineage_ref="lin_correction_123",
        actor="fabric.ingestion.worldbank",
    )

    mutations = parse_world_mutation_notes(fact.provenance)

    assert len(mutations) == 1
    mutation = mutations[0]
    assert mutation.mutation_kind == "correction"
    assert mutation.corrects_fact_ref == "world.fact:old"
    assert mutation.source_evidence_refs == ("cas://sha256/source_revision",)
    assert mutation.lineage_ref == "lin_correction_123"
    assert mutation.actor == "fabric.ingestion.worldbank"


def test_world_correction_mutation_fails_without_reason_or_evidence() -> None:
    with pytest.raises(WorldSegmentError, match="correction world mutations require"):
        emit_attr_fact(
            subject_id="node.phase7",
            predicate_id="world.label",
            object_value="Corrected label",
            provenance=stable_world_provenance_v1(),
            mutation_kind="correction",
            corrects_fact_ref="world.fact:old",
            actor="fabric.ingestion.worldbank",
        )


def test_scenario_branch_governance_is_retained_and_deletion_is_reviewable(
    tmp_path: Path,
) -> None:
    snapshot_root = tmp_path / "branch_governance"
    base = register_world_snapshot_record(
        snapshot_root,
        WorldSnapshotRecord(
            snapshot_id="world_snapshot_base",
            snapshot_path="s3://warehouse/world/base",
            created_at="2026-04-01T00:00:00Z",
            branch_name="main",
            base_snapshot_id="world_snapshot_base",
            storage_adapter="iceberg_table",
        ),
    )

    branch = create_world_branch(
        snapshot_root,
        branch_name="scenario.tax_shift",
        base_snapshot_id=base.snapshot_id,
        branch_kind="scenario",
        scenario_ref="scenario.tax_shift.v1",
        assumption_lineage_refs=("lin.assumption.tax_shift",),
        model_lineage_refs=("lin.model.counterfactual",),
        valid_from="2026-04-01T00:00:00Z",
        actor="analyst.phase7",
        reason="counterfactual review",
        retained_audit_ref="cas://sha256/audit_branch",
    )

    assert branch.observed_state == "simulated"
    assert (
        branch.provenance["scenario_contract"]["source_marker"]
        == "scenario_state_not_observed_world"
    )
    assert branch.provenance["scenario_contract"]["scenario_ref"] == "scenario.tax_shift.v1"

    head = register_world_snapshot_record(
        snapshot_root,
        WorldSnapshotRecord(
            snapshot_id="world_snapshot_scenario_head",
            snapshot_path="s3://warehouse/world/scenario-head",
            created_at="2026-04-02T00:00:00Z",
            branch_name="scenario.tax_shift",
            base_snapshot_id=base.snapshot_id,
            storage_adapter="iceberg_table",
            provenance={"actor": "analyst.phase7", "reason": "scenario materialized"},
        ),
    )
    updated = update_world_branch_head(
        snapshot_root,
        branch_name="scenario.tax_shift",
        head_snapshot_id=head.snapshot_id,
        actor="reviewer.phase7",
        reason="reviewed scenario head",
        retained_audit_ref="cas://sha256/audit_head",
    )
    deleted = delete_world_branch(
        snapshot_root,
        branch_name="scenario.tax_shift",
        actor="reviewer.phase7",
        reason="scenario superseded",
        retained_audit_ref="cas://sha256/audit_delete",
    )
    payload = export_world_branch_governance(snapshot_root, "scenario.tax_shift")
    event_kinds = [event["event_kind"] for event in payload["governance_events"]]

    assert updated.head_snapshot_id == head.snapshot_id
    assert deleted.deleted_at is not None
    assert "branch_created" in event_kinds
    assert "branch_head_updated" in event_kinds
    assert "branch_deleted" in event_kinds
    assert payload["observed_state"] == "simulated"

    with pytest.raises(FileNotFoundError, match="world branch was deleted"):
        resolve_world_snapshot(snapshot_root, branch_name="scenario.tax_shift")


def test_verified_branch_reopens_competing_successors_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch_name = "region.candidate"
    old_time = "2026-01-01T00:00:00Z"
    new_time = "2026-01-02T00:00:00Z"
    created = datetime(2026, 1, 3, tzinfo=UTC)
    activated = datetime(2026, 1, 4, tzinfo=UTC)
    rolled_back = datetime(2026, 1, 5, tzinfo=UTC)
    clock = created
    monkeypatch.setattr(snapshots, "utc_now", lambda: clock)

    def head_as_of(instant: datetime) -> str:
        return resolve_world_snapshot(
            tmp_path, branch_name=branch_name, as_of_tx_time=instant.isoformat()
        ).snapshot_id

    base = register_world_snapshot_record(
        tmp_path,
        WorldSnapshotRecord(
            snapshot_id="regional-base",
            snapshot_path="s3://world/base",
            created_at=old_time,
            as_of_tx_time=old_time,
            as_of_valid_time=old_time,
            storage_adapter="iceberg_table",
            provenance={"variable": "eligible_households"},
        ),
    )
    branch = create_world_branch(
        tmp_path,
        branch_name=branch_name,
        base_snapshot_id=base.snapshot_id,
        verified_head_required=True,
    )

    def candidate(snapshot_id: str, variable: str) -> WorldSnapshotRecord:
        return WorldSnapshotRecord(
            snapshot_id=snapshot_id,
            snapshot_path=f"s3://world/{snapshot_id}",
            created_at=new_time,
            as_of_tx_time=new_time,
            as_of_valid_time="2026-02-01T00:00:00Z",
            branch_name=branch_name,
            base_snapshot_id=base.snapshot_id,
            storage_adapter="iceberg_table",
            provenance={"variable": variable},
        )

    first = candidate("regional-candidate-a", "eligible_households")
    second = candidate("regional-candidate-b", "eligible_households")
    wrong_variable = candidate("regional-wrong-variable", "overall_households")
    with pytest.raises(ValueError, match="world_branch_requires_verified_head"):
        register_world_snapshot_record(tmp_path, first)
    for proposal in (first, second, wrong_variable):
        register_world_snapshot_record(tmp_path, proposal, advance_branch=False)
    with pytest.raises(ValueError, match="world snapshot already exists"):
        register_world_snapshot_record(
            tmp_path,
            candidate(wrong_variable.snapshot_id, "eligible_households"),
            advance_branch=False,
        )
    assert head_as_of(created) == base.snapshot_id
    with pytest.raises(FileNotFoundError, match="no authorized snapshot"):
        head_as_of(datetime.fromisoformat(new_time))

    def verify(record: WorldBranchRecord, snapshot: WorldSnapshotRecord, actor: str) -> str | None:
        predecessor = resolve_world_snapshot(tmp_path, snapshot_id=record.head_snapshot_id)
        if actor != "regional.reviewer":
            return None
        if snapshot.provenance["variable"] != predecessor.provenance["variable"]:
            return None
        return f"review://{record.head_revision}/{snapshot.snapshot_id}"

    def select(
        head: WorldBranchRecord, successor: WorldSnapshotRecord, actor: str = "regional.reviewer"
    ) -> WorldBranchRecord:
        return update_world_branch_head(
            tmp_path,
            branch_name=branch_name,
            head_snapshot_id=successor.snapshot_id,
            expected_head_snapshot_id=head.head_snapshot_id,
            expected_head_revision=head.head_revision,
            actor=actor,
            reason="Review the regional comparison",
            verify_head=verify,
        )

    with pytest.raises(WorldBranchHeadConflictError, match="world_branch_successor_unverified"):
        select(branch, wrong_variable)

    barrier = Barrier(2)

    def compete(successor: WorldSnapshotRecord) -> WorldBranchRecord | WorldBranchHeadConflictError:
        barrier.wait(timeout=10)
        try:
            return select(branch, successor)
        except WorldBranchHeadConflictError as exc:
            return exc

    clock = activated
    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(compete, (first, second)))
    winners = [outcome for outcome in outcomes if isinstance(outcome, WorldBranchRecord)]
    refusals = [
        outcome for outcome in outcomes if isinstance(outcome, WorldBranchHeadConflictError)
    ]
    (winner,) = winners
    (stale,) = refusals
    assert stale.code == "world_branch_expected_head_changed"
    assert winner.head_revision == branch.head_revision + 1
    assert resolve_world_snapshot(tmp_path, branch_name=branch_name).snapshot_id == (
        winner.head_snapshot_id
    )
    assert head_as_of(activated) == winner.head_snapshot_id
    assert head_as_of(created) == base.snapshot_id
    assert (
        resolve_world_snapshot(
            tmp_path,
            branch_name=branch_name,
            as_of_tx_time=activated.isoformat(),
            as_of_valid_time="2026-01-31T00:00:00Z",
        ).snapshot_id
        == base.snapshot_id
    )

    with pytest.raises(WorldBranchHeadConflictError, match="world_branch_successor_unverified"):
        select(winner, base, actor="regional.analyst")
    clock = rolled_back
    returned = select(winner, base)
    assert returned.head_revision == winner.head_revision + 1
    assert resolve_world_snapshot(tmp_path, branch_name=branch_name).snapshot_id == base.snapshot_id
    assert head_as_of(rolled_back) == base.snapshot_id
    assert head_as_of(activated) == winner.head_snapshot_id
    with pytest.raises(WorldBranchHeadConflictError, match="world_branch_expected_head_changed"):
        select(branch, first)

    payload = export_world_branch_governance(tmp_path, branch_name)
    events = payload["governance_events"]
    (rollback,) = (event for event in events if event["event_kind"] == "branch_head_rolled_back")
    assert rollback["source_snapshot_id"] == winner.head_snapshot_id
    assert rollback["target_snapshot_id"] == base.snapshot_id
    assert rollback["retained_audit_ref"] == f"review://{winner.head_revision}/{base.snapshot_id}"
    (incompatible,) = (
        event for event in events if event["target_snapshot_id"] == (wrong_variable.snapshot_id)
    )
    assert incompatible["conflict_summary"]["unresolved"]
    assert incompatible["conflict_summary"]["conflict_types"] == (
        "world_branch_successor_unverified",
    )
    assert (
        winner.head_snapshot_id in gc_world_snapshots(tmp_path, dry_run=True).retained_snapshot_ids
    )
    assert resolve_world_snapshot(tmp_path, snapshot_id=winner.head_snapshot_id).snapshot_id == (
        winner.head_snapshot_id
    )
