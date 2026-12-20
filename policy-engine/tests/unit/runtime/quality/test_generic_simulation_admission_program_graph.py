"""Owner-selected generic ProgramGraph plans retain exact compiler lineage."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from polisyos.core import artifacts, canon
from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, ensure_ir_artifact_store
from polisyos.core.compiler.report import CompileReport, put_compile_report
from polisyos.core.contracts.foundry import (
    CompileRequest,
    ExecPlan,
    LoweredIR,
    LoweredIRRef,
    ProgramGraph,
    ProgramGraphRef,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.contracts.fidelity import FidelityLevel
from polisyos.foundry.methods.catalog.mechanism.runtime import TaxSubsidyMechanismMethod
from polisyos.foundry.methods.selection.registry import registry_scope
from polisyos.ir.analytics.interventions import QueryTarget, identification_plan_for_intervention
from polisyos.ir.governance.policy_spec import InterventionSpec
from polisyos.ir.trinity import (
    TrinityBundle,
    load_trinity_bundle_artifact,
    persist_trinity_bundle_artifact,
)
from polisyos.pdc import gy_content_hash, world_model_record_content_hash
from polisyos.runtime.quality.candidate_simulation import CandidateSimulationContextInputs
from polisyos.runtime.quality.design_problem import (
    AuthorityProfile,
    CandidateLever,
    CandidateLeverSpace,
    DesignObjective,
    DesignProblem,
    DesignStakeholder,
    EvidenceAcquisitionNeeds,
    JurisdictionTimeSemantics,
    NLProvenance,
    OutcomeOfInterest,
)
from polisyos.runtime.quality.generic_simulation_admission import (
    GenericCycleN5ProgramGraphRequestProfileV4,
    GenericCycleSimulationAdmissionOwner,
    GenericCycleSimulationN5RequestBindingV2,
    GenericCycleSimulationProfileV1,
)
from polisyos.runtime.quality.intervention_atom_binding import (
    InterventionAtomBinding,
    build_intervention_atom_binding,
)
from polisyos.runtime.quality.joint_simulation_horizon import (
    HorizonSpec,
    JointSimulationHorizonController,
    JointSimulationRequest,
)
from polisyos.runtime.quality.substrate_registry import persist_substrate_registry
from polisyos.runtime.quality.world_model_record import (
    WorldModelRecord,
    build_world_model_record,
    load_world_model_record,
    persist_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.orchestration.engine import BudgetInvocationQuotaPolicy
from tests._helpers import world_model_record as world_fixture
from tests.unit.runtime.quality.test_intervention_atom_binding import (
    _bundle,
    _context,
    _intervention,
    _linked,
    _node,
)

_OUTCOME = "government.balance"
_VARIABLES = {"agents.income": "agents.income"}


@dataclass(frozen=True)
class _CompiledSelection:
    store: FileSystemCAS
    world: WorldModelRecord
    profile: GenericCycleSimulationProfileV1
    atom: InterventionAtomBinding
    report: CompileReport
    trinity: TrinityBundle


def _with_hash(profile: GenericCycleSimulationProfileV1) -> GenericCycleSimulationProfileV1:
    body = profile.model_dump(mode="json", exclude={"content_hash"})
    return GenericCycleSimulationProfileV1.model_validate(
        {**body, "content_hash": gy_content_hash(body)}
    )


def _linkage_problem() -> DesignProblem:
    return DesignProblem(
        design_problem_id="selected_program_graph_linkage",
        problem_statement="Exercise selected registry reopening for a candidate-only N4 link.",
        domain="generic_policy",
        nl_provenance=NLProvenance(
            raw_request="Use a selected policy graph.",
            source_surface="test.generic_program_graph_profile",
        ),
        authority_profile=AuthorityProfile(
            requester_authority="research",
            requested_authority_level="research",
            mandate="candidate-only fixture",
        ),
        jurisdiction_time=JurisdictionTimeSemantics(
            region="UA",
            valid_time="2026",
            as_of="2026-06-29",
            policy_time="2026",
            data_time="2026",
        ),
        objectives=[
            DesignObjective(
                objective_id="improve_outcome",
                description="Exercise selected graph linkage.",
                metric_id="outcome",
            )
        ],
        stakeholders=[DesignStakeholder(stakeholder_id="citizens", name="Citizens")],
        outcome_of_interest=OutcomeOfInterest(
            target_variable="outcome",
            metric_id="outcome",
            estimand="candidate linkage fixture",
        ),
        candidate_lever_space=CandidateLeverSpace(
            allowed_operator_kinds=["tax_subsidy"],
            candidate_levers=[
                CandidateLever(
                    lever_id="income_support",
                    operator_kind="tax_subsidy",
                    instrument="income",
                    target_slot="income",
                )
            ],
        ),
        evidence_acquisition_needs=EvidenceAcquisitionNeeds(),
    )


def _n4_atom(
    trinity: TrinityBundle,
    world: WorldModelRecord,
    intervention: InterventionSpec,
    *,
    context: Any | None = None,
    provenance_refs: tuple[str, ...] = (),
) -> InterventionAtomBinding:
    causal = _node()
    return build_intervention_atom_binding(
        problem_frame_ref=gy_content_hash(trinity.problem_frame.model_dump(mode="json")),
        policy_spec_ref=gy_content_hash(trinity.policy_spec.model_dump(mode="json")),
        intervention=intervention,
        linked_intervention=_linked(intervention),
        causal_intervention=causal,
        query_target=QueryTarget(outcome_variables=(_OUTCOME,)),
        identification_plan=identification_plan_for_intervention(causal),
        causal_context=context or _context(intervention),
        world_model_record_ref=world.world_model_record_id,
        producer_ref="tests.generic_program_graph_profile",
        provenance_refs=provenance_refs,
        operator_proof_type_map={intervention.kind: "node"},
    )


@pytest.fixture
def compiled_selection(tmp_path: Path) -> _CompiledSelection:
    """Build real compiler artifacts and the WMR that selects their graph."""
    store = FileSystemCAS(tmp_path / "cas")
    world_fixture._write_fabric_world_snapshot(tmp_path)
    snapshot_ref = world_fixture._data_snapshot_ref(store)
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    model = world_fixture._model_spec(snapshot_ref, registry.bundle_ref)
    intervention = _intervention()
    trinity = _bundle(intervention).model_copy(update={"model_spec": model})
    trinity_ref = ArtifactRef.model_validate(
        persist_trinity_bundle_artifact(ensure_ir_artifact_store(store), trinity).model_dump(
            mode="python"
        )
    )
    compiled = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=trinity_ref,
            registry_bundle_ref=registry.bundle_ref,
            return_selected_profile=True,
        ),
    )
    assert compiled.ok
    report = CompileReport.model_validate(
        artifacts.load_core_json_artifact(store, compiled.compile_report_ref)
    )
    assert report.program_graph_ref is not None
    substrate = world_fixture._substrate_registry()
    substrate_ref = persist_substrate_registry(store, substrate)
    built = build_world_model_record(
        store,
        fabric_world_ref=world_fixture._fabric_ref(tmp_path),
        data_forge_snapshot_binding_path=world_fixture._write_data_forge_binding(tmp_path),
        data_snapshot_ref=snapshot_ref,
        model_spec=model,
        skg_causal_prior_ref=world_fixture._skg_ref(tmp_path),
        substrate_registry=substrate,
        substrate_registry_artifact_ref=substrate_ref,
        registry_bundle_artifact_ref=registry.bundle_ref,
        region_or_jurisdiction="UA-30",
        population_scope="wartime_msme",
        policy_domain="fiscal_credit",
        valid_time_scope="2026-05-24/2026-12-31",
        tx_time_scope="2026-05-24T12:00:00+00:00",
        resolution="firm_month",
        branch_mode=world_fixture.BranchMode.OBSERVED,
        policy_slot_ids=("agents.income", _OUTCOME),
        producer_ref="test.generic_program_graph_profile",
        program_graph_refs=(str(report.program_graph_ref.artifact_id),),
        program_graph_view_refs=(report.program_graph_ref,),
        return_selected_profile=True,
    )
    n5 = GenericCycleN5ProgramGraphRequestProfileV4(
        budget_ref="budget://test/selected-graph",
        horizon=HorizonSpec(start=0, end=0, step=1),
        baseline_state={_OUTCOME: 0.0},
        compile_report_ref=ArtifactRef.model_validate(
            compiled.compile_report_ref.model_dump(mode="python")
        ),
        invocation_quota_policy=BudgetInvocationQuotaPolicy(
            allocation_id="test-selected-graph", total_units=2, protected_units=0
        ),
    )
    profile = _with_hash(
        GenericCycleSimulationProfileV1.model_construct(
            profile_id="test-selected-graph",
            profile_selection_ref=gy_content_hash({"test": "selected-graph"}),
            world_model_record_ref=built.record_ref,
            substrate_registry_ref=substrate_ref,
            context_inputs=CandidateSimulationContextInputs(
                substrate_registry=substrate,
                selected_registry_entry_hashes=tuple(
                    entry.entry_content_hash for entry in substrate.entries
                ),
                world_model_record=built.record,
            ),
            n5=n5,
            limitations=(
                "controlled_inputs_only",
                "currentness_not_established",
                "n5_simulation_not_world_evidence",
                "n9_not_admitted",
                "s8_blocked",
                "source_truth_not_established",
            ),
        )
    )
    selected_trinity = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), trinity_ref)
    atom = _n4_atom(selected_trinity, built.record, selected_trinity.policy_spec.interventions[0])
    return _CompiledSelection(store, built.record, profile, atom, report, selected_trinity)


def test_program_graph_basis_includes_lowered_ir_composition_rule(
    compiled_selection: _CompiledSelection,
) -> None:
    """Bind ordered composition into the exact numerical program basis."""
    case = compiled_selection
    assert case.report.program_graph_ref is not None
    assert case.report.lowered_ir_ref is not None
    assert case.report.exec_plan_ref is not None
    graph = ProgramGraph.model_validate(
        artifacts.load_core_json_artifact(case.store, case.report.program_graph_ref)
    )
    lowered_ir = LoweredIR.model_validate(
        artifacts.load_core_json_artifact(case.store, case.report.lowered_ir_ref)
    ).model_copy(update={"composition_rule": "priority_and_preconditions.v1"})
    exec_plan = ExecPlan.model_validate(
        artifacts.load_core_json_artifact(case.store, case.report.exec_plan_ref)
    )
    parameter_payloads = {
        node.node_id: artifacts.load_core_json_artifact(case.store, node.params_ref)
        for node in graph.nodes
        if node.params_ref is not None
    }

    from polisyos.runtime.quality.acquisition_evaluation import (
        _generic_program_graph_numerical_values,
    )

    projected = _generic_program_graph_numerical_values(
        graph, exec_plan, lowered_ir, parameter_payloads
    )
    assert projected["lowered_ir"]["composition_rule"] == "priority_and_preconditions.v1"


def test_selected_compilation_survives_typed_request_replay(
    compiled_selection: _CompiledSelection,
) -> None:
    case = compiled_selection
    owner = GenericCycleSimulationAdmissionOwner(profiles=(case.profile,), store=case.store)
    options = owner._profile_write_options(
        profile=case.profile, job_id="job", run_id="run", tenant_id="tenant", cell_id="cell"
    )
    n5 = case.profile.n5
    assert isinstance(n5, GenericCycleN5ProgramGraphRequestProfileV4)
    assert options.inputs[-1] == artifacts.input_ref_from_artifact_ref(
        n5.compile_report_ref, role="selected_program_compile_report"
    )
    assert "selected_ncm_ref" not in case.profile.model_dump(mode="json")
    assert all(edge.role != "selected_ncm" for edge in options.inputs)
    profile_ref = case.store.put_json(
        case.profile.model_dump(mode="json"),
        options,
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    fresh_owner = GenericCycleSimulationAdmissionOwner(
        profiles=(case.profile,), store=FileSystemCAS(case.store.root)
    )
    reopened = fresh_owner.resolve_profile(
        profile_ref,
        expected_profile=case.profile,
        job_id="job",
        run_id="run",
        tenant_id="tenant",
        cell_id="cell",
    )
    (plan,) = fresh_owner.build_engine_plans(
        profile=reopened,
        world_record=case.world,
        outcome=_OUTCOME,
        variable_map=_VARIABLES,
        atoms=(case.atom,),
    )
    assert plan.engine_kind == "program_graph"
    assert plan.program_compilation_ref == n5.compile_report_ref
    assert plan.program_graph_ref == case.report.program_graph_ref
    assert plan.exec_plan_ref == case.report.exec_plan_ref
    assert plan.variable_map == {
        item.slot_id: item.state_path for item in case.world.policy_slot_map
    }
    request = JointSimulationRequest(
        world_model_record_ref=case.world.world_model_record_id,
        world_model_record=case.world,
        intervention_atoms=(case.atom,),
        selected_outcomes=(_OUTCOME,),
        horizon=n5.horizon,
        engine_plan=(plan,),
        baseline_state=n5.baseline_state,
        budget_ref=n5.budget_ref,
    )
    binding = GenericCycleSimulationN5RequestBindingV2.from_request(request)
    replay = GenericCycleSimulationN5RequestBindingV2.model_validate(
        binding.model_dump(mode="python")
    )
    assert replay.request.engine_plan[0].program_compilation_ref == n5.compile_report_ref
    assert replay.request_content_hash == binding.request_content_hash

    from polisyos.runtime.quality.generation_cycle import JointSimulationPort

    controller = JointSimulationHorizonController()
    port = JointSimulationPort(controller=controller, artifact_store=FileSystemCAS(case.store.root))
    bound_request, consumptions, failures = port._request_with_bound_program_state(request)
    assert not failures
    assert consumptions[0].program_graph_ref == str(case.report.program_graph_ref.artifact_id)
    result = controller.run(bound_request)
    controller.validate_selected_result(request=bound_request, result=result)
    assert result.receipt.engine_kind == "program_graph"
    assert {trajectory.run_level for trajectory in result.trajectories} == {"individual", "joint"}
    for trajectory in result.trajectories:
        # The compiled 20% subsidy transfers part of the actual two opening incomes.
        assert trajectory.points[-1].outcomes[_OUTCOME] == pytest.approx(-0.20 * (1200 + 1800))


def test_selected_graph_reopens_saved_fidelity_after_registry_growth(
    compiled_selection: _CompiledSelection,
) -> None:
    """The fresh Runtime admission follows the compiled executable after growth."""

    class NewTaxSubsidyVersion(TaxSubsidyMechanismMethod):
        signature = replace(TaxSubsidyMechanismMethod.signature, version="2.0.0")
        supported_runtime_fidelities = (FidelityLevel.HARD_DISCRETE,)
        hybrid_default_runtime_fidelity = FidelityLevel.HARD_DISCRETE

    case = compiled_selection
    with registry_scope() as registry:
        registry.register(NewTaxSubsidyVersion)
        owner = GenericCycleSimulationAdmissionOwner(
            profiles=(case.profile,), store=FileSystemCAS(case.store.root)
        )
        (plan,) = owner.build_engine_plans(
            profile=case.profile,
            world_record=case.world,
            outcome=_OUTCOME,
            variable_map=_VARIABLES,
            atoms=(case.atom,),
        )
    assert plan.program_graph_ref == case.report.program_graph_ref
    assert plan.exec_plan_ref == case.report.exec_plan_ref


def test_selected_program_graph_linkage_returns_exact_reopened_registry(
    compiled_selection: _CompiledSelection,
) -> None:
    case = compiled_selection
    owner = GenericCycleSimulationAdmissionOwner(profiles=(case.profile,), store=case.store)
    problem = _linkage_problem()
    context = owner.context_for_profile(case.profile, problem)
    profile_ref = case.store.put_json(
        case.profile.model_dump(mode="json"),
        owner._profile_write_options(
            profile=case.profile,
            job_id="job",
            run_id="run",
            tenant_id="tenant",
            cell_id="cell",
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    linkage = owner._load_selected_program_graph_linkage(
        profile_ref=profile_ref,
        profile=case.profile,
        context=context,
        problem=problem,
    )

    assert linkage.profile_ref == profile_ref
    assert linkage.profile == case.profile
    assert linkage.context == context
    assert linkage.compile_report_ref == case.profile.n5.compile_report_ref
    assert linkage.registry_bundle_ref == case.report.registry_bundle_ref
    assert linkage.program_graph_ref == case.report.program_graph_ref
    assert linkage.exec_plan_ref == case.report.exec_plan_ref
    assert linkage.trinity_ref == case.report.policy_ref
    assert linkage.lowered_ir_ref == case.report.lowered_ir_ref
    assert linkage.registry_bundle_content.bundle_ref == linkage.registry_bundle_ref
    assert linkage.intervention_registry.mechanisms == (
        linkage.registry_bundle_content.mechanism_registry
    )
    assert linkage.intervention_registry.slots == linkage.registry_bundle_content.slot_registry
    assert linkage.currentness_status == "not_established"
    assert linkage.authority_purpose == "cycle_input_candidate_only"


@pytest.mark.parametrize(
    ("ref_field", "role", "error"),
    [
        ("program_graph_ref", "program_graph", "generic_cycle_program_graph_wmr_view_mismatch"),
        ("lowered_ir_ref", "lowered_ir", "generic_cycle_program_graph_lowered_ir_mismatch"),
    ],
)
def test_same_compiler_bytes_in_an_unselected_view_fail_exact_join(
    compiled_selection: _CompiledSelection,
    ref_field: str,
    role: str,
    error: str,
) -> None:
    case = compiled_selection
    selected_ref = getattr(case.report, ref_field)
    assert isinstance(selected_ref, ArtifactRef)
    selected_manifest = case.store.get_manifest(selected_ref)
    sibling_ref = case.store.put_bytes(
        case.store.get_bytes(selected_ref),
        artifacts.PutOptions(
            kind=selected_ref.kind,
            media_type=selected_ref.media_type,
            schema=selected_manifest.artifact_schema,
            canon=selected_manifest.canon,
            inputs=selected_manifest.inputs,
            warnings=[
                artifacts.WarningRecord(code="test.sibling_compiler_artifact", msg="Distinct view")
            ],
        ),
        return_selected_profile=True,
    )
    assert sibling_ref.artifact_id == selected_ref.artifact_id
    assert sibling_ref.manifest_profile_sha256 != selected_ref.manifest_profile_sha256
    n5 = case.profile.n5
    assert isinstance(n5, GenericCycleN5ProgramGraphRequestProfileV4)
    report_manifest = case.store.get_manifest(n5.compile_report_ref)
    sibling_report_ref = put_compile_report(
        case.store,
        case.report.model_copy(update={ref_field: sibling_ref}),
        inputs=[
            artifacts.input_ref_from_artifact_ref(sibling_ref, role=role)
            if edge.role == role
            else edge
            for edge in report_manifest.inputs
        ],
        return_selected_profile=True,
    )
    profile = _with_hash(
        case.profile.model_copy(
            update={"n5": n5.model_copy(update={"compile_report_ref": sibling_report_ref})}
        )
    )
    owner = GenericCycleSimulationAdmissionOwner(profiles=(profile,), store=case.store)
    assert world_model_artifact_views(case.world).program_graph_refs == (
        case.report.program_graph_ref,
    )
    with pytest.raises(ValueError, match=error):
        owner.build_engine_plans(
            profile=profile,
            world_record=case.world,
            outcome=_OUTCOME,
            variable_map=_VARIABLES,
            atoms=(case.atom,),
        )


def test_a_different_n4_intervention_cannot_label_the_compiled_action(
    compiled_selection: _CompiledSelection,
) -> None:
    case = compiled_selection
    owner = GenericCycleSimulationAdmissionOwner(profiles=(case.profile,), store=case.store)
    changed_intervention = case.trinity.policy_spec.interventions[0].model_copy(
        update={"params": {"rate": "0.25"}}
    )
    changed = _n4_atom(case.trinity, case.world, changed_intervention)
    with pytest.raises(ValueError, match="generic_cycle_program_graph_n4_intervention_mismatch"):
        owner.build_engine_plans(
            profile=case.profile,
            world_record=case.world,
            outcome=_OUTCOME,
            variable_map=_VARIABLES,
            atoms=(changed,),
        )


def test_grounding_provenance_notes_do_not_change_selected_action_identity(
    compiled_selection: _CompiledSelection,
) -> None:
    case = compiled_selection
    owner = GenericCycleSimulationAdmissionOwner(profiles=(case.profile,), store=case.store)
    assert owner.build_engine_plans(
        profile=case.profile,
        world_record=case.world,
        outcome=_OUTCOME,
        variable_map=_VARIABLES,
        atoms=(case.atom,),
    )
    compiled = case.trinity.policy_spec.interventions[0]
    cg1_hash = gy_content_hash({"test": "cg1"})
    cg2_hash = gy_content_hash({"test": "cg2"})
    cg1_id = "cg1_cert_test"
    cg2_id = "cg2_cert_test"
    atom_id = "cg0_atom_test"
    grounding_notes = [
        f"cg1_certificate:{cg1_id}",
        f"cg1_hash:{cg1_hash}",
        f"cg2_certificate:{cg2_id}",
        f"cg2_hash:{cg2_hash}",
        f"identified_atom:{atom_id}",
    ]
    intervention = compiled.model_copy(update={"notes": [*compiled.notes, *grounding_notes]})
    context = _context(intervention).model_copy(
        update={
            "assumptions": (
                "llm_candidate_shadow_only",
                "target_selector_content_bound",
                f"grounding_relation_certificate_id:{cg1_id}",
                f"grounding_relation_content_hash:{cg1_hash}",
                f"grounding_decision_certificate_id:{cg2_id}",
                f"grounding_decision_content_hash:{cg2_hash}",
                f"identified_cg0_atom:{atom_id}",
            )
        }
    )
    refs = (cg1_hash, cg2_hash)
    accepted = _n4_atom(
        case.trinity, case.world, intervention, context=context, provenance_refs=refs
    )
    assert owner.build_engine_plans(
        profile=case.profile,
        world_record=case.world,
        outcome=_OUTCOME,
        variable_map=_VARIABLES,
        atoms=(accepted,),
    )

    changed_params = intervention.model_copy(update={"params": {"rate": "0.25"}})
    changed_action = _n4_atom(
        case.trinity, case.world, changed_params, context=context, provenance_refs=refs
    )
    with pytest.raises(ValueError, match="generic_cycle_program_graph_n4_intervention_mismatch"):
        owner.build_engine_plans(
            profile=case.profile,
            world_record=case.world,
            outcome=_OUTCOME,
            variable_map=_VARIABLES,
            atoms=(changed_action,),
        )

    extra_notes = intervention.model_copy(
        update={"notes": [*intervention.notes, "execution_override:rate=0.25"]}
    )
    arbitrary_metadata = _n4_atom(
        case.trinity, case.world, extra_notes, context=context, provenance_refs=refs
    )
    with pytest.raises(ValueError, match="generic_cycle_program_graph_n4_intervention_mismatch"):
        owner.build_engine_plans(
            profile=case.profile,
            world_record=case.world,
            outcome=_OUTCOME,
            variable_map=_VARIABLES,
            atoms=(arbitrary_metadata,),
        )

    malformed_hash = f"sha256:{'z' * 64}"
    malformed_intervention = intervention.model_copy(
        update={"notes": [note.replace(cg1_hash, malformed_hash) for note in intervention.notes]}
    )
    malformed_context = context.model_copy(
        update={
            "assumptions": tuple(
                assumption.replace(cg1_hash, malformed_hash) for assumption in context.assumptions
            )
        }
    )
    malformed_provenance = _n4_atom(
        case.trinity,
        case.world,
        malformed_intervention,
        context=malformed_context,
        provenance_refs=(malformed_hash, cg2_hash),
    )
    with pytest.raises(ValueError, match="generic_cycle_program_graph_n4_intervention_mismatch"):
        owner.build_engine_plans(
            profile=case.profile,
            world_record=case.world,
            outcome=_OUTCOME,
            variable_map=_VARIABLES,
            atoms=(malformed_provenance,),
        )


def _put_changed_compiler_body(
    store: FileSystemCAS,
    ref: ArtifactRef,
    body: Mapping[str, Any],
    changed_inputs: Mapping[str, ArtifactRef],
) -> ArtifactRef:
    manifest = store.get_manifest(ref)
    assert changed_inputs.keys() <= {edge.role for edge in manifest.inputs}
    return store.put_json(
        body,
        artifacts.PutOptions(
            kind=ref.kind,
            media_type=ref.media_type,
            schema=manifest.artifact_schema,
            inputs=[
                artifacts.input_ref_from_artifact_ref(changed_inputs[edge.role], role=edge.role)
                if edge.role in changed_inputs
                else edge
                for edge in manifest.inputs
            ],
        ),
        return_selected_profile=True,
    )


def _select_graph_in_world(
    world: WorldModelRecord,
    ref: ArtifactRef,
) -> WorldModelRecord:
    views = world_model_artifact_views(world).model_copy(update={"program_graph_refs": (ref,)})
    simulation = world.simulation_model_ref.model_copy(
        update={"program_graph_refs": (str(ref.artifact_id),)}
    )
    draft = world.model_copy(update={"artifact_views": views, "simulation_model_ref": simulation})
    content_hash = world_model_record_content_hash(draft)
    return WorldModelRecord.model_validate(
        {
            **draft.model_dump(mode="json"),
            "content_hash": content_hash,
            "world_model_record_id": f"world_model_record_{content_hash.removeprefix('sha256:')[:16]}",
        }
    )


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        ("parameter", "n4_parameter_mismatch"),
        ("binding_removal", "n4_lowering_mismatch"),
        ("fidelity", "n4_lowering_mismatch"),
    ],
)
def test_changed_lowering_cannot_enter_a_selected_graph(
    compiled_selection: _CompiledSelection, mutation: str, error: str
) -> None:
    case = compiled_selection
    store = case.store
    n5 = case.profile.n5
    assert isinstance(n5, GenericCycleN5ProgramGraphRequestProfileV4)
    graph_ref = case.report.program_graph_ref
    lowered_ir_ref = case.report.lowered_ir_ref
    plan_ref = case.report.exec_plan_ref
    assert graph_ref is not None and lowered_ir_ref is not None and plan_ref is not None
    graph = ProgramGraph.model_validate(artifacts.load_core_json_artifact(store, graph_ref))
    (apply,) = (node for node in graph.nodes if node.op and node.op.op_kind == "apply_mechanism")
    assert apply.params_ref is not None
    payload = artifacts.load_core_json_artifact(store, apply.params_ref)
    assert payload["params"] == {"rate": "0.20"}
    if mutation == "parameter":
        # This option exists in the mechanism runtime and was never part of this N4 atom.
        payload["params"]["debug_mode"] = True
    elif mutation == "binding_removal":
        del payload["executable_binding"]
    elif mutation == "fidelity":
        # Keep all saved projections consistent while changing the source model's mode.
        assert payload["selected_fidelity"] == "fluid"
        payload["selected_fidelity"] = "hard"
    changed_params_ref = _put_changed_compiler_body(store, apply.params_ref, payload, {})

    # Keep the selected chain internally coherent so the owner reaches the N4 join.
    lowered_ir = LoweredIR.model_validate(artifacts.load_core_json_artifact(store, lowered_ir_ref))
    (mechanism,) = lowered_ir.mechanisms
    changed_lowered_ir = lowered_ir.model_copy(
        update={
            "mechanisms": [
                mechanism.model_copy(
                    update={
                        "effective_params_ref": changed_params_ref,
                        "selected_fidelity": payload["selected_fidelity"],
                    }
                )
            ]
        }
    )
    changed_lowered_ref = _put_changed_compiler_body(
        store, lowered_ir_ref, changed_lowered_ir.model_dump(mode="json"), {}
    )
    assert apply.op is not None
    changed_op = apply.op.model_copy(
        update={"params": {**apply.op.params, "selected_fidelity": payload["selected_fidelity"]}}
    )
    changed_graph = graph.model_copy(
        update={
            "lowered_ir_ref": LoweredIRRef.model_validate(changed_lowered_ref.model_dump()),
            "nodes": [
                node.model_copy(update={"params_ref": changed_params_ref, "op": changed_op})
                if node == apply
                else node
                for node in graph.nodes
            ],
        }
    )
    changed_graph_ref = _put_changed_compiler_body(
        store,
        graph_ref,
        changed_graph.model_dump(mode="json"),
        {"lowered_ir": changed_lowered_ref, f"params:{apply.node_id}": changed_params_ref},
    )
    plan = ExecPlan.model_validate(artifacts.load_core_json_artifact(store, plan_ref))
    changed_plan = plan.model_copy(
        update={"program_ref": ProgramGraphRef.model_validate(changed_graph_ref.model_dump())}
    )
    changed_plan_ref = _put_changed_compiler_body(
        store, plan_ref, changed_plan.model_dump(mode="json"), {"program_graph": changed_graph_ref}
    )
    changed_report = case.report.model_copy(
        update={
            "lowered_ir_ref": changed_lowered_ref,
            "program_graph_ref": changed_graph_ref,
            "exec_plan_ref": changed_plan_ref,
        }
    )
    changed_report_ref = _put_changed_compiler_body(
        store,
        n5.compile_report_ref,
        changed_report.model_dump(mode="json"),
        {
            "lowered_ir": changed_lowered_ref,
            "program_graph": changed_graph_ref,
            "exec_plan": changed_plan_ref,
        },
    )
    changed_world = _select_graph_in_world(case.world, changed_graph_ref)
    changed_world_ref = persist_world_model_record(
        store, changed_world, return_selected_profile=True
    )
    world = load_world_model_record(store, changed_world_ref)
    profile = _with_hash(
        case.profile.model_copy(
            update={
                "world_model_record_ref": changed_world_ref,
                "context_inputs": case.profile.context_inputs.model_copy(
                    update={"world_model_record": world}
                ),
                "n5": n5.model_copy(update={"compile_report_ref": changed_report_ref}),
            }
        )
    )
    atom = _n4_atom(case.trinity, world, case.trinity.policy_spec.interventions[0])
    owner = GenericCycleSimulationAdmissionOwner(
        profiles=(profile,), store=FileSystemCAS(store.root)
    )
    with pytest.raises(ValueError, match=f"generic_cycle_program_graph_{error}"):
        owner.build_engine_plans(
            profile=profile,
            world_record=world,
            outcome=_OUTCOME,
            variable_map=_VARIABLES,
            atoms=(atom,),
        )
