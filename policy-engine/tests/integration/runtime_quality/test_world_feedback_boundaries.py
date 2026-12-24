"""Read back calibration and causal candidates through their native owners."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ensure_ir_artifact_store,
    load_core_json_artifact,
)
from polisyos.core.contracts.runtime import RunCandidateSimulationN5ResultBody
from polisyos.fabric import SimulationDB
from polisyos.fabric.world.store import (
    create_world_branch,
    create_world_snapshot,
    get_world_branch,
    resolve_world_snapshot,
    update_world_branch_head,
)
from polisyos.fabric.world.store.snapshots import WorldBranchHeadConflictError
from polisyos.ir.analytics.ncm import NCMSpec, load_ncm_spec_default_view, persist_ncm_spec
from polisyos.ir.registry.refs import NCMSpecRef
from polisyos.runtime.http.services.acquisition_n5_projection import (
    build_candidate_simulation_result_payload,
)
from polisyos.runtime.quality.calibration_ledger import (
    build_calibration_ledger,
    calibration_influence_for_scope,
    persist_calibration_ledger,
)
from polisyos.runtime.quality.constrained_response import (
    ConstrainedResponseRuntime,
    ResponseEvent,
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

if TYPE_CHECKING:
    from polisyos.fabric.world.store import WorldBranchRecord
    from polisyos.ir import ModelSpec
    from polisyos.runtime.quality.world_model_record import WorldModelBuildResult


def _candidate_world(
    store: FileSystemCAS,
    world_dir: Path,
    observed_world: WorldModelBuildResult,
    model_spec: ModelSpec,
    branch: WorldBranchRecord,
    ncm_ref: NCMSpecRef,
    limitation: str,
) -> WorldModelBuildResult:
    observed = observed_world.record
    tx_time = branch.governance_events[-1].created_at
    data_forge_binding = world_dir / SNAPSHOT_ID / "data_forge_snapshot_binding.json"
    return build_world_model_record(
        store,
        fabric_world_ref=observed.fabric_world_ref.model_copy(
            update={"branch": branch.branch_name, "as_of_tx_time": tx_time},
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
        tx_time_scope=tx_time,
        resolution=observed.resolution,
        branch_mode=BranchMode.SCENARIO,
        policy_slot_ids=tuple(slot.slot_id for slot in observed.policy_slot_map),
        producer_ref="test.branch_feedback_sensitivity",
        required_substrate_families=("firm_fundamentals",),
        ncm_refs=(str(ncm_ref.artifact_id),),
        ncm_view_refs=(ArtifactRef.model_validate(ncm_ref.model_dump(mode="python")),),
        limitations=WorldModelLimitations(admissibility_blockers=(limitation,)),
        candidate_only=True,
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
    scenario_world = _candidate_world(
        store,
        world_dir,
        observed_world,
        model_spec,
        scenario_head,
        proposal_ref,
        "structural_hypothesis_only",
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

    for result_ref, record in ((baseline_ref, base), (hypothesis_ref, candidate)):
        candidate_body = RunCandidateSimulationN5ResultBody.model_validate(
            build_candidate_simulation_result_payload(
                ref=result_ref,
                manifest=fresh.get_manifest(result_ref),
                result=record,
                authority_purpose="candidate_scenario_n5_only",
                include_candidate_evidence_boundary=True,
            )
        )
        evidence_boundary = candidate_body.evidence_boundary
        assert evidence_boundary is not None
        assert evidence_boundary.simulation_receipt_payload_hash == record.receipt.payload_hash
        assert evidence_boundary.simulation_receipt_trajectory_count == len(record.trajectories)
        assert evidence_boundary.world_uncertainty_relation == "unchanged"
        assert "simulation_only_k_sim_not_world_evidence" in evidence_boundary.authority_blockers
        assert candidate_body.authority_purpose == "candidate_scenario_n5_only"
        assert candidate_body.publication_authority is False

    with pytest.raises(GenerationCycleError, match="receipt_payload_hash_binding_mismatch"):
        load_joint_simulation_result(
            hypothesis_ref,
            store=fresh,
            expected_receipt_payload_hash=base.receipt.payload_hash,
        )

    # Propose a different effect on the same graph and keep its lineage separate
    # from the structural hypothesis, calibration and observed fact.
    effect_payload = baseline.model_dump(mode="python")
    for equation in effect_payload["structural_equations"]:
        if equation["variable"] == "firm_survival":
            equation["equation_params"]["noise_expression"] = (
                "1.0 + (4.0 * income_delta) + (3.0 * balance_delta) "
                "+ (5.0 * income_delta * balance_delta) + u"
            )
    effect_model = NCMSpec.model_validate(effect_payload)
    effect_model_ref = persist_ncm_spec(ir_store, effect_model)
    effect_branch = create_world_branch(
        root,
        branch_name="effect-proposal",
        base_snapshot_id=fabric.snapshot_id,
        branch_kind="scenario",
        scenario_ref=str(effect_model_ref.artifact_id),
        assumption_lineage_refs=(str(effect_model_ref.artifact_id),),
        model_lineage_refs=(str(basis_ncm_ref.artifact_id),),
        valid_from=fabric.as_of_valid_time,
        verified_head_required=True,
    )
    effect_world = _candidate_world(
        store,
        world_dir,
        observed_world,
        model_spec,
        effect_branch,
        effect_model_ref,
        "effect_proposal_only",
    )
    retained_effect_world = load_world_model_record(fresh, effect_world.record_ref)
    (selected_effect_model,) = world_model_artifact_views(retained_effect_world).ncm_refs
    assert selected_effect_model == ArtifactRef.model_validate(effect_model_ref.model_dump())
    effect_request = _request(
        record=retained_effect_world,
        ncm=load_ncm_spec_default_view(
            fresh_ir, NCMSpecRef.model_validate(selected_effect_model.model_dump())
        ),
    ).model_copy(update={"horizon": base_request.horizon})
    effect_ref = persist_joint_simulation_result(controller.run(effect_request), store=store)
    effect = load_joint_simulation_result(effect_ref, store=fresh, expected_request=effect_request)
    base_income = base.trajectory_for("individual", ("income_subsidy",)).points[0].outcomes
    revised_income = effect.trajectory_for("individual", ("income_subsidy",)).points[0].outcomes
    old_value, new_value = base_income["firm_survival"], revised_income["firm_survival"]
    assert (old_value, new_value) == (3.0, 5.0)
    assert effect.trajectory_for("individual", ("balance_grant",)).points[0].outcomes == (
        base.trajectory_for("individual", ("balance_grant",)).points[0].outcomes
    )
    assert effect_ref.artifact_id not in (baseline_ref.artifact_id, hypothesis_ref.artifact_id)
    assert retained_effect_world.authority_status == "limited"
    assert effect.uncertainty_kind == "K_sim"
    effect_blockers = effect.promotion_ready_value_packet["authority_blockers"]
    assert "simulation_only_k_sim_not_world_evidence" in effect_blockers
    assert effect.world_credal_state_before == effect.world_credal_state_after
    assert effect.world_credal_state_after == base.world_credal_state_after

    observed_before = get_world_branch(root, observed_head.branch_name)
    custody_root = tmp_path / "effect-custody"
    receiver = ConstrainedResponseRuntime.open(
        root=custody_root, tenant_id="controlled-tenant", cell_id="controlled-cell"
    )
    proposal_event = ResponseEvent.model_validate(
        {
            "event_id": "scoped-effect-candidate",
            "aggregate_id": "world-feedback",
            "sequence": 0,
            "observed_at": "2026-05-22T12:00:00Z",
            "valid_at": "2026-05-22T12:00:00Z",
            "contract_ref": str(retained_effect_world.content_hash),
            "claim_ref": str(effect_ref.artifact_id),
            "population_ref": retained_effect_world.population_scope,
            "intervention_version": "controlled-intervention:v1",
            "measurement_epoch": fabric.snapshot_id,
            "current": {"E": "E0", "X": "X0", "V": "V0", "C": "C0"},
            "requested": {"E": "E1", "X": "X1", "V": "V0", "C": "C1"},
            "operation": "diagnose",
            "movement": "diagnosis_unresolved",
            "observation": {
                "movement": new_value - old_value,
                "maturity": "mature",
                "health": "valid",
                "expected_denominator": 1,
                "observed_denominator": 1,
            },
        }
    )
    candidate_receipt = receiver.append(proposal_event)
    attempt = proposal_event.model_copy(
        update={
            "event_id": "try-to-promote-the-same-effect",
            "sequence": 1,
            "previous_ticket": candidate_receipt.ticket,
            "current": candidate_receipt.assessment.custody_factors,
            "learning_requested": True,
            "world_write_requested": True,
        }
    )
    receipt = receiver.append(attempt)
    fresh_receiver = ConstrainedResponseRuntime.open(
        root=custody_root, tenant_id="controlled-tenant", cell_id="controlled-cell"
    )
    reopened_candidate = fresh_receiver.read(candidate_receipt.ticket)
    reopened = fresh_receiver.read(receipt.ticket)
    assert reopened_candidate.assessment.candidate_admissible
    assert reopened.previous_ticket == reopened_candidate.ticket
    assert reopened.event.claim_ref == str(effect_ref.artifact_id)
    assert reopened.event.claim_ref == reopened_candidate.event.claim_ref
    assert reopened.event.observation == reopened_candidate.event.observation
    assert reopened.event.observation.movement == new_value - old_value
    assert reopened.status == "failed_safe"
    assert not reopened.assessment.posterior_learning_allowed
    assert not reopened.assessment.world_write_allowed
    assert set(reopened.assessment.reasons) - set(reopened_candidate.assessment.reasons) == {
        "posterior_learning_not_admitted",
        "world_write_not_admitted",
    }
    assert resolve_world_snapshot(root, branch_name=observed_head.branch_name).snapshot_id == (
        fabric.snapshot_id
    )
    assert get_world_branch(root, observed_head.branch_name) == observed_before
    assert load_world_model_record(fresh, observed_world.record_ref) == observed
