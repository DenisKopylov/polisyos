"""Read back calibration and structural sensitivity through their native owners."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ensure_ir_artifact_store,
    load_core_json_artifact,
)
from polisyos.fabric import SimulationDB
from polisyos.fabric.world.store import (
    create_world_branch,
    create_world_snapshot,
    resolve_world_snapshot,
    update_world_branch_head,
)
from polisyos.fabric.world.store.snapshots import WorldBranchHeadConflictError
from polisyos.ir.analytics.ncm import NCMSpec, load_ncm_spec_default_view, persist_ncm_spec
from polisyos.ir.registry.refs import NCMSpecRef
from polisyos.runtime.quality.calibration_ledger import (
    build_calibration_ledger,
    calibration_influence_for_scope,
    persist_calibration_ledger,
)
from polisyos.runtime.quality.generation_cycle import (
    GenerationCycleError,
    load_joint_simulation_result,
    persist_joint_simulation_result,
)
from polisyos.runtime.quality.joint_simulation_horizon import (
    HorizonSpec,
    JointSimulationHorizonController,
)
from polisyos.runtime.quality.world_model_record import (
    BranchMode,
    WorldModelLimitations,
    build_world_model_record,
    load_world_model_record,
    world_model_artifact_views,
)
from tests._helpers.world_model_record import SNAPSHOT_ID, _build_record, _substrate_registry
from tests.unit.runtime.quality.test_calibration_ledger import _entry, _scope
from tests.unit.runtime.quality.test_joint_simulation_horizon import (
    _ncm_with_cross_term,
    _request,
)


@pytest.mark.integration
def test_calibration_and_structure_remain_separate_on_fresh_read(tmp_path: Path) -> None:
    """A proposed interaction changes the simulated result while world uncertainty stays fixed."""
    store = FileSystemCAS(tmp_path / "cas")
    scope = _scope()
    calibration = build_calibration_ledger(
        entries=[_entry(1, false_pass=True)],
        target_scope=scope,
        target_run_id="future-run",
        target_claim_id="future-claim",
        generated_at=datetime(2026, 5, 22, 12, 0, tzinfo=UTC),
    )
    calibration_ref = persist_calibration_ledger(calibration, store=store).calibration_ledger_ref

    baseline = _ncm_with_cross_term()
    proposed = baseline.model_dump(mode="python")
    for equation in proposed["structural_equations"]:
        if equation["variable"] == "firm_survival":
            # Preserve the individual coefficients. Only the structural interaction changes.
            equation["equation_params"]["noise_expression"] = (
                "1.0 + (2.0 * income_delta) + (3.0 * balance_delta) "
                "+ (7.0 * income_delta * balance_delta) + u"
            )
    proposal = NCMSpec.model_validate(proposed)
    ir_store = ensure_ir_artifact_store(store)
    basis_ncm_ref = persist_ncm_spec(ir_store, baseline)
    proposal_ref = persist_ncm_spec(ir_store, proposal)

    world_dir = tmp_path / "world"
    _, observed_world, model_spec, _ = _build_record(world_dir, artifact_store=store)
    observed = observed_world.record
    fabric = observed.fabric_world_ref
    root = Path(fabric.snapshot_root)
    observed_head = create_world_branch(
        root,
        branch_name="reviewed-observed",
        base_snapshot_id=fabric.snapshot_id,
        verified_head_required=True,
    )
    assert fabric.as_of_valid_time is not None
    scenario_head = create_world_branch(
        root,
        branch_name="interaction-hypothesis",
        base_snapshot_id=fabric.snapshot_id,
        branch_kind="scenario",
        scenario_ref=str(proposal_ref.artifact_id),
        assumption_lineage_refs=(str(proposal_ref.artifact_id),),
        model_lineage_refs=(str(basis_ncm_ref.artifact_id),),
        valid_from=fabric.as_of_valid_time,
        verified_head_required=True,
    )
    with SimulationDB(db_path=str(world_dir / "fabric-world.duckdb")) as db:
        staged = create_world_snapshot(
            db,
            snapshot_root=root,
            branch_name=scenario_head.branch_name,
            base_snapshot_id=fabric.snapshot_id,
            as_of_valid_time=fabric.as_of_valid_time,
            as_of_tx_time=fabric.as_of_tx_time,
            provenance={"structural_hypothesis_ref": str(proposal_ref.artifact_id)},
            advance_branch=False,
        )
    assert resolve_world_snapshot(root, branch_name=scenario_head.branch_name).snapshot_id == (
        fabric.snapshot_id
    )

    fresh = FileSystemCAS(store.root)
    fresh_ir = ensure_ir_artifact_store(fresh)
    assert scenario_head.observed_state == "simulated"
    assert scenario_head.scenario_ref == str(proposal_ref.artifact_id)
    with pytest.raises(WorldBranchHeadConflictError) as refusal:
        update_world_branch_head(
            root,
            branch_name=observed_head.branch_name,
            head_snapshot_id=staged.snapshot_id,
            expected_head_revision=observed_head.head_revision,
            expected_head_snapshot_id=observed_head.head_snapshot_id,
            actor="scenario-reviewer",
            reason="replace observed head with wrong branch",
        )
    assert refusal.value.event.conflict_summary.conflict_types == (
        "world_branch_successor_branch_mismatch",
    )
    assert resolve_world_snapshot(root, branch_name=observed_head.branch_name).snapshot_id == (
        fabric.snapshot_id
    )
    with pytest.raises(FileNotFoundError, match="no authorized snapshot"):
        resolve_world_snapshot(
            root,
            branch_name=scenario_head.branch_name,
            as_of_tx_time=fabric.as_of_tx_time,
            as_of_valid_time=fabric.as_of_valid_time,
        )
    scenario_tx_time = scenario_head.governance_events[-1].created_at
    data_forge_binding = world_dir / SNAPSHOT_ID / "data_forge_snapshot_binding.json"
    scenario_world = build_world_model_record(
        store,
        fabric_world_ref=fabric.model_copy(
            update={
                "branch": scenario_head.branch_name,
                "as_of_tx_time": scenario_tx_time,
            }
        ),
        data_forge_snapshot_binding_path=data_forge_binding,
        data_snapshot_ref=observed_world.data_snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=observed.skg_causal_prior_ref,
        substrate_registry=_substrate_registry(),
        region_or_jurisdiction=observed.region_or_jurisdiction,
        population_scope=observed.population_scope,
        policy_domain=observed.policy_domain,
        valid_time_scope=observed.valid_time_scope,
        tx_time_scope=scenario_tx_time,
        resolution=observed.resolution,
        branch_mode=BranchMode.SCENARIO,
        policy_slot_ids=tuple(slot.slot_id for slot in observed.policy_slot_map),
        producer_ref="test.branch_structural_sensitivity",
        required_substrate_families=("firm_fundamentals",),
        ncm_refs=(str(proposal_ref.artifact_id),),
        ncm_view_refs=(ArtifactRef.model_validate(proposal_ref.model_dump(mode="python")),),
        limitations=WorldModelLimitations(admissibility_blockers=("structural_hypothesis_only",)),
        candidate_only=True,
    )
    restored_observed = load_world_model_record(fresh, observed_world.record_ref)
    restored_scenario = load_world_model_record(fresh, scenario_world.record_ref)
    assert restored_observed == observed
    assert restored_scenario.branch_mode is BranchMode.SCENARIO
    assert restored_scenario.authority_status == "limited"
    assert restored_scenario.fabric_world_ref.branch == scenario_head.branch_name
    assert restored_scenario.fabric_world_ref.snapshot_id == fabric.snapshot_id
    assert restored_observed.skg_causal_prior_ref == restored_scenario.skg_causal_prior_ref
    (model_view,) = world_model_artifact_views(restored_scenario).ncm_refs
    scoped_proposal = load_ncm_spec_default_view(
        fresh_ir, NCMSpecRef.model_validate(model_view.model_dump())
    )

    base_request = _request(
        record=restored_observed,
        ncm=load_ncm_spec_default_view(fresh_ir, basis_ncm_ref),
    ).model_copy(update={"horizon": HorizonSpec(start=0, end=0, step=1)})
    proposed_request = _request(
        record=restored_scenario,
        ncm=scoped_proposal,
    ).model_copy(update={"horizon": base_request.horizon})
    controller = JointSimulationHorizonController()
    baseline_ref = persist_joint_simulation_result(controller.run(base_request), store=store)
    hypothesis_ref = persist_joint_simulation_result(controller.run(proposed_request), store=store)
    assert baseline_ref.artifact_id != hypothesis_ref.artifact_id

    assert fresh.verify(calibration_ref).ok
    calibration_view = calibration_influence_for_scope(
        load_core_json_artifact(fresh, calibration_ref),
        scope=scope,
        target_run_id="future-run",
        target_claim_id="future-claim",
    )
    assert calibration_view["claim_evidence_admissible"] is False
    assert calibration_view["current_run_evidence_refs"] == []
    base = load_joint_simulation_result(baseline_ref, store=fresh, expected_request=base_request)
    candidate = load_joint_simulation_result(
        hypothesis_ref, store=fresh, expected_request=proposed_request
    )
    assert base.world_model_record_content_hash == observed.content_hash
    assert candidate.world_model_record_content_hash == restored_scenario.content_hash
    assert base.world_credal_state_before == base.world_credal_state_after
    assert candidate.world_credal_state_before == candidate.world_credal_state_after
    assert candidate.world_credal_state_after == base.world_credal_state_after
    atoms = ("income_subsidy", "balance_grant")
    assert base.trajectory_for("joint", atoms).points[0].outcomes["firm_survival"] == 11.0
    assert candidate.trajectory_for("joint", atoms).points[0].outcomes["firm_survival"] == 13.0
    for atom in atoms:
        assert base.trajectory_for("individual", (atom,)).points[0].outcomes == (
            candidate.trajectory_for("individual", (atom,)).points[0].outcomes
        )
    for record in (base, candidate):
        assert record.uncertainty_kind == "K_sim"
        authority_blockers = record.promotion_ready_value_packet["authority_blockers"]
        assert "simulation_only_k_sim_not_world_evidence" in authority_blockers

    with pytest.raises(GenerationCycleError, match="receipt_payload_hash_binding_mismatch"):
        load_joint_simulation_result(
            hypothesis_ref,
            store=fresh,
            expected_receipt_payload_hash=base.receipt.payload_hash,
        )
