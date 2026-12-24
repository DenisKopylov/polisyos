"""Read back calibration and causal candidates through their native owners."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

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
    HorizonSpec,
    JointSimulationHorizonController,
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
