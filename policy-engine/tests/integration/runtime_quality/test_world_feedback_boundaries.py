"""Read back calibration and causal candidates through their native owners."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import DataSnapshot
from polisyos.core.contracts.decision_validity import (
    DecisionBasisSection,
    DecisionDependencyKind,
    DecisionDependencyRef,
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
)
from polisyos.core.contracts.runtime import RunCandidateSimulationN5ResultBody
from polisyos.core.registry import build_default_registry_bundle
from polisyos.fabric import SimulationDB
from polisyos.fabric.world import (
    WorldSnapshotFactWrite,
    WorldSnapshotNodeWrite,
    WorldSnapshotWriteRequest,
    write_world_snapshot,
)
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
    OBSERVED_WORLD_SLOT_ROLE_PREFIX,
    HorizonSpec,
    JointSimulationHorizonController,
    JointSimulationRequest,
    NCMObservedWorldSlotInput,
    bind_world_model_observation_to_ncm_evidence,
    observed_world_slot_result_inputs,
)
from polisyos.runtime.quality.world_model_record import (
    BranchMode,
    FabricWorldRef,
    WorldModelLimitations,
    WorldModelRecordError,
    build_world_model_record,
    load_world_model_record,
    verify_observed_world_model_correction,
    world_model_artifact_views,
)
from polisyos.scientist.validation.decision_validity import DecisionValidityService
from tests._helpers.world_model_record import (
    FABRIC_PAYLOAD,
    SNAPSHOT_ID,
    _build_record,
    _model_spec,
    _skg_ref,
    _substrate_registry,
    _write_data_forge_binding,
)
from tests.unit.core.test_derivation_composition_oracles import (
    _fiscal_correction_nodes,
)
from tests.unit.core.test_derivation_composition_oracles import (
    _fixture as _fiscal_case,
)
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


def _write_observed_correction(
    owner_root: Path,
    store: FileSystemCAS,
    *,
    snapshot_id: str,
    valid_at: datetime,
    recorded_at: datetime,
    revenue_share: str,
    predecessor: ArtifactRef | None = None,
    select_foundry_input_profiles: bool = False,
) -> WorldModelBuildResult:
    """Persist one derived fiscal observation and its selected observed WMR."""
    from polisyos.core.derivations import materialize_derivation_dag

    owner_root.mkdir(parents=True, exist_ok=True)
    fiscal = _fiscal_case(owner_root, store=store)
    balance = materialize_derivation_dag(
        store,
        registry=fiscal["registry"],
        registry_ref=fiscal["registry_ref"],
        nodes=_fiscal_correction_nodes(fiscal, revenue_share=revenue_share),
        root_node_id="report",
        context=fiscal["context"],
    ).root
    amount = int(balance.series.points[0].value)
    source_ref = store.put_json(
        {
            **FABRIC_PAYLOAD,
            "government_balance": amount,
            "balance_certificate_ref": balance.certificate_artifact_ref.model_dump(mode="json"),
        },
        PutOptions(
            kind="fabric.world_payload",
            media_type="application/json",
            inputs=[
                input_ref_from_artifact_ref(
                    balance.certificate_artifact_ref, role="derivation_certificate"
                ),
                *(
                    [input_ref_from_artifact_ref(predecessor, role="predecessor_world_model")]
                    if predecessor is not None
                    else []
                ),
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    snapshot_ref = store.put_json(
        DataSnapshot(
            data_ref=source_ref,
            stats={"snapshot_id": snapshot_id, "government_balance": amount},
            notes=[f"snapshot_id:{snapshot_id}"],
        ),
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[input_ref_from_artifact_ref(source_ref, role="data_ref")],
        ),
        return_selected_profile=True,
    )
    root = owner_root / "fabric-world"
    effective = valid_at.isoformat()
    tx_time = recorded_at.isoformat()
    node_id = "observation:reviewed-fiscal-balance"
    write_world_snapshot(
        owner_root / "fabric-world.duckdb",
        WorldSnapshotWriteRequest(
            snapshot_root=root,
            snapshot_id=snapshot_id,
            branch_name="main",
            as_of_valid_time=effective,
            as_of_tx_time=tx_time,
            provenance={"source": str(source_ref.artifact_id)},
            nodes=(
                WorldSnapshotNodeWrite(
                    node_id=node_id,
                    kind="derived_observation",
                    label="reviewed fiscal balance",
                    artifact_id=str(source_ref.artifact_id),
                    props_ref=None,
                ),
            ),
            facts=(
                WorldSnapshotFactWrite(
                    fact_id=f"fact:{node_id}",
                    schema_version="1.0",
                    subject_id=node_id,
                    predicate_id=balance.series.variable_id,
                    object_value=str(amount),
                    target_id=None,
                    valid_time=effective,
                    tx_time=tx_time,
                    provenance_json={"source": str(source_ref.artifact_id)},
                    trust_json=None,
                    legal_json=None,
                    segment_id=None,
                ),
            ),
        ),
    )
    registry = build_default_registry_bundle(store)
    model_spec = _model_spec(snapshot_ref, registry.bundle_ref)
    return build_world_model_record(
        store,
        fabric_world_ref=FabricWorldRef(
            snapshot_root=str(root),
            snapshot_id=snapshot_id,
            branch="main",
            as_of_valid_time=effective,
            as_of_tx_time=tx_time,
            world_query_policy="default_allow_public",
            provenance_manifest_ref=str(source_ref.artifact_id),
        ),
        data_forge_snapshot_binding_path=_write_data_forge_binding(
            owner_root, snapshot_id=snapshot_id
        ),
        data_snapshot_ref=snapshot_ref,
        model_spec=model_spec,
        skg_causal_prior_ref=_skg_ref(owner_root / snapshot_id, snapshot_id=snapshot_id),
        substrate_registry=_substrate_registry(),
        region_or_jurisdiction="UA-30",
        population_scope="local-fixture-programme",
        policy_domain="fiscal_credit",
        valid_time_scope=effective,
        tx_time_scope=tx_time,
        resolution="firm_month",
        branch_mode=BranchMode.OBSERVED,
        policy_slot_ids=("agents.income", "government.balance"),
        producer_ref="tests.world_feedback_observed_correction",
        required_substrate_families=("firm_fundamentals",),
        limitations=WorldModelLimitations(admissibility_blockers=("local_evidence_only",)),
        candidate_only=True,
        select_foundry_input_profiles=select_foundry_input_profiles,
        return_selected_profile=True,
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


def test_observed_correction_keeps_historical_n5_result_and_selects_current_binding(
    tmp_path: Path,
) -> None:
    """A corrected observation gets a new N5 binding; the old result remains readable."""
    store = FileSystemCAS(tmp_path / "cas")
    now = datetime.now(UTC).replace(microsecond=0)
    # The fiscal derivation fixture has one certified point for year 2024.
    valid_at = datetime(2024, 12, 31, tzinfo=UTC)
    previous = _write_observed_correction(
        tmp_path / "corrected-world",
        store,
        snapshot_id="review-initial",
        valid_at=valid_at,
        recorded_at=now - timedelta(minutes=6),
        revenue_share="0.150000000505",
    )
    corrected = _write_observed_correction(
        tmp_path / "corrected-world",
        store,
        snapshot_id="review-corrected",
        valid_at=valid_at,
        recorded_at=now - timedelta(minutes=2),
        revenue_share="0.150000000590",
        predecessor=previous.record_ref,
    )

    correction = verify_observed_world_model_correction(
        store,
        previous_world_ref=previous.record_ref,
        corrected_world_ref=corrected.record_ref,
    )
    assert correction.previous_snapshot_ref == previous.data_snapshot_ref
    assert correction.corrected_snapshot_ref == corrected.data_snapshot_ref
    assert correction.valid_at == valid_at
    assert correction.source_known_at == now - timedelta(minutes=2)
    assert correction.previous_value != correction.corrected_value

    ncm = _ncm_with_cross_term()
    previous_request = _request(record=previous.record, ncm=ncm).model_copy(
        update={"horizon": HorizonSpec(start=0, end=0, step=1)}
    )
    corrected_request = _request(record=corrected.record, ncm=ncm).model_copy(
        update={"horizon": HorizonSpec(start=0, end=0, step=1)}
    )
    controller = JointSimulationHorizonController()
    previous_ref = persist_joint_simulation_result(controller.run(previous_request), store=store)
    corrected_ref = persist_joint_simulation_result(controller.run(corrected_request), store=store)

    fresh = FileSystemCAS(store.root)
    historical = load_joint_simulation_result(
        previous_ref, store=fresh, expected_request=previous_request
    )
    current = load_joint_simulation_result(
        corrected_ref, store=fresh, expected_request=corrected_request
    )
    assert historical.world_model_record_content_hash == previous.record.content_hash
    assert current.world_model_record_content_hash == corrected.record.content_hash
    assert historical.world_model_record_content_hash != current.world_model_record_content_hash
    with pytest.raises(GenerationCycleError):
        load_joint_simulation_result(corrected_ref, store=fresh, expected_request=previous_request)

    manifest = store.get_manifest(corrected.record_ref)
    incomplete_inputs = [
        edge
        for edge in manifest.inputs
        if edge.artifact_id != corrected.data_snapshot_ref.artifact_id
    ]
    assert len(incomplete_inputs) == len(manifest.inputs) - 1
    unsupported_ref = store.put_bytes(
        store.get_bytes(corrected.record_ref),
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            canon=manifest.canon,
            inputs=incomplete_inputs,
        ),
        return_selected_profile=True,
    )
    assert unsupported_ref.artifact_id == corrected.record_ref.artifact_id
    assert unsupported_ref.manifest_profile_sha256 != corrected.record_ref.manifest_profile_sha256
    with pytest.raises(WorldModelRecordError):
        verify_observed_world_model_correction(
            fresh,
            previous_world_ref=previous.record_ref,
            corrected_world_ref=unsupported_ref,
        )

    # The correction and refusal do not rewrite the already persisted historical result.
    assert (
        load_joint_simulation_result(
            previous_ref, store=FileSystemCAS(store.root), expected_request=previous_request
        ).world_model_record_content_hash
        == historical.world_model_record_content_hash
    )


@pytest.mark.integration
@pytest.mark.parametrize("interrupt_completion", [False, True])
def test_verified_world_correction_rebinds_ncm_candidate_and_invalidates_old_consumer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interrupt_completion: bool,
) -> None:
    """A selected corrected state reaches NCM evidence and stales its prior consumer."""
    tenant, cell = "world-feedback-tenant", "world-feedback-cell"
    store = FileSystemCAS(tmp_path / "cas").for_tenant(tenant, cell)
    now = datetime.now(UTC).replace(microsecond=0)
    valid_at = datetime(2024, 12, 31, tzinfo=UTC)
    previous = _write_observed_correction(
        tmp_path / "corrected-world",
        store,
        snapshot_id="ncm-correction-initial",
        valid_at=valid_at,
        recorded_at=now - timedelta(minutes=6),
        revenue_share="0.150000000505",
        select_foundry_input_profiles=True,
    )
    corrected = _write_observed_correction(
        tmp_path / "corrected-world",
        store,
        snapshot_id="ncm-correction-current",
        valid_at=valid_at,
        recorded_at=now - timedelta(minutes=2),
        revenue_share="0.150000000590",
        predecessor=previous.record_ref,
        select_foundry_input_profiles=True,
    )
    correction = verify_observed_world_model_correction(
        store,
        previous_world_ref=previous.record_ref,
        corrected_world_ref=corrected.record_ref,
    )
    assert correction.previous_snapshot_ref == previous.data_snapshot_ref
    assert correction.corrected_snapshot_ref == corrected.data_snapshot_ref
    assert correction.previous_value != correction.corrected_value

    fresh = FileSystemCAS(store.root).for_tenant(tenant, cell)
    previous_record = load_world_model_record(fresh, previous.record_ref)
    corrected_record = load_world_model_record(fresh, corrected.record_ref)
    selected_views = world_model_artifact_views(corrected_record)
    assert selected_views.data_snapshot_ref == corrected.data_snapshot_ref
    assert all(
        ref.manifest_profile_sha256 is not None
        for ref in (
            selected_views.data_snapshot_ref,
            selected_views.input_bindings_ref,
            selected_views.bound_state_snapshot_ref,
            selected_views.input_binding_report_ref,
        )
    )
    ncm = _ncm_with_cross_term()
    horizon = HorizonSpec(start=0, end=0, step=1)
    previous_request = _request(record=previous_record, ncm=ncm).model_copy(
        update={
            "horizon": horizon,
            "evidence_state": {
                "income_delta": 0.25,
                "balance_delta": -1.0,
                "labor_count_delta": 0.0,
                "firm_survival": 1.0,
            },
        }
    )
    corrected_request = _request(record=corrected_record, ncm=ncm).model_copy(
        update={
            "horizon": horizon,
            "evidence_state": {
                "income_delta": 0.25,
                "balance_delta": -1.0,
                "labor_count_delta": 0.0,
                "firm_survival": 1.0,
            },
        }
    )
    previous_request = JointSimulationRequest.model_validate(
        previous_request.model_dump(mode="python")
    )
    corrected_request = JointSimulationRequest.model_validate(
        corrected_request.model_dump(mode="python")
    )
    assert "observed_world_slot_inputs" not in previous_request.model_dump(mode="json")
    with pytest.raises(ValueError, match="ncm_observed_world_slot_input_unit_mismatch"):
        bind_world_model_observation_to_ncm_evidence(
            fresh,
            corrected_request,
            target_slot_id="government.balance",
            source_unit="usd_per_firm_month",
        )

    previous_bound = bind_world_model_observation_to_ncm_evidence(
        fresh,
        previous_request,
        target_slot_id="government.balance",
        source_unit="usd",
    )
    corrected_bound = bind_world_model_observation_to_ncm_evidence(
        fresh,
        corrected_request,
        target_slot_id="government.balance",
        source_unit="usd",
    )
    assert previous_bound.evidence_state is not None
    assert corrected_bound.evidence_state is not None
    assert previous_bound.evidence_state["income_delta"] == 0.25
    assert corrected_bound.evidence_state["income_delta"] == 0.25
    assert previous_bound.evidence_state["government.balance"] == correction.previous_value
    assert corrected_bound.evidence_state["government.balance"] == correction.corrected_value
    assert "balance_delta" not in previous_bound.evidence_state
    assert "balance_delta" not in corrected_bound.evidence_state
    observed_input = corrected_bound.observed_world_slot_inputs[0]
    from polisyos.runtime.quality.acquisition_evaluation import _generic_request_numerical_values

    numerical = _generic_request_numerical_values(corrected_bound)
    assert numerical["observed_world_slot_inputs"] == (observed_input,)
    assert observed_input.data_snapshot_ref == corrected.data_snapshot_ref
    assert (
        observed_input.bound_state_snapshot_ref
        == world_model_artifact_views(corrected_record).bound_state_snapshot_ref
    )
    assert observed_input.unit_relation_status == "consumer_asserted"
    assert observed_input.authority_purpose == "candidate_simulation_input"

    with pytest.raises(ValidationError):
        NCMObservedWorldSlotInput.model_validate(
            observed_input.model_dump(mode="python") | {"value": True}
        )
    conflicting_binding = observed_input.model_copy(update={"target_unit": "cad"})
    with pytest.raises(ValidationError, match="ncm_observed_world_slot_input_unit_mismatch"):
        NCMObservedWorldSlotInput.model_validate(conflicting_binding.model_dump(mode="python"))

    controller = JointSimulationHorizonController()
    previous_ref = persist_joint_simulation_result(controller.run(previous_bound), store=fresh)
    corrected_ref = persist_joint_simulation_result(controller.run(corrected_bound), store=fresh)
    reopened = FileSystemCAS(fresh.root).for_tenant(tenant, cell)
    previous_result = load_joint_simulation_result(
        previous_ref, store=reopened, expected_request=previous_bound
    )
    corrected_result = load_joint_simulation_result(
        corrected_ref, store=reopened, expected_request=corrected_bound
    )
    corrected_manifest = reopened.get_manifest(corrected_ref)
    expected_observed_edges = observed_world_slot_result_inputs(
        corrected_result,
        expected_request=corrected_bound,
    )
    observed_edges = [
        edge
        for edge in corrected_manifest.inputs
        if edge.role.startswith(OBSERVED_WORLD_SLOT_ROLE_PREFIX)
    ]
    assert observed_edges == expected_observed_edges
    assert len(observed_edges) == 3 * len(corrected_bound.observed_world_slot_inputs)
    with pytest.raises(ValueError, match="ncm_observed_world_slot_result_request_binding_mismatch"):
        observed_world_slot_result_inputs(corrected_result, expected_request=previous_bound)
    duplicate_result = corrected_result.model_copy(
        update={
            "diagnostics": {
                **corrected_result.diagnostics,
                "world_model_observed_input_bindings": [
                    *corrected_result.diagnostics["world_model_observed_input_bindings"],
                    *corrected_result.diagnostics["world_model_observed_input_bindings"],
                ],
            }
        }
    )
    with pytest.raises(ValueError, match="ncm_observed_world_slot_result_binding_mismatch"):
        observed_world_slot_result_inputs(duplicate_result)

    # A second selected manifest for the same payload must fail when one of
    # the exact observed source edges is absent.
    assert corrected_manifest.artifact_schema is not None
    omitted_role = observed_edges[-1].role
    incomplete_ref = reopened.put_json(
        {
            **corrected_result.content_bound_payload(),
            "receipt": corrected_result.receipt.model_dump(mode="json"),
        },
        PutOptions(
            kind=corrected_manifest.kind,
            media_type=corrected_manifest.media_type,
            schema=corrected_manifest.artifact_schema,
            inputs=[edge for edge in corrected_manifest.inputs if edge.role != omitted_role],
            tenant_context=corrected_manifest.tenant_context,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=True),
        return_selected_profile=True,
    )
    assert incomplete_ref.artifact_id == corrected_ref.artifact_id
    assert incomplete_ref.manifest_profile_sha256 != corrected_ref.manifest_profile_sha256
    with pytest.raises(GenerationCycleError):
        load_joint_simulation_result(
            incomplete_ref,
            store=reopened,
            expected_request=corrected_bound,
        )
    previous_outcome = (
        previous_result.trajectory_for("individual", ("income_subsidy",))
        .points[0]
        .outcomes["firm_survival"]
    )
    corrected_outcome = (
        corrected_result.trajectory_for("individual", ("income_subsidy",))
        .points[0]
        .outcomes["firm_survival"]
    )
    assert previous_outcome != corrected_outcome
    assert corrected_result.diagnostics["world_model_observed_input_authority_purpose"] == (
        "candidate_simulation_input"
    )
    assert (
        corrected_result.diagnostics["world_model_observed_input_bindings"][0][
            "world_model_record_content_hash"
        ]
        == corrected_record.content_hash
    )
    assert (
        corrected_result.diagnostics["world_model_observed_input_bindings"][0][
            "target_applicability_status"
        ]
        == "not_established"
    )
    assert corrected_result.diagnostics["world_model_observed_input_bindings"][0][
        "target_applicability_limitations"
    ] == [
        "ncm_target_population_not_declared",
        "ncm_target_variable_unit_not_declared",
        "ncm_target_time_scope_not_declared",
    ]

    from polisyos.runtime.quality.world_feedback import (
        persist_observed_candidate,
        prepare_observed_candidate_recalculation,
        read_observed_candidate_comparison,
    )

    retained = persist_observed_candidate(
        reopened, world_ref=previous.record_ref, request=previous_bound, result_ref=previous_ref
    )
    independent = persist_observed_candidate(
        reopened, world_ref=corrected.record_ref, request=corrected_bound, result_ref=corrected_ref
    )
    with pytest.raises(GenerationCycleError):
        persist_observed_candidate(
            reopened,
            world_ref=previous.record_ref,
            request=previous_bound,
            result_ref=corrected_ref,
        )
    service = DecisionValidityService(reopened)

    def register_candidate(
        *,
        run_id: str,
        snapshot_ref: ArtifactRef,
        result_ref: ArtifactRef,
        candidate_ref: ArtifactRef,
        lineage_key: str,
    ) -> ArtifactRef:
        dependency_key = f"data_snapshot:{snapshot_ref.artifact_id}"
        envelope = DecisionValidityEnvelope(
            decision_lineage_key=lineage_key,
            policy_fingerprint="candidate-ncm-sensitivity-v1",
            data_basis=DecisionBasisSection(
                dependencies=[
                    DecisionDependencyRef(
                        kind=DecisionDependencyKind.DATA_SNAPSHOT,
                        key=dependency_key,
                        artifact_id=str(snapshot_ref.artifact_id),
                    )
                ]
            ),
        )
        baseline = DecisionValidityEvaluation(
            decision_lineage_key=lineage_key,
            status=DecisionValidityStatus.ACTIVE,
            dependency_keys=[dependency_key],
        )
        packet_ref = reopened.put_json(
            {
                "schema_version": "3.4",
                "run_id": run_id,
                "candidate_simulation_result_ref": result_ref.model_dump(mode="json"),
                "observed_candidate_ref": candidate_ref.model_dump(mode="json"),
                "candidate_explanation": "NCM sensitivity remains candidate-only.",
                "decision_validity_envelope": envelope.model_dump(mode="json"),
                "decision_validity_baseline": baseline.model_dump(mode="json"),
            },
            PutOptions(
                kind="scientist.decision_packet",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.scientist.DecisionPacket", version="3.4"),
                inputs=[
                    input_ref_from_artifact_ref(snapshot_ref, role="input.data_snapshot_ref"),
                    input_ref_from_artifact_ref(
                        result_ref, role="input.candidate_simulation_result_ref"
                    ),
                    input_ref_from_artifact_ref(candidate_ref, role="input.observed_candidate_ref"),
                ],
            ),
            return_selected_profile=True,
        )
        service.register_decision_packet(
            packet_ref=str(packet_ref.artifact_id),
            envelope=envelope,
            baseline=baseline,
            selected_packet_ref=packet_ref,
        )
        return packet_ref

    lineage_key = "world-feedback-correction-candidate"
    old_consumer_ref = register_candidate(
        run_id="candidate-before-world-correction",
        snapshot_ref=previous.data_snapshot_ref,
        result_ref=previous_ref,
        candidate_ref=retained,
        lineage_key=lineage_key,
    )
    independent_ref = register_candidate(
        run_id="candidate-with-corrected-world-input",
        snapshot_ref=corrected.data_snapshot_ref,
        result_ref=corrected_ref,
        candidate_ref=independent,
        lineage_key="world-feedback-correction-independent",
    )
    from polisyos.core.contracts import (
        DecisionValidityEventRequest,
        WorldModelCorrectionRequest,
    )
    from polisyos.fabric.connectors.bindings.registry import BindingProfileRegistry
    from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry
    from polisyos.fabric.connectors.registry import ConnectorRegistry
    from polisyos.runtime.http.execution_policy import RuntimeExecutionPolicyResolver
    from polisyos.runtime.http.services.control import ControlPlaneService
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from polisyos.runtime.http.services.control_registry_providers import ControlRegistryProviders
    from polisyos.scientist.orchestration.llm.profiles.registry import ModelProfileRegistry

    class _NoOpRetrievalService:
        def list_promotion_candidates(self) -> list[object]:
            return []

    control_store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")

    def new_control(local_store: FileSystemCAS, database: ControlPlaneStore) -> ControlPlaneService:
        return ControlPlaneService(
            cas_root=tmp_path / "cas",
            core_runs_root=tmp_path / "runs",
            artifact_store=local_store,
            control_store=database,
            decision_validity_service=DecisionValidityService(local_store),
            retrieval_service=_NoOpRetrievalService(),
            policy_resolver=RuntimeExecutionPolicyResolver(
                default_profile="dev",
                worker_backend="external",
                state_store_backend="sqlite",
                sqlite_path=str(tmp_path / "control.sqlite3"),
                postgres_dsn=None,
            ),
            registry_providers=ControlRegistryProviders(
                connectors=ConnectorRegistry(),
                source_profiles=SourceProfileRegistry(),
                binding_profiles=BindingProfileRegistry(),
                model_profiles=ModelProfileRegistry(),
            ),
        )

    control = new_control(reopened, control_store)
    from polisyos.runtime.http.errors import RuntimeHTTPError

    with pytest.raises(RuntimeHTTPError) as wrong_packet:
        control.publish_decision_validity_event(
            DecisionValidityEventRequest(
                world_model_correction=WorldModelCorrectionRequest(
                    predecessor_packet_ref=independent_ref,
                    previous_world_ref=previous.record_ref,
                    corrected_world_ref=corrected.record_ref,
                )
            )
        )
    assert wrong_packet.value.code == "world_model_correction_decision_basis_unverified"
    assert control_store.list_outbox_events(state=None, limit=20) == []
    assert (
        service.read_current_projection(str(old_consumer_ref.artifact_id)).status
        is DecisionValidityStatus.ACTIVE
    )

    response = control.publish_decision_validity_event(
        DecisionValidityEventRequest(
            world_model_correction=WorldModelCorrectionRequest(
                predecessor_packet_ref=old_consumer_ref,
                previous_world_ref=previous.record_ref,
                corrected_world_ref=corrected.record_ref,
            )
        )
    )
    assert response.affected_packets == [str(old_consumer_ref.artifact_id)]
    assert response.affected_statuses == {DecisionValidityStatus.STALE.value: 1}
    latest = DecisionValidityService(FileSystemCAS(reopened.root).for_tenant(tenant, cell))
    assert (
        latest.read_current_projection(str(old_consumer_ref.artifact_id)).status
        is DecisionValidityStatus.STALE
    )
    assert (
        latest.read_current_projection(str(independent_ref.artifact_id)).status
        is DecisionValidityStatus.ACTIVE
    )
    outbox_events = control_store.list_outbox_events(state=None, limit=20)
    published = [row for row in outbox_events if row.event_key == response.dedupe_key]
    assert len(published) == 1
    assert published[0].topic == "control.decision_validity.event_published"
    assert published[0].payload["event_id"] == response.event_id
    assert published[0].payload["dedupe_key"] == response.dedupe_key
    assert published[0].payload["affected_packets"] == [str(old_consumer_ref.artifact_id)]

    # The correction worker sees only the retained packet and event identities.
    # It must restore the selected scenario without a caller-supplied value.
    actual_event = published[0].payload["event_id"]
    worker = FileSystemCAS(reopened.root).for_tenant(tenant, cell)
    for packet, identifier in (
        (old_consumer_ref, "unknown-event"),
        (independent_ref, actual_event),
    ):
        with pytest.raises(ValueError):
            prepare_observed_candidate_recalculation(
                worker, predecessor_packet_ref=packet, event_id=identifier
            )
    with pytest.raises(ValueError, match="observed_candidate_delivery_mismatch"):
        control.process_observed_candidate_correction(
            predecessor_packet_ref=independent_ref, delivery_id=published[0].event_id
        )
    # A read failure before admission is safe to retry. An interrupted write
    # after execution is not. Both use the same persisted source delivery.
    from polisyos.runtime.quality import world_feedback

    def unavailable_world(*args: object, **kwargs: object) -> None:
        raise OSError("fixture_world_temporarily_unavailable")

    with monkeypatch.context() as faults:
        faults.setattr(world_feedback, "load_world_model_record", unavailable_world)
        with pytest.raises(OSError, match="fixture_world_temporarily_unavailable"):
            control.process_observed_candidate_correction(
                predecessor_packet_ref=old_consumer_ref, delivery_id=published[0].event_id
            )
    if interrupt_completion:
        uncommitted = []

        def lose_completion(**kwargs: object) -> None:
            uncommitted.append(ArtifactRef.model_validate_json(str(kwargs["result_ref_json"])))
            raise OSError("fixture_completion_interrupted")

        with monkeypatch.context() as faults:
            faults.setattr(
                control_store, "complete_runtime_operation_intent_with_outbox", lose_completion
            )
            with pytest.raises(OSError, match="fixture_completion_interrupted"):
                control.process_observed_candidate_correction(
                    predecessor_packet_ref=old_consumer_ref, delivery_id=published[0].event_id
                )
        assert len(uncommitted) == 1 and worker.verify(uncommitted[0]).ok
        interrupted = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
        resumed = new_control(FileSystemCAS(worker.root).for_tenant(tenant, cell), interrupted)
        with pytest.raises(ValueError, match="observed_candidate_delivery_recovery_required"):
            resumed.process_observed_candidate_correction(
                predecessor_packet_ref=old_consumer_ref, delivery_id=published[0].event_id
            )
        assert not any(
            item.topic == "control.observed_candidate.compared"
            for item in interrupted.list_outbox_events(state=None, limit=20)
        )
        return

    report_ref = control.process_observed_candidate_correction(
        predecessor_packet_ref=old_consumer_ref, delivery_id=published[0].event_id
    )
    # Reopen the control database and CAS after a lost reply. A new execution
    # would mint distinct physical work identifiers and a different comparison.
    recovery_store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite3")
    recovery = new_control(FileSystemCAS(worker.root).for_tenant(tenant, cell), recovery_store)
    assert (
        recovery.process_observed_candidate_correction(
            predecessor_packet_ref=old_consumer_ref, delivery_id=published[0].event_id
        )
        == report_ref
    )
    completions = [
        row
        for row in recovery_store.list_outbox_events(state=None, limit=20)
        if row.topic == "control.observed_candidate.compared"
    ]
    assert len(completions) == 1
    assert completions[0].payload["comparison_ref"] == report_ref.model_dump(mode="json")
    assert completions[0].payload["delivery_id"] == published[0].event_id
    assert completions[0].payload["purpose"] == "candidate_comparison_only"
    with pytest.raises(ValueError, match="observed_candidate_delivery_mismatch"):
        recovery.process_observed_candidate_correction(
            predecessor_packet_ref=old_consumer_ref, delivery_id=completions[0].event_id
        )
    review = read_observed_candidate_comparison(
        FileSystemCAS(worker.root).for_tenant(tenant, cell),
        report_ref,
        predecessor_packet_ref=old_consumer_ref,
        event_id=actual_event,
    )
    assert review.comparison.purpose == "candidate_comparison_only"
    assert review.comparison.target_applicability == "not_established"
    assert review.comparison.previous_result_ref == previous_ref
    assert review.previous.trajectories == previous_result.trajectories
    for actual, expected in zip(
        review.corrected.trajectories, corrected_result.trajectories, strict=True
    ):
        # Independent physical executions must agree numerically, while keeping
        # their own work records (including the identities of reused work).
        actual_ids = actual.diagnostics["physical_work_event_ids"]
        expected_ids = expected.diagnostics["physical_work_event_ids"]
        assert actual_ids and len(actual_ids) == len(expected_ids)
        assert set(actual_ids).isdisjoint(expected_ids)
        assert actual == expected.model_copy(
            update={"diagnostics": {**expected.diagnostics, "physical_work_event_ids": actual_ids}}
        )
    assert review.comparison.corrected_result_ref != corrected_ref
    assert (
        review.corrected.trajectory_for("individual", ("income_subsidy",))
        .points[0]
        .outcomes["firm_survival"]
        == corrected_outcome
        != previous_outcome
    )
    assert (
        latest.read_current_projection(str(old_consumer_ref.artifact_id)).status
        is DecisionValidityStatus.STALE
    )
    assert (
        latest.read_current_projection(str(independent_ref.artifact_id)).status
        is DecisionValidityStatus.ACTIVE
    )
    with pytest.raises(ValueError, match="comparison_binding_mismatch"):
        read_observed_candidate_comparison(
            worker, report_ref, predecessor_packet_ref=independent_ref, event_id=actual_event
        )
    report_manifest = worker.get_manifest(report_ref)
    missing_edge = worker.put_json(
        review.comparison.model_dump(mode="json"),
        PutOptions(
            kind=report_manifest.kind,
            media_type=report_manifest.media_type,
            producer=report_manifest.producer,
            schema=report_manifest.artifact_schema,
            inputs=[edge for edge in report_manifest.inputs if edge.role != "corrected_world"],
            tenant_context=report_manifest.tenant_context,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=True),
        return_selected_profile=True,
    )
    assert missing_edge.artifact_id == report_ref.artifact_id
    assert missing_edge.manifest_profile_sha256 != report_ref.manifest_profile_sha256
    with pytest.raises(ValueError, match="comparison_binding_mismatch"):
        read_observed_candidate_comparison(
            worker, missing_edge, predecessor_packet_ref=old_consumer_ref, event_id=actual_event
        )
    with pytest.raises(ValueError, match="owner_scope_required"):
        prepare_observed_candidate_recalculation(
            FileSystemCAS(worker.root),
            predecessor_packet_ref=old_consumer_ref,
            event_id=actual_event,
        )

    # Arrival order is not a resolution rule for sibling corrections.
    competing = _write_observed_correction(
        tmp_path / "corrected-world",
        store,
        snapshot_id="ncm-correction-competing",
        valid_at=valid_at,
        recorded_at=now - timedelta(minutes=1),
        revenue_share="0.150000000620",
        predecessor=previous.record_ref,
        select_foundry_input_profiles=True,
    )
    conflict = control.publish_decision_validity_event(
        DecisionValidityEventRequest(
            world_model_correction=WorldModelCorrectionRequest(
                predecessor_packet_ref=old_consumer_ref,
                previous_world_ref=previous.record_ref,
                corrected_world_ref=competing.record_ref,
            )
        )
    )
    assert conflict.event_id != actual_event
    fresh_worker = FileSystemCAS(worker.root).for_tenant(tenant, cell)
    with pytest.raises(ValueError, match="world_model_correction_event_ambiguous"):
        read_observed_candidate_comparison(
            fresh_worker, report_ref, predecessor_packet_ref=old_consumer_ref, event_id=actual_event
        )
    for event in (actual_event, conflict.event_id):
        with pytest.raises(ValueError, match="world_model_correction_event_ambiguous"):
            prepare_observed_candidate_recalculation(
                fresh_worker, predecessor_packet_ref=old_consumer_ref, event_id=event
            )
    with pytest.raises(ValueError, match="world_model_correction_event_ambiguous"):
        recovery.process_observed_candidate_correction(
            predecessor_packet_ref=old_consumer_ref, delivery_id=published[0].event_id
        )
