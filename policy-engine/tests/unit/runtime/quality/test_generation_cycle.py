from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from uuid import uuid4

import pytest

import polisyos.runtime.quality.acquisition_planner as acquisition_planner_module
import polisyos.runtime.quality.generation_cycle as generation_cycle_module
import polisyos.runtime.quality.promotion_sequence as promotion_sequence_module
from polisyos.core import canon
from polisyos.core import contracts as core_contracts
from polisyos.core.artifacts import ArtifactRef, ArtifactStore, ArtifactWriteOptions, FileSystemCAS
from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.contracts.value_outer_set import DataTrust, ValueOuterSet
from polisyos.data_requirement import (
    CapabilityRequirementResolution,
    DataQualityMinimums,
    DataRequirementScope,
    DataRequirementSpec,
)
from polisyos.ir.kernel.time_semantics import TimeSemantics
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality import confidence_ledger as confidence_ledger_module
from polisyos.runtime.quality import cycle_substrate as cycle_substrate_module
from polisyos.runtime.quality import epoch_validity_cascade as epoch_cascade_module
from polisyos.runtime.quality.acquisition_planner import (
    AcquisitionCaptureProvenance,
    AcquisitionOwnerArtifact,
    AcquisitionWorldSnapshot,
    RecordedAcquisitionOwnerGateway,
    l1_variable_availability_requirement_gap,
    value_input_world_knowledge_requirement_gap,
)
from polisyos.runtime.quality.chronology_qualification import (
    NativeChronologyAuthorityAdapter,
    QualificationConsumer,
)
from polisyos.runtime.quality.confidence_ledger import (
    LoadedDeploymentIdentityObservation,
)
from polisyos.runtime.quality.cycle_substrate import (
    CandidateLeverEvidence,
    CycleSubstrateContext,
    build_cycle_substrate_context,
    cycle_substrate_context_binding_hash,
    resolve_cycle_substrate_world_identity,
)
from polisyos.runtime.quality.data_state_substrate import L1VariableAvailability
from polisyos.runtime.quality.design_problem import (
    DesignProblem,
    DesignStakeholder,
    JurisdictionTimeSemantics,
    OutcomeOfInterest,
)
from polisyos.runtime.quality.generation_cycle import (
    AcquisitionOverlayReentryReceipt,
    CandidateGroundingObservation,
    CandidateSummary,
    GenerationCycleController,
    GenerationCycleError,
    GenerationCycleRun,
    JointSimulationPort,
    N4GenerationPort,
    PendingN8ValuePort,
    PolicyGroundingPort,
    PromotionPortObservation,
    RealValueOwnerGateway,
    SimulationPortObservation,
    StrangleReceipt,
    ValueCalibrationReceipt,
    ValueGateReceipt,
    ValuePortObservation,
    ValueTransportReceipt,
    _apply_promotion_to_summaries,
    _build_boundary_world_model_record,
    _derive_fronts,
    _disposition_candidates,
    _grounding_disposition_denominator,
    _joint_simulation_port_outcome,
    _n5_snapshot_manifest_version,
    _summary_with_value_observation,
    enforce_no_retry_without_new_grammar,
    generation_cycle_terminal_state,
    validate_generation_cycle_candidate_run,
    validate_generation_cycle_run,
    validate_generation_cycle_run_history,
)
from polisyos.runtime.quality.grounding_disposition_vocab import (
    GroundingDispositionKind,
)
from polisyos.runtime.quality.intervention_atom_binding import InterventionAtomBinding
from polisyos.runtime.quality.intervention_substrate import InterventionLeverRefusal
from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationHorizonController
from polisyos.runtime.quality.open_world_risk import (
    OpenWorldRiskPromotionGate,
    OpenWorldRiskVectorArtifactRepository,
    PromotionRuntime,
    PromotionRuntimeBatch,
    VerifiedOpenWorldRiskVector,
)
from polisyos.runtime.quality.promotion_sequence import (
    CanonicalN9PromotionPort,
    CanonicalPromotionReceipt,
    validate_canonical_promotion_receipt,
)
from polisyos.runtime.quality.semantic_epoch import SemanticEpochService
from polisyos.runtime.quality.substrate_registry import (
    SubstrateCoverage,
    SubstrateLayer,
    SubstrateRegistration,
    SubstrateRegistry,
    SubstrateSchemaRegime,
    SubstrateTrustTier,
    build_substrate_registry,
    build_substrate_registry_entry,
    current_catalog_serving_source,
    default_substrate_catalog_paths,
)
from polisyos.runtime.quality.world_model_record import WorldModelRecordError
from polisyos.scientist.validation.decision_validity import DecisionValidityService
from tests._helpers.controlled_candidate_profile import (
    _AlwaysLowGrounding,
    _Atom,
    _budget,
    _Candidate,
    _CgfGenerationPort,
    _controlled_direct_ncm_outcome_state_paths,
    _controlled_profile_cycle_basis,
    _GenerationResult,
    _GroundingDisposition,
    _materialize_controlled_world_model_record,
    _problem,
    _Ranking,
    _SameCandidateNewBasisGenerator,
    _seed_controlled_selected_skg_source,
    _StableShadowGrounding,
    _validate_controlled_skg_source,
)
from tests._helpers.measurement_execution_binding import measurement_execution_binding
from tools.quality.validation import (
    check_layer3_gy_generation_cycle_contract as contract,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
_R6_FOREIGN_CONTEXT_IDENTITY_REMOVAL_ENV = "POLISYOS_R6_FOREIGN_CONTEXT_IDENTITY_REMOVAL"


def _canonical_loaded_deployment_identity() -> str:
    observation = confidence_ledger_module.capture_loaded_deployment_identity()
    assert observation.status == "established"
    assert observation.deployment_identity is not None
    return observation.deployment_identity


def _owner_catalog_prerequisite_issue(repo_root: Path) -> str | None:
    """Return actionable setup guidance when canonical owner catalogs are absent."""

    paths = default_substrate_catalog_paths(repo_root)
    required = (
        paths.root_manifest_path,
        paths.measurement_registry_path,
        paths.identification_mode_registry_path,
        paths.schema_regime_registry_path,
        paths.l1_dcat_path,
    )
    missing = tuple(path for path in required if not path.exists())
    if not missing:
        return None
    rendered = ", ".join(
        path.relative_to(repo_root).as_posix()
        if path.is_relative_to(repo_root)
        else path.as_posix()
        for path in missing
    )
    return (
        f"production_data owner catalog is unavailable ({rendered}); "
        "link the worktree's provisioned production_data owner tree read-only"
    )


_OWNER_CATALOG_GUIDANCE = (
    "production_data owner catalog is unavailable; "
    "link the worktree's provisioned production_data owner tree read-only"
)
_OWNER_CATALOG_PREREQUISITE_ISSUE = _owner_catalog_prerequisite_issue(REPO_ROOT)
_requires_owner_catalog = pytest.mark.skipif(
    _OWNER_CATALOG_PREREQUISITE_ISSUE is not None,
    reason=_OWNER_CATALOG_PREREQUISITE_ISSUE or _OWNER_CATALOG_GUIDANCE,
)


def test_grounding_disposition_denominator_derives_from_canonical_type() -> None:
    denominator = tuple(str(item) for item in get_args(GroundingDispositionKind))

    assert _grounding_disposition_denominator() == denominator
    assert contract._denominators()["grounding_dispositions"] == sorted(denominator)


def test_native_retained_model_input_use_requires_a_selected_current_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = GenerationCycleController()

    def unexpected_effect(*args: object, **kwargs: object) -> None:
        pytest.fail("an unbound Native use reached generation or N5")

    monkeypatch.setattr(controller, "_generate_node", unexpected_effect)
    monkeypatch.setattr(controller, "_prepare_generic_cycle_simulation_n5_input", unexpected_effect)
    monkeypatch.setattr(controller, "_run_generic_cycle_simulation_n5", unexpected_effect)

    with pytest.raises(GenerationCycleError, match="native_model_input_use_owner_not_established"):
        controller._run_retained_native_model_input_use_n5(
            problem=_problem(), budget_state=_budget(), budget_window=None
        )


@pytest.mark.parametrize("refusal", ["borrowed_state", "different_window", "unbound_grounding"])
def test_native_retained_model_input_use_refusal_never_dispatches_n5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
) -> None:
    """Exercise the controller's guarded seam, isolating the separate world reader."""
    from decimal import Decimal

    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from polisyos.runtime.quality import design_generation as n4
    from polisyos.runtime.quality.event_log import RuntimeDiagnosticEventLog
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleN5ProgramGraphRequestProfileV4,
        GenericCycleNativeWorldContextHandoffV1,
        GenericCycleSimulationAdmissionOwner,
        GenericCycleSimulationN5InputV1,
        GenericCycleSimulationProfileV1,
        NativeModelInputUseWorldCheckpointV1,
    )
    from polisyos.runtime.quality.model_input_successor_selection import (
        ModelInputSuccessorSelection,
    )
    from polisyos.runtime.quality.native_generic_context import NativeModelInputUseWorldSelection
    from polisyos.scientist.orchestration.engine import (
        BudgetLedgerReentryBudgetScope,
        ProducerBudgetObserver,
    )
    from tests.unit.scientist.orchestration.engine.test_producer_budget_c49 import _owner, _settle

    middleware, binding, state = _owner(tmp_path)
    _settle(middleware, binding, "historical-native-scope", "0")
    scope = BudgetLedgerReentryBudgetScope(
        run_binding=binding,
        action_job_id="current-native-use",
        route_id="sha256:" + "a" * 64,
        action_generation=1,
        action_phase_ref="sha256:" + "b" * 64,
        source_payload_ref="sha256:" + "c" * 64,
        profile_selection_ref="sha256:" + "d" * 64,
    )
    window = middleware.open_reentry_budget_window_safe(
        scope, fresh_limit_usd=Decimal("1"), global_limit_usd=Decimal("1")
    )
    observer = ProducerBudgetObserver(
        settlement_store=middleware,
        producer_run_binding=binding,
        budget_state=state,
        reentry_budget_scope=scope,
    )
    problem = _problem()
    controller = GenerationCycleController(repo_root=tmp_path, _producer_budget_reconciler=observer)
    store = FileSystemCAS(tmp_path / "artifacts")
    owner = GenericCycleSimulationAdmissionOwner(profiles=(), store=store)
    control_store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite")
    owner.bind_native_world_history(
        control_store=control_store,
        event_log=RuntimeDiagnosticEventLog(store=control_store, artifact_store=store),
    )
    world_ref = store.put_json(
        {"fixture": "world reader stand-in"},
        ArtifactWriteOptions(
            kind=NativeModelInputUseWorldCheckpointV1.ARTIFACT_KIND,
            media_type="application/json",
        ),
        return_selected_profile=True,
    )
    profile = GenericCycleSimulationProfileV1.model_construct(
        profile_selection_ref=scope.profile_selection_ref,
        n5=GenericCycleN5ProgramGraphRequestProfileV4.model_construct(replications=1),
    )
    original = GenericCycleSimulationN5InputV1.model_construct(
        profile=profile,
        n5=profile.n5,
        job_id=binding.control_job_id,
        source_run_id="historical-source",
        cycle_index=1,
    )
    phase_ref = ArtifactRef(
        artifact_id=scope.action_phase_ref,
        kind="runtime.quality.model_input_use_action_phase",
        media_type="application/json",
    )
    handoff = GenericCycleNativeWorldContextHandoffV1.model_construct(
        native_world_checkpoint_ref=world_ref, job_id=scope.action_job_id, profile=profile
    )
    world = NativeModelInputUseWorldSelection(
        checkpoint_ref=world_ref,
        checkpoint=NativeModelInputUseWorldCheckpointV1.model_construct(
            action_job_id=scope.action_job_id,
            route_id=scope.route_id,
            model_input_use_phase_ref=phase_ref,
        ),
        source_selection=SimpleNamespace(
            historical_selection=SimpleNamespace(original_generic_input=original)
        ),
        phase=None,
        successor_selection=ModelInputSuccessorSelection.model_construct(
            reentry_budget_window_id=window.window_id,
            reentry_budget_window_digest=(
                "0" * 64 if refusal == "different_window" else window.record_digest
            ),
        ),
        context=None,
    )
    monkeypatch.setattr(controller, "_artifact_store", store)
    monkeypatch.setattr(controller, "_generic_cycle_simulation_admission_owner", owner)
    monkeypatch.setattr(controller, "_generic_cycle_simulation_handoff", handoff)
    monkeypatch.setattr(
        controller, "_generic_cycle_simulation_upstream_currentness_resolver", lambda: True
    )
    monkeypatch.setattr(owner, "resolve_native_world_handoff", lambda **_kwargs: handoff)
    monkeypatch.setattr(owner, "resolve_native_model_input_use_world_selection", lambda _ref: world)

    def unexpected_effect(*args: object, **kwargs: object) -> None:
        pytest.fail("a refused Native use reached generation or N5")

    monkeypatch.setattr(controller, "_generate_node", unexpected_effect)
    monkeypatch.setattr(controller, "_prepare_generic_cycle_simulation_n5_input", unexpected_effect)
    monkeypatch.setattr(controller, "_run_generic_cycle_simulation_n5", unexpected_effect)
    disposition = n4.GroundingDispositionRecord(
        proposal_id="gy_n4.retained",
        raw_candidate_hash="sha256:" + "1" * 64,
        disposition="unknown_blocked",
        selected_relation="unknown",
        legacy_exact_match="would_reject",
        certificate_chain=n4.GroundingCertificateChain(
            cg1_certificate_id="cg1-retained", cg1_content_hash="sha256:" + "2" * 64
        ),
    )

    def refuse_requalification(**_kwargs: object) -> None:
        if refusal != "unbound_grounding":
            pytest.fail("requalification began before exact budget admission")
        n4._require_one_native_retained_candidate((), (disposition,))

    monkeypatch.setattr(n4, "requalify_retained_native_candidate", refuse_requalification)
    ledger_before = middleware._ledger.snapshot()
    if refusal == "unbound_grounding":
        with pytest.raises(n4.NativeRetainedCandidateGroundingRefusalError) as raised:
            controller._run_retained_native_model_input_use_n5(
                problem=problem, budget_state=state, budget_window=window
            )
        assert raised.value.disposition == disposition
    else:
        expected = (
            "n5_producer_budget_state_binding_mismatch"
            if refusal == "borrowed_state"
            else "native_model_input_use_selection_mismatch"
        )
        with pytest.raises(GenerationCycleError, match=expected):
            controller._run_retained_native_model_input_use_n5(
                problem=problem,
                budget_state=state.model_copy() if refusal == "borrowed_state" else state,
                budget_window=window,
            )
    assert middleware.resolve_reentry_budget_window_safe(scope) == window
    assert middleware._ledger.snapshot() == ledger_before


def test_native_n5_preparation_reuses_only_its_own_current_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retained preparation saves duplicate reads and keeps fresh N5 admission."""
    from functools import partial

    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from polisyos.runtime.quality import native_generic_context as native
    from polisyos.runtime.quality.cycle_substrate import (
        CycleSubstrateContextArtifactOwner,
        cycle_job_design_problem_ref,
        cycle_job_profile_selection_ref,
    )
    from polisyos.runtime.quality.design_generation import ShadowGeneratedCandidate
    from polisyos.runtime.quality.design_problem import DESIGN_PROBLEM_V3_SCHEMA_VERSION
    from polisyos.runtime.quality.event_log import RuntimeDiagnosticEventLog
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleNativeWorldContextHandoffV1,
        GenericCycleSimulationAdmissionOwner,
        GenericCycleSimulationN5InputV1,
    )
    from tests.unit.runtime.quality.test_generic_simulation_admission_program_graph import (
        _linkage_problem,
        compiled_selection,
    )

    case = compiled_selection.__wrapped__(tmp_path)
    store = case.store
    owner = GenericCycleSimulationAdmissionOwner(profiles=(case.profile,), store=store)
    control_store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "control.sqlite")
    context_owner = CycleSubstrateContextArtifactOwner(store=store, control_store=control_store)
    owner.bind_native_world_history(
        control_store=control_store,
        event_log=RuntimeDiagnosticEventLog(store=control_store, artifact_store=store),
    )
    draft = _linkage_problem().model_dump(mode="python")
    outcome = "government.balance"
    draft["outcome_of_interest"]["target_variable"] = outcome
    problem = DesignProblem.model_validate(
        {
            **draft,
            "schema_version": DESIGN_PROBLEM_V3_SCHEMA_VERSION,
            "domain": case.world.policy_domain,
        }
    )
    context = owner.context_for_profile(case.profile, problem)

    def put_selected(kind: str, label: str) -> ArtifactRef:
        return store.put_json(
            {"fixture": label},
            ArtifactWriteOptions(kind=kind, media_type="application/json"),
            return_selected_profile=True,
        )

    world_kind = "runtime_quality.acquisition_candidate_world_checkpoint"
    world_ref = put_selected(world_kind, "selected-world")
    foreign_ref = put_selected(world_kind, "foreign-world")
    source_ref = put_selected("runtime.generation_source_handoff", "selected-n4")
    handoff = GenericCycleNativeWorldContextHandoffV1(
        context=context,
        context_job_ref=put_selected("runtime.quality.cycle_substrate_context_job", "context"),
        profile_ref=put_selected("runtime.quality.generic_cycle_simulation_profile", "profile"),
        profile=case.profile,
        native_world_checkpoint_ref=world_ref,
        original_generic_input_ref=put_selected(
            "runtime.quality.generic_cycle_simulation_n5_input", "original-input"
        ),
        current_profile_selection_ref=cycle_job_profile_selection_ref(problem),
        source_job_id="original-job",
        job_id="native-job",
        run_id="native-run",
        tenant_id="native-tenant",
        cell_id="native-cell",
    )
    candidate = ShadowGeneratedCandidate.model_construct(
        candidate_id="candidate_0123456789abcdef", atom=case.atom
    )
    controller = GenerationCycleController(
        repo_root=tmp_path,
        artifact_store=store,
        authority_scope="contract_testing",
        cycle_substrate_context=context,
        candidate_cycle_context_artifact_owner=context_owner,
        generic_cycle_simulation_admission_owner=owner,
        generic_cycle_simulation_handoff=handoff,
        generic_cycle_simulation_currentness_resolver=lambda: True,
    )
    controller._begin_source_run("native-source")
    controller._generic_n4_source_refs_by_cycle[0] = source_ref
    controller._generic_cycle_simulation_current_problem = problem

    world_reads: list[tuple[ArtifactRef, bool]] = []
    source_reads: list[ArtifactRef] = []
    historical_inputs: list[GenericCycleSimulationN5InputV1] = []
    withdraw_after_n4 = False
    selected_manifest_path = store._manifest_path_for_ref(
        world_ref.artifact_id, world_ref.manifest_profile_sha256
    )

    # Isolate the retained action and N4 fixtures below the actual handoff
    # entry point. The manifest read, Native N5 input writer and decoder are real.
    def reopen_world(_owner, *, handoff, problem, context_owner=None, repo_root=None):
        assert _owner is owner
        assert problem is controller._generic_cycle_simulation_current_problem
        assert repo_root == (tmp_path if context_owner is not None else None)
        world_reads.append((handoff.native_world_checkpoint_ref, context_owner is not None))
        store.get_manifest(handoff.native_world_checkpoint_ref)

    def load_source(_repository, ref, **_scope):
        assert store.get_manifest(ref) == store.get_manifest(source_ref)
        source_reads.append(ref)
        if withdraw_after_n4:
            selected_manifest_path.unlink()
        return SimpleNamespace(
            problem=problem,
            cycle_index=0,
            cycle_substrate_context=context,
            generation_result=SimpleNamespace(candidates=(candidate,)),
        )

    def replay_historical_input(_owner, record):
        assert _owner is owner
        historical_inputs.append(record)

    monkeypatch.setattr(native, "_resolve_native_world_handoff_selection", reopen_world)
    monkeypatch.setattr(native, "replay_native_n5_input_sources", replay_historical_input)
    monkeypatch.setattr(GenerationSourceRepository, "load", load_source)

    prepare = controller._prepare_generic_cycle_simulation_n5_input
    callback = controller._require_current_generic_cycle_simulation_handoff
    selected_ref, selected = prepare(candidate=candidate, problem=problem, cycle_index=0)
    exact_reads = [(world_ref, True), (world_ref, True), (world_ref, False), (world_ref, True)]
    assert world_reads == exact_reads
    assert selected.design_problem_ref == cycle_job_design_problem_ref(problem)
    assert selected.outcome_variable == outcome
    assert selected.native_world_checkpoint_ref == world_ref
    assert selected.n4_source_ref == source_ref
    assert owner.resolve_n5_input(selected_ref, expected=selected) == selected

    world_reads.clear()
    controller._generic_cycle_simulation_currentness_resolver = partial(callback)
    assert prepare(candidate=candidate, problem=problem, cycle_index=0) == (selected_ref, selected)
    assert world_reads == [exact_reads[0], (world_ref, False), *exact_reads[1:]]

    selected_input_manifest = store._manifest_path_for_ref(
        selected_ref.artifact_id, selected_ref.manifest_profile_sha256
    )
    current_profiles: list[GenericCycleSimulationN5InputV1] = []
    resolved_inputs: list[ArtifactRef] = []
    resolve_input = owner.resolve_n5_input

    def select_input_world(_owner, input_record, *, current=False):
        assert _owner is owner and input_record == selected
        if current:
            current_profiles.append(input_record)
            selected_input_manifest.unlink()
        return SimpleNamespace(
            original_profile=case.profile,
            world_model_record_ref=case.profile.world_model_record_ref,
            world_model_record=case.world,
        )

    def observe_input(ref, *, expected):
        resolved_inputs.append(ref)
        return resolve_input(ref, expected=expected)

    def unexpected_effect(*args, **kwargs):
        pytest.fail("a stale N5 preparation reached the next admission boundary")

    run = controller._run_generic_cycle_simulation_n5
    controller._generic_cycle_simulation_currentness_resolver = callback
    with monkeypatch.context() as drift_patch:

        def replace_bound_port(_owner, record):
            replay_historical_input(_owner, record)
            drift_patch.setattr(
                controller, "_simulation_port", copy.copy(controller._simulation_port)
            )

        drift_patch.setattr(native, "replay_native_n5_input_sources", replace_bound_port)
        drift_patch.setattr(native, "_selection_for_input", unexpected_effect)
        source_reads.clear()
        drifted = run(
            candidate=candidate, problem=problem, cycle_index=0, prepare_retained_native_input=True
        )
        assert drifted.status == "simulation_blocked"
        mismatch = "generic_cycle_simulation_n5_job_binding_mismatch"
        assert drifted.authority_blockers == (mismatch,)
        assert drifted.diagnostics["reason"] == mismatch
        assert drifted.diagnostics["detail"] == f"{mismatch}: {mismatch}"
        assert source_reads == [source_ref, source_ref]

    with monkeypatch.context() as runner_patch:
        runner_patch.setattr(native, "_selection_for_input", select_input_world)
        runner_patch.setattr(owner, "resolve_n5_input", observe_input)
        runner_patch.setattr(
            JointSimulationPort, "_request_with_bound_program_state", unexpected_effect
        )
        source_reads.clear()
        late = run(
            candidate=candidate, problem=problem, cycle_index=0, prepare_retained_native_input=True
        )
        assert late.status == "simulation_blocked" and late.generic_n5_execution_ref is None
        assert source_reads == [source_ref, source_ref]
        assert current_profiles == [selected]
        assert resolved_inputs == [selected_ref, selected_ref]
        assert historical_inputs == [selected, selected, selected, selected]

        source_reads.clear()
        absent = run(
            candidate=candidate, problem=problem, cycle_index=0, prepared_input_ref=selected_ref
        )
        assert absent.status == "simulation_blocked" and absent.generic_n5_execution_ref is None
        assert source_reads == [source_ref]
        assert current_profiles == [selected]
        assert resolved_inputs == [selected_ref, selected_ref]

    world_reads.clear()
    withdraw_after_n4 = True
    with pytest.raises(FileNotFoundError):
        run(candidate=candidate, problem=problem, cycle_index=0, prepare_retained_native_input=True)
    assert world_reads == [(world_ref, True), (world_ref, True)]

    world_reads.clear()
    foreign = GenerationCycleController(repo_root=tmp_path)
    foreign._generic_cycle_simulation_handoff = handoff.model_copy(
        update={"native_world_checkpoint_ref": foreign_ref}
    )
    foreign._generic_cycle_simulation_current_problem = problem
    foreign._generic_cycle_simulation_admission_owner = owner
    foreign._candidate_cycle_context_artifact_owner = context_owner
    foreign._generic_cycle_simulation_upstream_currentness_resolver = lambda: True
    controller._generic_cycle_simulation_currentness_resolver = (
        foreign._require_current_generic_cycle_simulation_handoff
    )
    with pytest.raises(FileNotFoundError):
        prepare(candidate=candidate, problem=problem, cycle_index=0)
    assert world_reads == [(foreign_ref, True), (world_ref, False)]
    assert historical_inputs == [selected, selected, selected, selected]


def test_owner_catalog_prerequisite_is_declared_not_ambient(
    tmp_path: Path,
) -> None:
    """Every owner-backed semantic test declares the catalog it needs."""

    expected_names = {
        "test_acquisition_required_derives_n7_inputs_without_test_hints_and_reenters",
        "test_active_overlay_reentry_is_exact_direct_and_read_only",
        "test_cycle_world_identity_rejects_atom_from_another_problem",
        "test_cycle_world_identity_rejects_shaped_atom_even_when_strings_match",
        "test_default_value_port_binds_the_actual_n5_context",
        "test_explicit_joint_request_atom_refs_bind_before_injected_controller",
        "test_explicit_joint_request_cannot_bypass_context_wmr",
        "test_explicit_request_nested_atom_missing_slot_fails_world_identity",
        "test_joint_port_accepts_label_drift_after_atom_world_resolution",
        "test_joint_port_rejects_candidate_ref_mismatched_to_context_wmr",
        "test_joint_port_rejects_empty_atom_slots_as_unresolved_world_identity",
        "test_joint_port_reuses_exact_cycle_context_wmr",
        "test_joint_port_types_tampered_strict_atom_as_unresolved_world_identity",
        "test_shaped_wmr_ref_without_resolved_object_is_rejected",
    }
    declared_names = {
        name
        for name in expected_names
        if any(
            mark.name == "skipif"
            and "production_data owner catalog" in str(mark.kwargs.get("reason", ""))
            for mark in getattr(globals()[name], "pytestmark", ())
        )
    }

    assert declared_names == expected_names
    issue = _owner_catalog_prerequisite_issue(tmp_path)
    assert issue is not None
    assert "production_data owner catalog" in issue
    assert "link" in issue
    assert "read-only" in issue


def test_owner_catalog_prerequisite_skips_an_actual_node_when_catalog_is_absent(
    tmp_path: Path,
) -> None:
    """Prove the real collection path reports nonreceipt instead of semantic failure."""

    plugin_path = tmp_path / "missing_owner_catalog.py"
    plugin_path.write_text(
        """\
import os
from pathlib import Path

from polisyos.runtime.quality import substrate_registry

_real_paths = substrate_registry.default_substrate_catalog_paths
_missing_root = Path(os.environ["POLISYOS_TEST_MISSING_OWNER_ROOT"])


def _missing_paths(repo_root):
    del repo_root
    return _real_paths(_missing_root)


substrate_registry.default_substrate_catalog_paths = _missing_paths
""",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment["POLISYOS_TEST_MISSING_OWNER_ROOT"] = str(tmp_path / "absent")
    environment["PYTHONPATH"] = os.pathsep.join(
        value
        for value in (str(tmp_path), str(REPO_ROOT), environment.get("PYTHONPATH", ""))
        if value
    )
    environment["PYTEST_PLUGINS"] = ",".join(
        value
        for value in (
            environment.get("PYTEST_PLUGINS", ""),
            "missing_owner_catalog",
        )
        if value
    )
    node_id = (
        "tests/unit/runtime/quality/test_generation_cycle.py::"
        "test_cycle_world_identity_rejects_shaped_atom_even_when_strings_match"
    )
    result = subprocess.run(  # noqa: S603 - lock-bound pytest with a local probe plugin.
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            node_id,
            "-q",
            "-rs",
        ],
        cwd=REPO_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[0].startswith("s")
    assert "production_data owner catalog is unavailable" in result.stdout
    assert "link the worktree's provisioned production_data owner tree read-only" in result.stdout


class _CounterexampleAwareGenerator:
    def __init__(self, *, first_atom: InterventionAtomBinding | None = None) -> None:
        self.problems: list[DesignProblem] = []
        self._first_atom = first_atom

    async def __call__(
        self,
        problem: DesignProblem,
        *,
        cycle_index: int,
    ) -> _GenerationResult:
        self.problems.append(problem)
        grammar = tuple(problem.runtime_hints.get("generation_cycle_grammar", ()))
        if cycle_index == 0:
            candidates = (
                _Candidate(
                    candidate_id="candidate_cycle_1",
                    atom=(
                        self._first_atom
                        if self._first_atom is not None
                        else _Atom("candidate_cycle_1", "sha256:" + "1" * 64)
                    ),
                    diversity_key=("grant", "firms", "proxy_only", "baseline"),
                ),
            )
            rankings = (
                _Ranking(
                    candidate_id="candidate_cycle_1",
                    score=0.93,
                    voi_estimate=0.82,
                ),
            )
        elif "lever:grant:adversarial_validate:missing_supporting_data" in grammar:
            candidates = (
                _Candidate(
                    candidate_id="candidate_cycle_2",
                    atom=_Atom("candidate_cycle_2", "sha256:" + "2" * 64),
                    diversity_key=("grant", "firms", "grounding_repair", "data_bound"),
                ),
            )
            rankings = (
                _Ranking(
                    candidate_id="candidate_cycle_2",
                    score=0.31,
                    voi_estimate=0.41,
                ),
            )
        else:
            candidates = (
                _Candidate(
                    candidate_id="candidate_repeat",
                    atom=_Atom("candidate_repeat", "sha256:" + "1" * 64),
                    diversity_key=("grant", "firms", "proxy_only", "baseline"),
                ),
            )
            rankings = (
                _Ranking(
                    candidate_id="candidate_repeat",
                    score=0.93,
                    voi_estimate=0.82,
                ),
            )
        return _GenerationResult(
            status="generated",
            candidates=candidates,
            surrogate_rankings=rankings,
        )


class _CurrentValidGrounding:
    def __call__(
        self,
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> CandidateGroundingObservation:
        del problem, cycle_index, generation_result
        return CandidateGroundingObservation(
            candidate_id=str(candidate.candidate_id),
            status="current_valid",
            grounding_score=0.95,
            evidence_refs=("evidence://b29/current-valid",),
            current_valid=True,
            report_ref="grounding://b29/current-valid",
            grounding_source="cgf_firewall",
            grounding_disposition="current_valid",
        )


class _CurrentValidRepairGrounding:
    def __call__(
        self,
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> CandidateGroundingObservation:
        del problem, cycle_index, generation_result
        return CandidateGroundingObservation(
            candidate_id=str(candidate.candidate_id),
            status="current_valid",
            grounding_score=0.95,
            issue_codes=("missing_supporting_data",),
            evidence_refs=("evidence://b29/current-valid-repair",),
            current_valid=True,
            report_ref="grounding://b29/current-valid-repair",
            grounding_source="cgf_firewall",
            grounding_disposition="current_valid",
            quarantine_action="adversarial_validate",
        )


def _ready_value_observation(candidate_id: str) -> ValuePortObservation:
    """Build a small owner-shaped N8 receipt for terminal projection tests."""

    method_fqn = "causal.inference.did.standard@1.0.0"
    world_hash = "sha256:" + "d" * 64
    value_ref = "sha256:" + "e" * 64
    alternative = {
        "rank": 1,
        "method_fqn": method_fqn,
        "method_family": "causal_inference",
        "data_modalities": ["panel"],
        "advisor_score": None,
        "selected": True,
        "loss_reasons": [],
    }
    selection_payload = {
        "schema_version": "policyos.foundry.method_selection_receipt.v2",
        "selection_authority": "requested_registry_method",
        "selected_method_fqn": method_fqn,
        "ranked_alternatives": [alternative],
        "denominator": [method_fqn],
        "selection_context_hash": "sha256:" + "f" * 64,
    }
    selection_hash = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                selection_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
        ).hexdigest()
    )
    selection_receipt = generation_cycle_module.MethodSelectionReceipt.model_validate(
        {**selection_payload, "content_hash": selection_hash}
    )
    value_set = ValueOuterSet.interval_box(
        coordinates=("firm_survival",),
        lower=(1.0,),
        upper=(1.0,),
        identification_mode="point",
        assumptions=("b29_test",),
        assumption_status="externally_supported",
        calibration_scope={"scope": "unit"},
        data_trust=DataTrust(
            tier="unit",
            trust_cap=1.0,
            trust_multiplier=1.0,
            authority_ref="b29-test",
        ),
        world_model_record_ref=world_hash,
        epoch="2026",
        representation_status="certified",
    )
    transport = ValueTransportReceipt(
        status="direct",
        world_model_record_id="world_model_record_b29",
        world_model_record_content_hash=world_hash,
        transport_result_ref="sha256:" + "a" * 64,
        transport_status="identified",
        transport_mode="direct",
        identification_engine="b29-test",
    )
    calibration = ValueCalibrationReceipt(
        status="pass",
        forecast_tier="observable_calibrated",
        calibration_record_ref="s10://b29-test",
    )
    value_receipt = ValueGateReceipt(
        candidate_id=candidate_id,
        evaluation_mode="simulate_only",
        selected_method_fqn=method_fqn,
        method_selection_trace=(method_fqn,),
        identification_status=value_set.identification_status,
        value_outer_set=value_set,
        transport_receipt=transport,
        calibration_receipt=calibration,
        world_model_record_id="world_model_record_b29",
        world_model_record_content_hash=world_hash,
        value_ref=value_ref,
        wall_time_ms=1.0,
        wmr_cache_status="built",
        k_world_ref_before=world_hash,
        k_world_ref_after=world_hash,
    )
    return ValuePortObservation(
        status="value_ready",
        candidate_id=candidate_id,
        value_ref=value_ref,
        authority_blockers=(),
        reason="B29 owner-shaped value receipt for terminal projection.",
        evaluation_mode="simulate_only",
        selected_method_fqn=method_fqn,
        method_selection_receipt=selection_receipt,
        decision_grade="high",
        world_model_record_content_hash=world_hash,
        transport_receipt=transport,
        calibration_receipt=calibration,
        value_receipt=value_receipt,
    )


class _ReadyValuePort:
    def __call__(self, *, candidate: Any, **kwargs: Any) -> ValuePortObservation:
        del kwargs
        return _ready_value_observation(str(candidate.candidate_id))


class _BudgetExhaustedValuePort:
    def __call__(self, *, candidate: Any, **kwargs: Any) -> ValuePortObservation:
        del kwargs
        return ValuePortObservation(
            status="value_blocked",
            candidate_id=str(candidate.candidate_id),
            authority_blockers=("budget_exhausted_for_next_level",),
            reason="B29 controlled budget-stop fixture.",
            decision_grade="blocked",
        )


class _NoNewGrammarRevision:
    def __call__(self, **kwargs: Any) -> Any:
        prior_cycle = kwargs["prior_cycle"]
        return prior_cycle.revision_request.model_copy(
            update={
                "new_grammar_elements": (),
                "next_grammar_elements": prior_cycle.revision_request.previous_grammar_elements,
                "revised_problem": kwargs["problem"],
                "next_candidate_ref": prior_cycle.selected_candidate_ref,
            }
        )


class _ConstantStrategyRevision:
    def __call__(self, **kwargs: Any) -> Any:
        prior_cycle = kwargs["prior_cycle"]
        default = kwargs["default_revision"]
        return default.model_copy(
            update={
                "revision_strategy": "adversarial_validate",
                "strategy_payload": {
                    **default.strategy_payload,
                    "terminal_kind": "constant",
                },
                "new_grammar_elements": (
                    "lever:grant:adversarial_validate:missing_supporting_data",
                ),
                "next_grammar_elements": (
                    *prior_cycle.revision_request.previous_grammar_elements,
                    "lever:grant:adversarial_validate:missing_supporting_data",
                ),
            }
        )


class _AcquisitionGrounding:
    def __call__(
        self,
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> CandidateGroundingObservation:
        del problem, cycle_index, generation_result
        return CandidateGroundingObservation(
            candidate_id=str(candidate.candidate_id),
            status="grounding_gap",
            grounding_score=0.1,
            issue_codes=("acquire_data:owner_panel_missing",),
            current_valid=False,
        )


class _N7ReentrySimulationPort:
    """Record candidate-band N5 re-entry without manufacturing simulation evidence."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
    ) -> SimulationPortObservation:
        del problem
        atom = candidate.atom
        call = {
            "candidate_id": str(candidate.candidate_id),
            "candidate_content_hash": str(atom.content_hash),
            "target_world_slots": tuple(atom.target_world_slots),
            "world_model_record_ref": str(atom.world_model_record_ref),
            "cycle_index": cycle_index,
        }
        self.calls.append(call)
        return SimulationPortObservation(
            candidate_id=call["candidate_id"],
            status="simulation_pending_n5",
            authority_blockers=("n5_owner_wmr_unavailable",),
            diagnostics={"candidate_reentry_probe": call},
        )


class _N7ReentryPendingValuePort(PendingN8ValuePort):
    """Record N8 invocation while retaining its explicit pending outcome."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        *,
        candidate: Any,
        simulation: SimulationPortObservation,
        problem: DesignProblem,
        cycle_index: int,
    ) -> ValuePortObservation:
        del problem
        call = {
            "candidate_id": str(candidate.candidate_id),
            "simulation_status": simulation.status,
            "cycle_index": cycle_index,
        }
        self.calls.append(call)
        return ValuePortObservation(
            status="value_pending_n8",
            candidate_id=call["candidate_id"],
            authority_blockers=("value_gate_pending_n8",),
            reason="N8 owner is not established in the N7 candidate-band re-entry fixture.",
        )


class _EmptyGenerationPort:
    async def __call__(
        self,
        problem: DesignProblem,
        *,
        cycle_index: int,
    ) -> _GenerationResult:
        del problem, cycle_index
        return _GenerationResult(
            status="generation_unavailable", candidates=(), surrogate_rankings=()
        )


class _LegacyOnlyGenerationPort:
    async def __call__(
        self,
        problem: DesignProblem,
        *,
        cycle_index: int,
    ) -> _GenerationResult:
        del problem, cycle_index
        candidate = _Candidate(
            candidate_id="candidate_legacy_only",
            atom=_Atom("candidate_legacy_only", "sha256:" + "3" * 64),
            diversity_key=("grant", "firms", "legacy_matrix", "baseline"),
        )
        return _GenerationResult(
            status="generated",
            candidates=(candidate,),
            surrogate_rankings=(
                _Ranking(candidate_id=candidate.candidate_id, score=0.88, voi_estimate=0.4),
            ),
            grounding_dispositions=(),
        )


class _DispositionOnlyGenerationPort:
    """Expose a real N4 non-binding denominator with no fabricated atom."""

    async def __call__(
        self,
        problem: DesignProblem,
        *,
        cycle_index: int,
    ) -> _GenerationResult:
        del cycle_index
        return _GenerationResult(
            status="generated",
            candidates=(),
            surrogate_rankings=(),
            grounding_dispositions=(
                _GroundingDisposition(
                    proposal_id="gy_n4.education_teaching_method",
                    candidate_id=None,
                    raw_candidate_hash="sha256:" + "7" * 64,
                    disposition="novel_cg3",
                    selected_relation="novel-candidate",
                    identified_atom_id=None,
                    cg2_decision="novel_candidate",
                    cg2_reason="cg2_relation_not_bind_eligible",
                    cg3_decision="route_to_acquisition",
                    cg3_reason="cg3_candidate_unbound",
                ),
            ),
            design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        )


class _NoPromotionPort:
    def __call__(
        self,
        *,
        summaries: Any,
        problem: DesignProblem,
    ) -> PromotionPortObservation:
        del summaries, problem
        return PromotionPortObservation(
            status="not_promoted",
            reason="candidate_unbound",
        )


async def _run_competing_candidate_grounding_cycle(
    *,
    second_candidate_is_current: bool,
    repo_root: Path,
    owner_witness: Any | None = None,
) -> tuple[GenerationCycleRun, tuple[str, ...]]:
    """Run the real N6 cycle over one blocked candidate and one alternative."""

    first_candidate_id = "candidate_b10_high_proxy_missing_input"
    first = _Candidate(
        candidate_id=first_candidate_id,
        atom=_Atom(first_candidate_id, "sha256:" + "a" * 64),
        diversity_key=("grant", "firms", "blocked_input", "baseline"),
    )
    if owner_witness is None:
        second_candidate_id = "candidate_b10_grounded_alternative"
        second: Any = _Candidate(
            candidate_id=second_candidate_id,
            atom=_Atom(second_candidate_id, "sha256:" + "b" * 64),
            diversity_key=("grant", "firms", "grounded_alternative", "baseline"),
        )
        problem = _problem("b10_grounding_selection")
    else:
        second = owner_witness.candidate
        second_candidate_id = str(second.candidate_id)
        problem = owner_witness.problem

    class _TwoCandidateGenerationPort:
        async def __call__(
            self,
            generation_problem: DesignProblem,
            *,
            cycle_index: int,
        ) -> _GenerationResult:
            del cycle_index
            return _GenerationResult(
                status="generated",
                candidates=(first, second),
                surrogate_rankings=(
                    _Ranking(
                        candidate_id=first_candidate_id,
                        score=0.99,
                        voi_estimate=0.95,
                    ),
                    _Ranking(
                        candidate_id=second_candidate_id,
                        score=0.50,
                        voi_estimate=0.85,
                    ),
                ),
                design_problem_ref=gy_content_hash(generation_problem.model_dump(mode="json")),
            )

    class _AlternativeGroundingPort:
        def __call__(
            self,
            *,
            candidate: Any,
            problem: DesignProblem,
            cycle_index: int,
            generation_result: Any | None = None,
        ) -> CandidateGroundingObservation:
            del problem, cycle_index, generation_result
            candidate_id = str(candidate.candidate_id)
            if candidate_id == first_candidate_id:
                return CandidateGroundingObservation(
                    candidate_id=candidate_id,
                    status="grounding_gap",
                    grounding_score=0.1,
                    issue_codes=("missing_required_input:owner_panel",),
                )
            if candidate_id == second_candidate_id and second_candidate_is_current:
                return CandidateGroundingObservation(
                    candidate_id=candidate_id,
                    status="current_valid",
                    grounding_score=0.95,
                    evidence_refs=("evidence://controlled-test/grounded-alternative",),
                    current_valid=True,
                    report_ref="grounding://controlled-test/grounded-alternative",
                    grounding_source="cgf_firewall",
                    grounding_disposition="controlled_test_current_valid",
                )
            return CandidateGroundingObservation(
                candidate_id=candidate_id,
                status="grounding_gap",
                grounding_score=0.1,
                issue_codes=("missing_required_input:alternate_owner_panel",),
            )

    simulation_calls: list[str] = []

    class _RecordingSimulationPort:
        def __call__(
            self,
            *,
            candidate: Any,
            problem: DesignProblem,
            cycle_index: int,
        ) -> SimulationPortObservation:
            candidate_id = str(candidate.candidate_id)
            simulation_calls.append(candidate_id)
            if owner_witness is not None and candidate_id == second_candidate_id:
                return owner_witness.port(
                    candidate=candidate,
                    problem=problem,
                    cycle_index=cycle_index,
                )
            return SimulationPortObservation(
                candidate_id=candidate_id,
                status="simulation_blocked",
                authority_blockers=("controlled_test_simulation_not_run",),
                diagnostics={"reason": "controlled_test_probe_has_no_n5_receipt"},
            )

    controller = GenerationCycleController(
        generation_port=_TwoCandidateGenerationPort(),
        grounding_port=_AlternativeGroundingPort(),
        simulation_port=_RecordingSimulationPort(),
        value_port=PendingN8ValuePort(),
        promotion_port=_NoPromotionPort(),  # type: ignore[arg-type]
        authority_scope="contract_testing",
        repo_root=repo_root,
        cycle_substrate_context=(owner_witness.context if owner_witness is not None else None),
        artifact_store=owner_witness.store if owner_witness is not None else None,
    )
    run_kwargs = {"budget_state": _budget(), "min_cycles": 1, "max_cycles": 1}
    if owner_witness is None:
        run = await controller.run(problem, **run_kwargs)
    else:
        from polisyos.core.security.tenant_context import tenant_scope

        with tenant_scope(
            None,
            tenant_id="tenant-n5-owner",
            cell_id="cell-n5-owner",
        ):
            run = await controller.run(problem, **run_kwargs)
    return run, tuple(simulation_calls)


def _assert_second_grounded_candidate_consumer_witness(
    run: GenerationCycleRun,
    simulation_calls: tuple[str, ...],
    *,
    second_candidate_id: str = "candidate_b10_grounded_alternative",
    simulation_status: str = "simulation_blocked",
) -> None:
    """Assert cycle selection, consumer dispatch, blocker retention, and no fabricated value."""

    first_candidate_id = "candidate_b10_high_proxy_missing_input"
    cycle = run.cycles[0]
    assert cycle.selected_candidate_ref == second_candidate_id, (
        "B10 second-grounded consumer witness: selection reverted to the original top candidate."
    )
    assert cycle.candidate_ids == (first_candidate_id, second_candidate_id)
    assert simulation_calls == (second_candidate_id,)
    assert cycle.grounding.candidate_id == second_candidate_id
    assert cycle.simulation.candidate_id == second_candidate_id
    assert cycle.simulation.status == simulation_status
    if simulation_status == "joint_simulated":
        assert cycle.simulation.simulation_result_ref is not None

    first_summary = next(
        summary for summary in run.candidate_summaries if summary.candidate_id == first_candidate_id
    )
    assert first_summary.grounding_status == "grounding_gap"
    assert first_summary.grounding_issue_codes == ("missing_required_input:owner_panel",)
    assert first_summary.current_valid is False
    assert first_summary.value_ref is None
    assert first_summary.value_decision_grade is None

    second_summary = next(
        summary
        for summary in run.candidate_summaries
        if summary.candidate_id == second_candidate_id
    )
    assert second_summary.grounding_status == "current_valid"
    assert cycle.value_port.status == "value_pending_n8"
    assert cycle.value_port.value_ref is None
    assert cycle.value_port.decision_grade is None
    assert cycle.value_port.value_receipt is None
    assert all(summary.value_ref is None for summary in run.candidate_summaries)


@pytest.mark.asyncio
async def test_b10_second_grounded_candidate_is_evaluated_with_first_blocker_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real N6 consumer evaluates a grounded alternate through owner-built N5."""

    witness = _owner_program_graph_n5_witness(
        tmp_path,
        income_values=(1000.0, 2000.0),
    )
    try:
        second_candidate_id = str(witness.candidate.candidate_id)
        run, simulation_calls = await _run_competing_candidate_grounding_cycle(
            second_candidate_is_current=True,
            repo_root=tmp_path,
            owner_witness=witness,
        )
        _assert_second_grounded_candidate_consumer_witness(
            run,
            simulation_calls,
            second_candidate_id=second_candidate_id,
            simulation_status="joint_simulated",
        )

        simulation_ref = run.cycles[0].simulation.simulation_result_ref
        assert simulation_ref is not None
        from polisyos.core.security.tenant_context import tenant_scope

        with tenant_scope(
            None,
            tenant_id="tenant-n5-owner",
            cell_id="cell-n5-owner",
        ):
            persisted_simulation = generation_cycle_module.load_joint_simulation_result(
                simulation_ref,
                store=witness.store,
                expected_world_model_record_content_hash=(
                    witness.context.world_model_record.content_hash
                ),
            )
        assert (
            persisted_simulation.world_model_record_content_hash
            == witness.context.world_model_record.content_hash
        )

        with monkeypatch.context() as removed_property:

            def _revert_to_original_top_candidate(**selection_inputs: Any) -> object:
                return selection_inputs["fallback"]

            removed_property.setattr(
                generation_cycle_module,
                "_grounded_candidate_for_evaluation",
                _revert_to_original_top_candidate,
            )
            reverted_run, reverted_calls = await _run_competing_candidate_grounding_cycle(
                second_candidate_is_current=True,
                repo_root=tmp_path,
                owner_witness=witness,
            )

        with pytest.raises(
            AssertionError,
            match="B10 second-grounded consumer witness",
        ):
            _assert_second_grounded_candidate_consumer_witness(
                reverted_run,
                reverted_calls,
                second_candidate_id=second_candidate_id,
                simulation_status="joint_simulated",
            )
        assert reverted_run.cycles[0].selected_candidate_ref == (
            "candidate_b10_high_proxy_missing_input"
        )
        assert reverted_calls == ("candidate_b10_high_proxy_missing_input",)
    finally:
        witness.store.close()


@pytest.mark.asyncio
async def test_b10_no_eligible_grounding_falls_back_with_typed_blocker_and_pending_value(
    tmp_path: Path,
) -> None:
    """When all candidates are blocked, retain the original selection without inventing value."""

    run, simulation_calls = await _run_competing_candidate_grounding_cycle(
        second_candidate_is_current=False,
        repo_root=tmp_path,
    )

    cycle = run.cycles[0]
    assert cycle.candidate_ids == (
        "candidate_b10_high_proxy_missing_input",
        "candidate_b10_grounded_alternative",
    )
    assert cycle.selected_candidate_ref == ("candidate_b10_high_proxy_missing_input")
    assert simulation_calls == ("candidate_b10_high_proxy_missing_input",)
    assert cycle.grounding.status == "grounding_gap"
    assert cycle.grounding.issue_codes == ("missing_required_input:owner_panel",)
    assert cycle.value_port.status == "value_pending_n8"
    assert cycle.value_port.value_ref is None
    assert cycle.value_port.value_receipt is None
    assert all(summary.value_ref is None for summary in run.candidate_summaries)


def test_production_n9_port_is_canonical_and_contract_fake_remains_available() -> None:
    """Production cannot route around identity admission; test fakes stay scoped."""

    class _RecordingPort:
        def __init__(self) -> None:
            self.call_count = 0

        def __call__(
            self,
            *,
            summaries: Any,
            problem: DesignProblem,
        ) -> PromotionPortObservation:
            del summaries, problem
            self.call_count += 1
            return PromotionPortObservation(
                status="not_promoted",
                reason="contract_fake_called",
            )

    fake = _RecordingPort()
    with pytest.raises(
        ValueError,
        match="production_promotion_port_must_be_container_derived",
    ):
        GenerationCycleController(promotion_port=fake)  # type: ignore[arg-type]

    production = GenerationCycleController()
    assert isinstance(production._promotion_port, CanonicalN9PromotionPort)
    # Exercise the runtime invariant as well as the constructor boundary.
    production._promotion_port = fake  # type: ignore[assignment]
    blocked = production._promote_completed_generation(
        summaries=(),
        problem=_problem("production_port_mutation_probe"),
        deployment_identity=None,
    )
    assert blocked.reason == "epoch_validity_refused:production_promotion_port_not_canonical"
    assert fake.call_count == 0

    contract_testing = GenerationCycleController(
        promotion_port=fake,  # type: ignore[arg-type]
        authority_scope="contract_testing",
    )
    allowed = contract_testing._promote_completed_generation(
        summaries=(),
        problem=_problem("contract_fake_control"),
        deployment_identity=None,
    )
    assert allowed.reason == "contract_fake_called"
    assert fake.call_count == 1


def test_contract_testing_source_uses_explicit_local_store_control(tmp_path: Path) -> None:
    """The custody rule keeps explicit local contract testing demonstrable."""
    store = FileSystemCAS(tmp_path / "contract-source-cas")
    controller = GenerationCycleController(
        repo_root=tmp_path,
        artifact_store=store,
        authority_scope="contract_testing",
    )

    controller._begin_source_run("generation_cycle_contract_store_control")

    assert controller._source_repository is not None
    assert controller._source_repository.store is store


def test_production_source_without_runtime_store_issues_no_recomputed_receipt(
    tmp_path: Path,
) -> None:
    """Missing source custody never emits a receipt that claims replay took place."""
    controller = GenerationCycleController(repo_root=tmp_path)

    controller._begin_source_run("generation_cycle_missing_store_control")
    receipt = controller._source_preservation_receipt()

    assert controller._source_repository is None
    assert receipt is None
    assert controller._source_issues == ["source_store_unavailable"]
    assert not (tmp_path / ".polisyos" / "runtime" / "generation_source").exists()


class _MixedBindingAndDispositionPort:
    """Return one bound candidate and one honest non-binding CGF row."""

    async def __call__(
        self,
        problem: DesignProblem,
        *,
        cycle_index: int,
    ) -> _GenerationResult:
        del cycle_index
        problem_ref = gy_content_hash(problem.model_dump(mode="json"))
        candidate = _Candidate(
            candidate_id="candidate_mixed_bound",
            atom=_Atom(
                "candidate_mixed_bound",
                "sha256:" + "8" * 64,
                problem_frame_ref=problem_ref,
            ),
            diversity_key=("grant", "firms", "mixed", "bound"),
        )
        return _GenerationResult(
            status="generated",
            candidates=(candidate,),
            surrogate_rankings=(
                _Ranking(
                    candidate_id=candidate.candidate_id,
                    score=0.9,
                    voi_estimate=0.2,
                ),
            ),
            grounding_dispositions=(
                _GroundingDisposition(
                    proposal_id="gy_n4.bound",
                    candidate_id=candidate.candidate_id,
                    raw_candidate_hash="sha256:" + "9" * 64,
                    disposition="shadow_bound",
                    selected_relation="exact",
                    shadow_atom_content_hash=candidate.atom.content_hash,
                ),
                _GroundingDisposition(
                    proposal_id="gy_n4.unbound",
                    candidate_id=None,
                    raw_candidate_hash="sha256:" + "a" * 64,
                    disposition="novel_cg3",
                    selected_relation="novel-candidate",
                    identified_atom_id=None,
                    cg2_decision="novel_candidate",
                    cg2_reason="cg2_relation_not_bind_eligible",
                    cg3_decision="route_to_acquisition",
                    cg3_reason="cg3_candidate_unbound",
                ),
            ),
            design_problem_ref=problem_ref,
        )


@pytest.mark.asyncio
async def test_disposition_only_n4_result_never_falls_back_to_grammar() -> None:
    """A usable N4 refusal is a cycle candidate denominator, not spec absence."""

    run = await GenerationCycleController(
        generation_port=_DispositionOnlyGenerationPort(),
        value_port=PendingN8ValuePort(),
        promotion_port=_NoPromotionPort(),
        authority_scope="contract_testing",
        repo_root=REPO_ROOT,
    ).run(
        _problem("education_disposition_only"),
        budget_state=_budget(),
        min_cycles=1,
        max_cycles=1,
    )

    cycle = run.cycles[0]
    assert run.candidate_summaries[0].generation_channel == "n4_owner"
    assert cycle.selected_candidate_ref == "gy_n4.education_teaching_method"
    assert cycle.selected_candidate_content_hash == "sha256:" + "7" * 64
    assert cycle.grounding.grounding_source == "cgf_firewall"
    assert cycle.grounding.grounding_disposition == "novel_cg3"
    assert cycle.grounding.acquisition_requirement is not None
    assert cycle.grounding.acquisition_requirement.metadata["source"] == ("cgf_grounding_coverage")
    assert cycle.terminal_kind == "acquisition_required"
    assert cycle.acquisition_routing_report is not None
    report = cycle.acquisition_routing_report
    # A disposition identifies a need, but supplies no compiler-backed family.
    assert report.status == "blocked"
    assert report.basis_limitation_code == "requirement_basis_not_established"
    assert report.acquisition_records == ()
    assert report.cost_estimation_status == "not_estimated"
    assert cycle.acquisition_receipt is None
    assert cycle.terminal_kind != "a_spec_gap"
    assert "grammar_fallback" not in json.dumps(cycle.model_dump(mode="json"))


@pytest.mark.asyncio
async def test_mixed_n4_result_keeps_non_binding_disposition_in_denominator() -> None:
    """The bridge covers every disposition, not only the all-empty case."""

    run = await GenerationCycleController(
        generation_port=_MixedBindingAndDispositionPort(),
        value_port=PendingN8ValuePort(),
        promotion_port=_NoPromotionPort(),
        authority_scope="contract_testing",
        repo_root=REPO_ROOT,
    ).run(
        _problem("mixed_disposition_denominator"),
        budget_state=_budget(),
        min_cycles=1,
        max_cycles=1,
    )

    assert {summary.candidate_id for summary in run.candidate_summaries} == {
        "candidate_mixed_bound",
        "gy_n4.unbound",
    }
    assert {summary.generation_channel for summary in run.candidate_summaries} == {"n4_owner"}
    unbound = next(
        summary for summary in run.candidate_summaries if summary.candidate_id == "gy_n4.unbound"
    )
    assert unbound.content_hash == "sha256:" + "a" * 64
    assert unbound.grounding_disposition == "novel_cg3"


class _FabricatedPromotionPort:
    def __call__(self, *, summaries: Any, problem: DesignProblem) -> PromotionPortObservation:
        del problem
        return PromotionPortObservation(
            status="certified_current_valid",
            certified_candidate_ids=tuple(summary.candidate_id for summary in summaries),
            receipts=tuple(
                _n9_receipt(summary.candidate_id, consumer_promotable=True) for summary in summaries
            ),
        )


class _ShrinkingSimulationPort:
    def __call__(
        self,
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
    ) -> SimulationPortObservation:
        del problem, cycle_index
        return SimulationPortObservation(
            candidate_id=str(candidate.candidate_id),
            status="joint_simulated",
            simulation_ref="sha256:" + "6" * 64,
            k_world_ref_before="world_model_record_before",
            k_world_ref_after="world_model_record_after",
        )


def _open_world_summary(candidate_id: str = "open_world_candidate") -> CandidateSummary:
    return CandidateSummary(
        candidate_id=candidate_id,
        content_hash="sha256:" + hashlib.sha256(candidate_id.encode()).hexdigest(),
        cycle_index=0,
        proxy_score=0.2,
        voi_estimate=0.1,
        grounding_status="current_valid",
        grounding_source="cgf_firewall",
        grounding_disposition="shadow_bound",
        grounding_score=0.95,
        current_valid=True,
        value_status="value_ready",
        value_decision_grade="high",
        value_ref="sha256:" + hashlib.sha256(f"{candidate_id}:value".encode()).hexdigest(),
        front="research",
        high_proxy=False,
        low_grounding=False,
    )


class _AppointedTestEpochVerifier:
    """Test-only verifier whose receipt is still checked by the real DV owner."""

    def __init__(self, verifier_provenance_ref: core_contracts.ArtifactRef) -> None:
        self.verifier_provenance_ref = verifier_provenance_ref
        self.receipt: core_contracts.EpochTransitionVerificationReceipt | None = None

    def verify(self, **_kwargs: Any) -> core_contracts.EpochTransitionVerificationReceipt:
        assert self.receipt is not None
        return self.receipt


def _positive_epoch_admitted_batch(
    *,
    runtime: PromotionRuntime,
    problem: DesignProblem,
    summaries: tuple[CandidateSummary, ...],
) -> core_contracts.PersistedPreN9AdmittedCandidateBatch:
    """Test-only owner appointment; production remains policy-admission missing."""

    prepared = runtime._prepare_completed_generation(problem=problem, summaries=summaries)
    assert hasattr(prepared, "candidate_denominator")
    aggregate = prepared.contexts.aggregate_context
    verifier_provenance_ref = runtime.store.put_json(
        {"verifier": "appointed-test-epoch-transition-verifier"},
        ArtifactWriteOptions(
            kind="chronology.epoch_transition_verifier",
            media_type="application/json",
        ),
    )
    verifier = _AppointedTestEpochVerifier(verifier_provenance_ref)
    decision_validity = DecisionValidityService(
        runtime.store,
        epoch_transition_verifier=verifier,
    )
    admissions = []
    for ordinal, bound in enumerate(prepared.contexts.ordered_bound_members):
        subject = runtime.epoch_subject_authority.persist_for_n9(
            bound_member_ref=bound.bound_member_ref
        )
        candidate = aggregate.statement.ordered_candidate_contexts[ordinal]
        dependency_key = f"epoch::test-owner::{candidate.candidate.candidate_id}"
        envelope = core_contracts.DecisionValidityEnvelope(
            decision_lineage_key=f"test-epoch-lineage::{candidate.candidate.candidate_id}",
            policy_fingerprint=f"test-epoch-policy::{candidate.candidate.candidate_id}",
            knowledge_basis=core_contracts.DecisionBasisSection(
                dependencies=[
                    core_contracts.DecisionDependencyRef(
                        kind=core_contracts.DecisionDependencyKind.SEMANTIC_EPOCH,
                        key=dependency_key,
                        artifact_id=str(candidate.epoch_query.query_artifact_ref.artifact_id),
                    )
                ]
            ),
        )
        baseline = core_contracts.DecisionValidityEvaluation(
            decision_lineage_key=envelope.decision_lineage_key,
            status=core_contracts.DecisionValidityStatus.ACTIVE,
            dependency_keys=envelope.dependency_keys(),
        )
        packet_ref = runtime.store.put_json(
            {
                "schema_version": "3.4",
                "decision_validity_envelope": envelope.model_dump(mode="json"),
                "decision_validity_baseline": baseline.model_dump(mode="json"),
            },
            ArtifactWriteOptions(
                kind="scientist.decision_packet",
                media_type="application/json",
            ),
        )
        packet_id = str(packet_ref.artifact_id)
        decision_validity.register_decision_packet(
            packet_ref=packet_id,
            envelope=envelope,
            baseline=baseline,
        )
        transition_ref = runtime.store.put_json(
            {"candidate_id": candidate.candidate.candidate_id, "ordinal": ordinal},
            ArtifactWriteOptions(
                kind="chronology.epoch_transition",
                media_type="application/json",
            ),
        )
        transition_bytes = runtime.store.get_bytes(transition_ref.artifact_id)
        _, dependency_denominator_ref = decision_validity._resolve_epoch_target_denominator(
            dependency_keys=(dependency_key,)
        )
        adjudication_denominator_ref = gy_content_hash(
            {"candidate": candidate.candidate.candidate_id, "kind": "adjudication"}
        )
        verifier.receipt = core_contracts.EpochTransitionVerificationReceipt(
            transition_artifact_ref=transition_ref,
            transition_content_hash="sha256:" + hashlib.sha256(transition_bytes).hexdigest(),
            requested_query_context_ref=(candidate.epoch_query.native_requested_query_context_ref),
            authority_purpose="decision_validity_epoch_transition",
            verifier_provenance_ref=verifier_provenance_ref,
            dependency_keys=(dependency_key,),
            dependency_denominator_ref=dependency_denominator_ref,
            adjudication_denominator_ref=adjudication_denominator_ref,
            targets=(
                core_contracts.EpochValidityBatchTarget(
                    packet_ref=packet_id,
                    decision_lineage_key=envelope.decision_lineage_key,
                    dependency_key=dependency_key,
                    status=core_contracts.DecisionValidityStatus.STALE,
                    reason="test_epoch_advanced",
                ),
            ),
            predicate_class="independently_reconciled",
        )
        completed = decision_validity.admit_epoch_validity_batch(
            transition_artifact_ref=transition_ref,
            requested_query_context_ref=(candidate.epoch_query.native_requested_query_context_ref),
        )
        completed_evidence = decision_validity.resolve_completed_epoch_batch_evidence_by_id(
            batch_id=completed.batch_id
        )
        gate = core_contracts.EpochValidityGateReceipt(
            status="batch_completed",
            subject_ref=subject.subject_ref,
            subject_content_hash=subject.subject_content_hash,
            current_decision_packet_ref=None,
            packet_epoch_refs=(),
            current_epoch_head_refs=(candidate.epoch_query.native_requested_query_context_ref,),
            dependency_denominator_ref=completed.dependency_denominator_ref,
            adjudication_denominator_ref=completed.adjudication_denominator_ref,
            prior_completed_binding_ref=None,
            completed_batch_receipt_ref=completed_evidence.batch_receipt_ref,
            requested_query_context_ref=candidate.epoch_query.native_requested_query_context_ref,
            failure_codes=(),
        )
        gate_ref, gate_hash, _ = epoch_cascade_module._persist_model(
            store=runtime.store,
            value=gate,
            profile_record="epoch_validity_gate_receipt",
            selected_profile=False,
        )
        occurrence = runtime.context_repository.resolve_occurrence(
            occurrence_ref=bound.statement.candidate_occurrence_ref
        )
        admissions.append(
            core_contracts.PreN9AdmittedCandidate(
                aggregate_context_ref=aggregate.context_ref,
                aggregate_context_content_hash=aggregate.semantic_hash,
                bound_member_ref=bound.bound_member_ref,
                bound_member_content_hash=bound.bound_member_content_hash,
                candidate_occurrence_ref=bound.statement.candidate_occurrence_ref,
                candidate_occurrence_content_hash=core_contracts.c4_semantic_digest(
                    "candidate_occurrence", occurrence
                ),
                subject_ref=subject.subject_ref,
                subject_content_hash=subject.subject_content_hash,
                gate_evidence_ref=gate_ref,
                gate_evidence_content_hash=gate_hash,
            )
        )
    runtime.epoch_n9_evidence_resolver = (
        epoch_cascade_module.ArtifactEpochValidityN9EvidenceResolver(
            store=runtime.store,
            contexts=runtime.context_repository,
            verifier_provenance_ref=runtime.verifier_provenance_ref,
            completed_batches=decision_validity,
        )
    )
    return epoch_cascade_module.seal_pre_n9_admitted_candidate_batch(
        store=runtime.store,
        denominator=prepared.candidate_denominator,
        contexts=prepared.contexts,
        admissions=admissions,
    )


def _capture_prepared_promotion_batches(
    runtime: PromotionRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> list[PromotionRuntimeBatch | epoch_cascade_module.PromotionOwnerQueryContextNonReceipt]:
    """Capture the actual persisted owner batch crossing the controller seam."""
    prepared: list[
        PromotionRuntimeBatch | epoch_cascade_module.PromotionOwnerQueryContextNonReceipt
    ] = []
    real_prepare = runtime._prepare_completed_generation

    def _capture(
        *, problem: DesignProblem, summaries: Sequence[CandidateSummary]
    ) -> PromotionRuntimeBatch | epoch_cascade_module.PromotionOwnerQueryContextNonReceipt:
        result = real_prepare(problem=problem, summaries=summaries)
        prepared.append(result)
        return result

    monkeypatch.setattr(runtime, "_prepare_completed_generation", _capture)
    return prepared


def _record_real_qualification_consumer_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> list[core_contracts.chronology.NativeChronologyQuery]:
    """Count executions of the owner consumer, not service-method or marker reads."""

    requests: list[core_contracts.chronology.NativeChronologyQuery] = []
    real_qualify = QualificationConsumer.qualify

    def _record(
        self: QualificationConsumer,
        *,
        adapter: NativeChronologyAuthorityAdapter,
        request: core_contracts.chronology.NativeChronologyQuery,
    ) -> core_contracts.chronology.NativeChronologyQualificationResult:
        requests.append(request)
        return real_qualify(self, adapter=adapter, request=request)

    monkeypatch.setattr(QualificationConsumer, "qualify", _record)
    return requests


def _record_persisted_promotion_query_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> list[epoch_cascade_module.PersistedEpochPromotionQueryStatement]:
    """Capture the exact persisted query object rehydrated by the pre-N9 gate."""
    statements: list[epoch_cascade_module.PersistedEpochPromotionQueryStatement] = []
    real_read = epoch_cascade_module._read_model

    def _record_read(
        *,
        store: ArtifactStore,
        ref: core_contracts.ArtifactRef,
        model: type[epoch_cascade_module._StrictModel],
        kind: str | None = None,
        profile_record: str | None = None,
    ) -> epoch_cascade_module._StrictModel:
        result = real_read(
            store=store,
            ref=ref,
            model=model,
            kind=kind,
            profile_record=profile_record,
        )
        if model is epoch_cascade_module.PersistedEpochPromotionQueryStatement:
            assert isinstance(result, epoch_cascade_module.PersistedEpochPromotionQueryStatement)
            statements.append(result)
        return result

    monkeypatch.setattr(epoch_cascade_module, "_read_model", _record_read)
    return statements


def _persisted_promotion_epoch_qualification(
    runtime: PromotionRuntime,
    prepared: PromotionRuntimeBatch,
) -> tuple[
    core_contracts.chronology.NativeChronologyQuery,
    core_contracts.chronology.NativeChronologyPolicyResolutionFailed,
]:
    """Read the exact candidate-bound query statement from the runtime CAS."""
    evidence = prepared.contexts.aggregate_context.statement.ordered_candidate_contexts[0]
    statement = epoch_cascade_module._read_model(
        store=runtime.store,
        ref=evidence.epoch_query.query_artifact_ref,
        model=epoch_cascade_module.PersistedEpochPromotionQueryStatement,
        profile_record="epoch_query_evidence",
    )
    assert isinstance(statement, epoch_cascade_module.PersistedEpochPromotionQueryStatement)
    qualification = statement.qualification_result
    assert isinstance(
        qualification, core_contracts.chronology.NativeChronologyPolicyResolutionFailed
    )
    assert isinstance(
        qualification.failure, core_contracts.chronology.PolicyAdmissionMissingFailure
    )
    return qualification.query, qualification


def _n9_negative_route_is_proven(
    result: PromotionPortObservation | None,
    *,
    consumer_queries: list[core_contracts.chronology.NativeChronologyQuery],
    persisted_query: core_contracts.chronology.NativeChronologyQuery | None,
    persisted_result: core_contracts.chronology.NativeChronologyPolicyResolutionFailed | None,
    gate_statement: epoch_cascade_module.PersistedEpochPromotionQueryStatement | None,
    n9_called: bool,
) -> bool:
    """Require persisted refusal plus two real same-query consumer executions."""
    if (
        result is None
        or persisted_query is None
        or persisted_result is None
        or not isinstance(
            gate_statement, epoch_cascade_module.PersistedEpochPromotionQueryStatement
        )
    ):
        return False
    if not isinstance(
        persisted_result,
        core_contracts.chronology.NativeChronologyPolicyResolutionFailed,
    ) or not isinstance(
        persisted_result.failure,
        core_contracts.chronology.PolicyAdmissionMissingFailure,
    ):
        return False
    if not isinstance(
        gate_statement.qualification_result,
        core_contracts.chronology.NativeChronologyPolicyResolutionFailed,
    ) or not isinstance(
        gate_statement.qualification_result.failure,
        core_contracts.chronology.PolicyAdmissionMissingFailure,
    ):
        return False
    gate_qualification = gate_statement.qualification_result
    gate_observations = getattr(result, "pre_n9_open_world_gates", ())
    if len(gate_observations) != 1:
        return False
    gate_projection = OpenWorldRiskPromotionGate.model_validate(gate_observations[0].gate_payload)
    return (
        result.status == "not_promoted"
        and result.reason == "epoch_validity_refused:policy_admission_missing"
        and result.receipts == ()
        and result.certified_candidate_ids == ()
        and gate_qualification.query == persisted_query
        and gate_qualification == persisted_result
        and gate_projection.status == "not_established"
        and gate_projection.limitation_code == "deployment_scope_not_established"
        and len(consumer_queries) == 2
        and consumer_queries[0] == persisted_query
        and consumer_queries[1] is gate_qualification.query
        and not n9_called
    )


def test_core_generation_controller_cannot_bypass_epoch_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The controller persists the owner query, freshly requalifies it, and blocks N9."""

    class _ForbiddenN9:
        called = False

        def __call__(
            self,
            *,
            admitted_batch: core_contracts.PersistedPreN9AdmittedCandidateBatch,
            problem: DesignProblem,
        ) -> PromotionPortObservation:
            del admitted_batch, problem
            self.called = True
            raise AssertionError("N9 must not run without an admitted epoch policy")

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    consumer_queries = _record_real_qualification_consumer_calls(monkeypatch)
    persisted_query_reads = _record_persisted_promotion_query_reads(monkeypatch)
    prepared_batches = _capture_prepared_promotion_batches(runtime, monkeypatch)
    n9 = _ForbiddenN9()
    controller = GenerationCycleController(
        promotion_runtime=runtime,
        promotion_port=n9,
        authority_scope="contract_testing",
    )

    result = controller._promote_completed_generation(
        summaries=(_open_world_summary(),),
        problem=_problem("epoch_gate_negative_path"),
    )

    assert len(prepared_batches) == 1
    prepared = prepared_batches[0]
    assert isinstance(prepared, PromotionRuntimeBatch)
    gate_statements = tuple(persisted_query_reads)
    persisted_query, persisted_result = _persisted_promotion_epoch_qualification(runtime, prepared)
    assert len(gate_statements) == 1
    assert _n9_negative_route_is_proven(
        result,
        consumer_queries=consumer_queries,
        persisted_query=persisted_query,
        persisted_result=persisted_result,
        gate_statement=gate_statements[0],
        n9_called=n9.called,
    )


def test_n9_route_rejects_marker_only_replay_without_fresh_gate_qualification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same persisted failure markers cannot stand in for owner requalification."""

    class _ForbiddenN9:
        called = False

        def __call__(
            self,
            *,
            admitted_batch: core_contracts.PersistedPreN9AdmittedCandidateBatch,
            problem: DesignProblem,
        ) -> PromotionPortObservation:
            del admitted_batch, problem
            self.called = True
            raise AssertionError("N9 must not run without an admitted epoch policy")

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    consumer_queries = _record_real_qualification_consumer_calls(monkeypatch)
    persisted_query_reads = _record_persisted_promotion_query_reads(monkeypatch)
    prepared_batches = _capture_prepared_promotion_batches(runtime, monkeypatch)
    service_requests: list[core_contracts.chronology.NativeChronologyQuery] = []
    cached: list[
        tuple[
            core_contracts.chronology.NativeChronologyQuery,
            core_contracts.chronology.NativeChronologyQualificationResult,
        ]
    ] = []
    real_service_qualify = runtime.semantic_epoch_service.qualify_chronology_query

    def _return_persisted_marker_only(
        *, query: core_contracts.chronology.NativeChronologyQuery
    ) -> core_contracts.chronology.NativeChronologyQualificationResult:
        service_requests.append(query)
        if not cached:
            result = real_service_qualify(query=query)
            cached.append((query, result))
            return result
        assert query == cached[0][0]
        return cached[0][1]

    monkeypatch.setattr(
        runtime.semantic_epoch_service,
        "qualify_chronology_query",
        _return_persisted_marker_only,
    )
    n9 = _ForbiddenN9()
    controller = GenerationCycleController(
        promotion_runtime=runtime,
        promotion_port=n9,
        authority_scope="contract_testing",
    )

    result = controller._promote_completed_generation(
        summaries=(_open_world_summary(),),
        problem=_problem("epoch_gate_marker_only_control"),
    )

    assert len(prepared_batches) == 1
    prepared = prepared_batches[0]
    assert isinstance(prepared, PromotionRuntimeBatch)
    gate_statements = tuple(persisted_query_reads)
    persisted_query, persisted_result = _persisted_promotion_epoch_qualification(runtime, prepared)
    assert service_requests == [persisted_query, persisted_query]
    assert persisted_query == cached[0][0]
    assert isinstance(
        persisted_result,
        core_contracts.chronology.NativeChronologyPolicyResolutionFailed,
    )
    assert isinstance(
        persisted_result.failure,
        core_contracts.chronology.PolicyAdmissionMissingFailure,
    )
    # The visible refusal and all persisted markers match the baseline, but the
    # second call only replays the stored object: the real owner consumer ran once.
    assert result.status == "not_promoted"
    assert result.reason == "epoch_validity_refused:policy_admission_missing"
    assert len(consumer_queries) == 1
    assert n9.called is False
    assert not _n9_negative_route_is_proven(
        result,
        consumer_queries=consumer_queries,
        persisted_query=persisted_query,
        persisted_result=persisted_result,
        gate_statement=gate_statements[0] if len(gate_statements) == 1 else None,
        n9_called=n9.called,
    )


def test_n9_route_rejects_service_without_configure_delegation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A service object alone cannot replace configure-time owner and gate wiring."""

    class _ForbiddenN9:
        called = False

        def __call__(
            self,
            *,
            admitted_batch: core_contracts.PersistedPreN9AdmittedCandidateBatch,
            problem: DesignProblem,
        ) -> PromotionPortObservation:
            del admitted_batch, problem
            self.called = True
            raise AssertionError("N9 must not run without an admitted epoch policy")

    def _keep_only_service_attribute(
        self: PromotionRuntime,
        *,
        semantic_epoch_service: SemanticEpochService,
    ) -> None:
        # Keep the service/type/name markers but remove its delegation to both
        # persisted query owner and pre-N9 gate.
        self.semantic_epoch_service = semantic_epoch_service

    with monkeypatch.context() as patch:
        patch.setattr(
            PromotionRuntime, "configure_semantic_epoch_service", _keep_only_service_attribute
        )
        runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))

    assert hasattr(runtime.semantic_epoch_service, "qualify_chronology_query")
    consumer_queries: list[core_contracts.chronology.NativeChronologyQuery] = []
    persisted_query_reads = _record_persisted_promotion_query_reads(monkeypatch)
    n9 = _ForbiddenN9()
    controller = GenerationCycleController(
        promotion_runtime=runtime,
        promotion_port=n9,
        authority_scope="contract_testing",
    )

    result = controller._promote_completed_generation(
        summaries=(_open_world_summary(),),
        problem=_problem("epoch_gate_delegation_removed_control"),
    )

    assert result.status == "not_promoted"
    assert result.reason == "epoch_validity_refused:epoch_validity_owner_not_established"
    assert persisted_query_reads == []
    assert n9.called is False
    assert not _n9_negative_route_is_proven(
        result,
        consumer_queries=consumer_queries,
        persisted_query=None,
        persisted_result=None,
        gate_statement=None,
        n9_called=n9.called,
    )


def test_empty_pre_n9_open_world_observation_does_not_change_existing_wire_shape() -> None:
    """The new replay carrier must not alter unrelated promotion-port payloads."""

    payload = PromotionPortObservation().model_dump(mode="json")

    assert "pre_n9_open_world_gates" not in payload


def test_gate_derives_query_context_from_owner_context_not_controller(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stored failure-code markers cannot replace a fresh service result."""

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem("gate_owner_query_context")
    prepared = runtime._prepare_completed_generation(
        problem=problem,
        summaries=(_open_world_summary("gate_owner_query_context_candidate"),),
    )
    assert hasattr(prepared, "contexts")
    bound = prepared.contexts.ordered_bound_members[0]
    subject = runtime.epoch_subject_authority.persist_for_n9(
        bound_member_ref=bound.bound_member_ref
    )
    epoch_query = prepared.contexts.aggregate_context.statement.ordered_candidate_contexts[
        0
    ].epoch_query
    statement = epoch_cascade_module._read_model(
        store=runtime.store,
        ref=epoch_query.query_artifact_ref,
        model=epoch_cascade_module.PersistedEpochPromotionQueryStatement,
        profile_record="epoch_query_evidence",
    )
    assert isinstance(
        statement,
        epoch_cascade_module.PersistedEpochPromotionQueryStatement,
    )
    stored = statement.qualification_result
    substituted_query = stored.query.model_copy(
        update={
            "requested_query_context_ref": "sha256:"
            + hashlib.sha256(b"controller-substitution").hexdigest()
        }
    )
    monkeypatch.setattr(
        runtime.semantic_epoch_service,
        "qualify_chronology_query",
        lambda **_kwargs: stored.model_copy(update={"query": substituted_query}),
    )

    result = runtime.epoch_validity_gate.reconcile_before_n9(subject_ref=subject.subject_ref)

    assert isinstance(result, core_contracts.EpochValidityGateNonReceipt)
    assert result.code == "epoch_validity_subject_unresolved"
    assert epoch_query.qualification_failure_codes == ("policy_admission_missing",)


def test_first_decision_uses_candidate_subject_without_fabricated_prior_packet(
    tmp_path: Path,
) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    prepared = runtime._prepare_completed_generation(
        problem=_problem("epoch_gate_first_decision"),
        summaries=(_open_world_summary("first_decision_candidate"),),
    )
    assert hasattr(prepared, "contexts")
    bound = prepared.contexts.ordered_bound_members[0]
    persisted = runtime.epoch_subject_authority.persist_for_n9(
        bound_member_ref=bound.bound_member_ref
    )
    payload = canon.from_canonical_bytes(runtime.store.get_bytes(persisted.subject_ref.artifact_id))
    subject = core_contracts.PreN9EpochValiditySubjectStatement.model_validate(payload)

    assert subject.current_decision_packet_ref is None
    assert subject.packet_epoch_refs == ()
    assert subject.bound_member_ref == bound.bound_member_ref


def test_owr_and_epoch_gate_bind_identical_owner_context_ref(tmp_path: Path) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem("identical_owner_context")
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(_open_world_summary("identical_context_candidate"),),
    )
    row = admitted.ordered_admissions[0]
    aggregate = runtime.context_repository.resolve_verified(context_ref=row.aggregate_context_ref)
    assert hasattr(aggregate, "statement")
    epoch = runtime.epoch_n9_evidence_resolver.resolve_verified(
        admission=row,
        expected_design_problem_ref=aggregate.statement.design_problem_binding_ref,
    )
    open_world = runtime.open_world_authority.prepare_verified_projection(
        bound_member_ref=row.bound_member_ref
    )

    assert isinstance(epoch, core_contracts.EpochValidityN9Projection)
    assert isinstance(open_world, VerifiedOpenWorldRiskVector)
    assert epoch.owner_query_context_ref == open_world.aggregate_context_ref
    assert (
        epoch.owner_query_context_content_hash == open_world.vector.aggregate_context_content_hash
    )


def test_canonical_n9_resolves_sealed_epoch_gate_evidence(tmp_path: Path) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem("sealed_epoch_gate")
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(_open_world_summary("sealed_epoch_candidate"),),
    )
    row = admitted.ordered_admissions[0]
    aggregate = runtime.context_repository.resolve_verified(context_ref=row.aggregate_context_ref)

    projection = runtime.epoch_n9_evidence_resolver.resolve_verified(
        admission=row,
        expected_design_problem_ref=aggregate.statement.design_problem_binding_ref,
    )

    assert isinstance(projection, core_contracts.EpochValidityN9Projection)
    assert projection.subject_ref == row.subject_ref
    assert projection.gate_receipt_ref == row.gate_evidence_ref
    assert projection.predicate_class == "independently_reconciled"


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "reordered"])
def test_pre_n9_admission_batch_is_an_exact_ordered_denominator(
    tmp_path: Path,
    mutation: str,
) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=_problem(f"admission_denominator_{mutation}"),
        summaries=(
            _open_world_summary(f"admission_{mutation}_a"),
            _open_world_summary(f"admission_{mutation}_b"),
        ),
    )
    denominator_statement = runtime.context_repository.resolve_denominator(
        denominator_ref=admitted.candidate_denominator_ref
    )
    denominator = epoch_cascade_module.PersistedPromotionCandidateDenominator(
        denominator_ref=admitted.candidate_denominator_ref,
        denominator_content_hash=admitted.candidate_denominator_content_hash,
        statement=denominator_statement,
    )
    aggregate = runtime.context_repository.resolve_verified(
        context_ref=admitted.aggregate_context_ref
    )
    assert hasattr(aggregate, "statement")
    contexts = epoch_cascade_module.PersistedPromotionContextBatch(
        aggregate_context=aggregate,
        ordered_bound_members=tuple(
            runtime.context_repository.resolve_bound_member(bound_member_ref=row.bound_member_ref)
            for row in admitted.ordered_admissions
        ),
    )
    rows = admitted.ordered_admissions
    changed = {
        "missing": rows[:-1],
        "duplicate": (rows[0], rows[0]),
        "reordered": tuple(reversed(rows)),
    }[mutation]

    with pytest.raises(ValueError, match="epoch_validity_admission_denominator_mismatch"):
        epoch_cascade_module.seal_pre_n9_admitted_candidate_batch(
            store=runtime.store,
            denominator=denominator,
            contexts=contexts,
            admissions=changed,
        )


def test_pre_n9_batch_rejects_shaped_denominator_hash(tmp_path: Path) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem("shaped_denominator_hash")
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(_open_world_summary("shaped_denominator_hash_candidate"),),
    )
    changed = admitted.model_copy(
        update={"candidate_denominator_content_hash": "sha256:" + "f" * 64}
    )
    changed = changed.model_copy(
        update={
            "batch_content_hash": core_contracts.c4_semantic_digest(
                "pre_n9_admitted_candidate_batch", changed
            )
        }
    )

    with pytest.raises(
        ValueError,
        match="pre_n9_admitted_batch_denominator_binding_mismatch",
    ):
        CanonicalN9PromotionPort(
            promotion_runtime=runtime,
            epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
            repo_root=REPO_ROOT,
        )(
            admitted_batch=changed,
            problem=problem,
            deployment_identity=_canonical_loaded_deployment_identity(),
        )


def test_positive_epoch_gate_cannot_carry_failure_codes(tmp_path: Path) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=_problem("positive_gate_failure_code"),
        summaries=(_open_world_summary("positive_gate_failure_code_candidate"),),
    )
    row = admitted.ordered_admissions[0]
    gate = epoch_cascade_module._read_model(
        store=runtime.store,
        ref=row.gate_evidence_ref,
        model=core_contracts.EpochValidityGateReceipt,
        profile_record="epoch_validity_gate_receipt",
    )
    payload = gate.model_dump(mode="json")
    payload["failure_codes"] = ["caller_shaped_positive"]

    with pytest.raises(ValueError, match="epoch_validity_positive_status_has_failure_codes"):
        core_contracts.EpochValidityGateReceipt.model_validate(payload)


def test_completed_epoch_receipt_bytes_are_reloaded_before_n9(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem("tampered_completed_epoch_receipt")
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(_open_world_summary("tampered_completed_epoch_candidate"),),
    )
    row = admitted.ordered_admissions[0]
    aggregate = runtime.context_repository.resolve_verified(context_ref=row.aggregate_context_ref)
    gate = epoch_cascade_module._read_model(
        store=runtime.store,
        ref=row.gate_evidence_ref,
        model=core_contracts.EpochValidityGateReceipt,
        profile_record="epoch_validity_gate_receipt",
    )
    assert gate.completed_batch_receipt_ref is not None
    completed_id = gate.completed_batch_receipt_ref.artifact_id
    real_get_bytes = runtime.store.get_bytes
    tamper_hits: list[object] = []

    def _tamper_completed_receipt(artifact_ref_or_id):
        observed_id = getattr(artifact_ref_or_id, "artifact_id", artifact_ref_or_id)
        if observed_id == completed_id:
            tamper_hits.append(observed_id)
            return b'{"forged":"completed-receipt"}'
        return real_get_bytes(artifact_ref_or_id)

    monkeypatch.setattr(runtime.store, "get_bytes", _tamper_completed_receipt)
    result = runtime.epoch_n9_evidence_resolver.resolve_verified(
        admission=row,
        expected_design_problem_ref=aggregate.statement.design_problem_binding_ref,
    )

    assert tamper_hits, "the selected completed-receipt bytes were never corrupted"
    assert isinstance(result, core_contracts.EpochValidityGateNonReceipt)
    assert result.code == "epoch_validity_gate_evidence_unresolved"


def test_completed_epoch_transition_bytes_are_reloaded_before_n9(
    tmp_path: Path,
) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem("tampered_completed_epoch_transition")
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(_open_world_summary("tampered_completed_transition_candidate"),),
    )
    row = admitted.ordered_admissions[0]
    aggregate = runtime.context_repository.resolve_verified(context_ref=row.aggregate_context_ref)
    gate = epoch_cascade_module._read_model(
        store=runtime.store,
        ref=row.gate_evidence_ref,
        model=core_contracts.EpochValidityGateReceipt,
        profile_record="epoch_validity_gate_receipt",
    )
    assert gate.completed_batch_receipt_ref is not None
    completed_owner = runtime.epoch_n9_evidence_resolver._completed_batches
    assert completed_owner is not None
    completed = completed_owner.resolve_completed_epoch_batch_evidence(
        batch_receipt_ref=gate.completed_batch_receipt_ref
    )
    transition_blob, _ = runtime.store._paths(completed.receipt.transition_artifact_ref.artifact_id)
    transition_blob.write_bytes(b'{"forged":"transition"}')

    result = runtime.epoch_n9_evidence_resolver.resolve_verified(
        admission=row,
        expected_design_problem_ref=aggregate.statement.design_problem_binding_ref,
    )

    assert isinstance(result, core_contracts.EpochValidityGateNonReceipt)
    assert result.code == "epoch_validity_gate_evidence_unresolved"


def test_missing_or_mutated_owner_context_freezes_n9(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "owner-cas"))
    foreign_runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "foreign-cas"))
    problem = _problem("authentic_second_owner_context")
    summary = _open_world_summary("authentic_second_context_candidate")
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(summary,),
    )
    foreign = _positive_epoch_admitted_batch(
        runtime=foreign_runtime,
        problem=problem,
        summaries=(summary, _open_world_summary("foreign_denominator_extra_candidate")),
    )
    foreign_export = tmp_path / "foreign-owner-context"
    foreign_runtime.store.export_subgraph(
        foreign_runtime.store.iter_artifact_ids(),
        foreign_export,
        compress=False,
    )
    imported = runtime.store.import_subgraph(foreign_export, verify_integrity=True)
    assert imported.imported_artifacts > 0
    foreign_first = foreign.ordered_admissions[0]
    assert runtime.store.verify(foreign_first.aggregate_context_ref.artifact_id).ok
    assert runtime.store.verify(foreign_first.bound_member_ref.artifact_id).ok
    foreign_aggregate = runtime.context_repository.resolve_verified(
        context_ref=foreign_first.aggregate_context_ref
    )
    assert hasattr(foreign_aggregate, "statement")
    assert foreign_aggregate.semantic_hash == foreign_first.aggregate_context_content_hash
    foreign_member = runtime.context_repository.resolve_bound_member(
        bound_member_ref=foreign_first.bound_member_ref
    )
    assert foreign_member.bound_member_content_hash == foreign_first.bound_member_content_hash
    first = admitted.ordered_admissions[0].model_copy(
        update={
            "aggregate_context_ref": foreign_first.aggregate_context_ref,
            "aggregate_context_content_hash": foreign_first.aggregate_context_content_hash,
            "bound_member_ref": foreign_first.bound_member_ref,
            "bound_member_content_hash": foreign_first.bound_member_content_hash,
        }
    )
    changed = admitted.model_copy(update={"ordered_admissions": (first,)})
    changed = changed.model_copy(
        update={
            "batch_content_hash": core_contracts.c4_semantic_digest(
                "pre_n9_admitted_candidate_batch",
                changed,
            )
        }
    )

    result = CanonicalN9PromotionPort(
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )(
        admitted_batch=changed,
        problem=problem,
        deployment_identity=_canonical_loaded_deployment_identity(),
    )

    assert result.status == "not_promoted"
    assert result.reason == "epoch_validity_refused:epoch_validity_gate_evidence_unresolved"


def test_old_packet_after_prior_head_advance_requires_validity_batch(
    tmp_path: Path,
) -> None:
    """Absent owner authority can never relabel an authentic old subject current."""

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    prepared = runtime._prepare_completed_generation(
        problem=_problem("authentic_old_subject"),
        summaries=(_open_world_summary("authentic_old_candidate"),),
    )
    bound = prepared.contexts.ordered_bound_members[0]
    persisted = runtime.epoch_subject_authority.persist_for_n9(
        bound_member_ref=bound.bound_member_ref
    )
    subject = epoch_cascade_module._read_model(
        store=runtime.store,
        ref=persisted.subject_ref,
        model=core_contracts.PreN9EpochValiditySubjectStatement,
        profile_record="pre_n9_epoch_subject",
    )
    old_subject = subject.model_copy(
        update={
            "current_decision_packet_ref": runtime.verifier_provenance_ref,
            "packet_epoch_refs": ("sha256:" + hashlib.sha256(b"authentic-old-epoch").hexdigest(),),
        }
    )
    old_ref, _, _ = epoch_cascade_module._persist_model(
        store=runtime.store,
        value=old_subject,
        profile_record="pre_n9_epoch_subject",
        selected_profile=False,
    )

    result = runtime.epoch_validity_gate.reconcile_before_n9(subject_ref=old_ref)

    assert isinstance(result, core_contracts.EpochValidityGateNonReceipt)
    assert result.code == "policy_admission_missing"


def test_admitted_n9_batch_rejects_another_problem_before_any_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh ledger for a revised problem cannot reuse yesterday's admissions."""
    original = _problem("revised_problem")
    other = original.model_copy(
        update={"problem_statement": original.problem_statement + " Revised."}
    )
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=original,
        summaries=(_open_world_summary(),),
    )

    def forbidden_context(*_args: Any) -> Any:
        pytest.fail("mismatched problem reached context preparation")

    port = CanonicalN9PromotionPort(
        promotion_runtime=runtime, context_provider=forbidden_context, repo_root=REPO_ROOT
    )

    def forbidden_ledger(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("mismatched problem reached the production ledger")

    monkeypatch.setattr(port, "_open_confidence_ledger_session", forbidden_ledger)
    with pytest.raises(ValueError, match="pre_n9_admitted_batch_problem_mismatch"):
        port(
            admitted_batch=admitted,
            problem=other,
            deployment_identity=_canonical_loaded_deployment_identity(),
        )
    session = contract._OneShotVerificationSessionFactory(REPO_ROOT, tmp_path / "verification")(
        other, ()
    )
    with pytest.raises(ValueError, match="pre_n9_admitted_batch_problem_mismatch"):
        port._replay_admitted_batch_for_verification(
            admitted_batch=admitted,
            problem=other,
            confidence_ledger_session=session,
        )


def test_post_n9_packet_binds_exact_subject_and_gate_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Isolated N9 replay binds the exact owner handles without granting authority."""

    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem(f"post_n9_exact_epoch_binding_{uuid4().hex}")
    admitted = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(_open_world_summary("post_n9_exact_epoch_candidate"),),
    )
    admission = admitted.ordered_admissions[0]
    receipt, _session = _verify_open_world_batch(runtime, problem, admitted, tmp_path)
    projection = receipt.owner_projection.epoch_validity_projection

    assert projection is not None
    assert (
        projection.owner_query_context_ref,
        projection.owner_query_context_content_hash,
        projection.bound_member_ref,
        projection.bound_member_content_hash,
        projection.candidate_occurrence_ref,
        projection.candidate_occurrence_content_hash,
        projection.subject_ref,
        projection.subject_content_hash,
        projection.gate_receipt_ref,
        projection.gate_receipt_content_hash,
    ) == (
        admission.aggregate_context_ref,
        admission.aggregate_context_content_hash,
        admission.bound_member_ref,
        admission.bound_member_content_hash,
        admission.candidate_occurrence_ref,
        admission.candidate_occurrence_content_hash,
        admission.subject_ref,
        admission.subject_content_hash,
        admission.gate_evidence_ref,
        admission.gate_evidence_content_hash,
    )
    subject = epoch_cascade_module._read_model(
        store=runtime.store,
        ref=projection.subject_ref,
        model=core_contracts.PreN9EpochValiditySubjectStatement,
        profile_record="pre_n9_epoch_subject",
    )
    gate = epoch_cascade_module._read_model(
        store=runtime.store,
        ref=projection.gate_receipt_ref,
        model=core_contracts.EpochValidityGateReceipt,
        profile_record="epoch_validity_gate_receipt",
    )
    assert gate.subject_ref == projection.subject_ref
    assert gate.subject_content_hash == projection.subject_content_hash
    assert gate.completed_batch_receipt_ref is not None
    assert subject.owner_query_context_ref == projection.owner_query_context_ref
    resolved = runtime.epoch_n9_evidence_resolver.resolve_projection_verified(
        projection=projection,
        expected_problem_content_hash=(
            receipt.owner_projection.design_problem_binding.problem_content_hash
        ),
    )
    assert resolved == projection

    foreign_runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "foreign-cas"))
    second = _positive_epoch_admitted_batch(
        runtime=foreign_runtime,
        problem=problem,
        summaries=(_open_world_summary("post_n9_authentic_substitute"),),
    ).ordered_admissions[0]
    foreign_export = tmp_path / "authentic-substitute"
    foreign_runtime.store.export_subgraph(
        foreign_runtime.store.iter_artifact_ids(),
        foreign_export,
        compress=False,
    )
    imported = runtime.store.import_subgraph(foreign_export, verify_integrity=True)
    assert imported.imported_artifacts > 0
    assert runtime.store.verify(second.subject_ref.artifact_id).ok
    assert runtime.store.verify(second.gate_evidence_ref.artifact_id).ok
    substituted = projection.model_copy(
        update={
            "subject_ref": second.subject_ref,
            "subject_content_hash": second.subject_content_hash,
            "gate_receipt_ref": second.gate_evidence_ref,
            "gate_receipt_content_hash": second.gate_evidence_content_hash,
        }
    )
    rejected = runtime.epoch_n9_evidence_resolver.resolve_projection_verified(
        projection=substituted,
        expected_problem_content_hash=(
            receipt.owner_projection.design_problem_binding.problem_content_hash
        ),
    )
    assert isinstance(rejected, core_contracts.EpochValidityGateNonReceipt)
    assert rejected.code == "epoch_validity_gate_evidence_unresolved"


def test_offline_epoch_projection_types_corrupt_completed_owner_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _, _, receipt, _session = _run_open_world_n9_case(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
    )
    projection = receipt.owner_projection.epoch_validity_projection
    assert projection is not None
    completed_owner = runtime.epoch_n9_evidence_resolver._completed_batches
    assert completed_owner is not None

    def corrupt_completed_owner_state(**_kwargs):
        raise RuntimeError("decision_validity_owner_state_corrupt")

    monkeypatch.setattr(
        completed_owner,
        "resolve_completed_epoch_batch_evidence",
        corrupt_completed_owner_state,
    )
    resolved = runtime.epoch_n9_evidence_resolver.resolve_projection_verified(
        projection=projection,
        expected_problem_content_hash=(
            receipt.owner_projection.design_problem_binding.problem_content_hash
        ),
    )

    assert isinstance(resolved, core_contracts.EpochValidityGateNonReceipt)
    assert resolved.code == "epoch_validity_gate_evidence_unresolved"


def _domain_problem(
    *,
    domain: str,
    region: str,
    valid_time: str,
    as_of: str,
    outcome: str,
    stakeholder_id: str,
) -> DesignProblem:
    """Build a domain-shaped problem without changing the boundary owner."""

    return _problem(f"{domain}_boundary_problem").model_copy(
        update={
            "domain": domain,
            "jurisdiction_time": JurisdictionTimeSemantics(
                region=region,
                valid_time=valid_time,
                as_of=as_of,
                policy_time=valid_time,
                data_time=valid_time,
            ),
            "stakeholders": [
                DesignStakeholder(
                    stakeholder_id=stakeholder_id,
                    name=stakeholder_id.replace("_", " ").title(),
                    role="affected_population",
                )
            ],
            "outcome_of_interest": OutcomeOfInterest(
                target_variable=outcome,
                metric_id=outcome,
                estimand="average_treatment_effect",
            ),
        }
    )


def _lane0_registry(*, domain: str, source_id: str) -> SubstrateRegistry:
    """Build one content-addressed registry with domain-shaped vocabulary."""

    registration = SubstrateRegistration(
        source_id=source_id,
        family_id=f"{domain}_causal_priors",
        layer=SubstrateLayer.L2,
        coverage=SubstrateCoverage(
            coverage_score=0.74,
            coverage_kind="lane0.causal_claim_coverage",
            coverage_rule_ref=f"lane0://{domain}/coverage",
            observation_count=7,
            metric_binding_count=3,
        ),
        trust_tier=SubstrateTrustTier(
            tier="derived_proxy",
            trust_cap=0.5,
            trust_multiplier=0.6,
            min_coverage=0.0,
            max_coverage=1.0,
            authority_ref=f"lane0://{domain}/trust",
        ),
        identification_mode="causal_prior_candidate",
        schema_regime=SubstrateSchemaRegime(
            schema_regime_id=f"{domain}_schema_v1",
            authority_ref=f"lane0://{domain}/schema",
            source_version="1",
        ),
        data_version=f"{domain}-data-v1",
        snapshot_id=f"{domain}-snapshot-v1",
        source_snapshot_id=f"{domain}-snapshot-v1",
        provenance_refs=(f"lane0://{domain}/causal-claims",),
        authority_refs=(f"lane0://{domain}/registry-owner",),
    )
    return build_substrate_registry(
        (build_substrate_registry_entry(registration),),
        producer_ref="tests.unit.runtime.quality.test_generation_cycle",
        source_catalog_refs=registration.authority_refs,
    )


def _lane0_cycle_context(
    *,
    runtime_hints: dict[str, Any] | None = None,
) -> tuple[DesignProblem, CycleSubstrateContext]:
    """Build one unseen-shape context through the canonical boundary owner."""

    problem = _domain_problem(
        domain="water_quality",
        region="dnieper_basin",
        valid_time="2021/2024",
        as_of="2026-07-12",
        outcome="nitrate_load",
        stakeholder_id="watershed_communities",
    )
    if runtime_hints is not None:
        problem = problem.model_copy(update={"runtime_hints": runtime_hints})
    registry = _lane0_registry(
        domain="water_quality",
        source_id="l2_watershed_graph:causal_edges.duckdb",
    )
    selected_hash = registry.entries[0].entry_content_hash
    world = _build_boundary_world_model_record(
        repo_root=REPO_ROOT,
        problem=problem,
        outcome="nitrate_load",
        policy_slot_ids=("nitrate_load",),
        substrate_registry=registry,
        selected_registry_entry_hashes=(selected_hash,),
    )
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    substrate_input_hash = gy_content_hash(
        {"domain": problem.domain, "registry": registry.content_hash}
    )
    binding_hash = cycle_substrate_context_binding_hash(
        design_problem_ref=problem_ref,
        domain=problem.domain,
        substrate_input_content_hash=substrate_input_hash,
        substrate_registry_content_hash=registry.content_hash,
        world_model_record_id=world.world_model_record_id,
        world_model_record_content_hash=world.content_hash,
        world_model_record_authority_status=world.authority_status,
        selected_registry_entry_hashes=(selected_hash,),
    )
    candidate = CandidateLeverEvidence(
        lever_id="riparian_buffer_width",
        instrument="water.riparian_buffer_width",
        target_concept="water.nitrate_load",
        status="candidate_unbound",
        entry_content_hash=gy_content_hash(
            {"lever": "riparian_buffer_width", "domain": "water_quality"}
        ),
        substrate_input_content_hash=substrate_input_hash,
        selected_registry_entry_hash=selected_hash,
        context_binding_hash=binding_hash,
        source_refs=("lane0://water-quality/lever",),
    )
    context = build_cycle_substrate_context(
        design_problem_ref=problem_ref,
        domain=problem.domain,
        substrate_registry=registry,
        selected_registry_entry_hashes=(selected_hash,),
        world_model_record=world,
        intervention_substrate=None,
        candidate_levers=(candidate,),
        transport_context=None,
        source_pack_content_hash=gy_content_hash("water-quality-pack"),
        substrate_input_content_hash=substrate_input_hash,
    )
    return problem, context


def _candidate_unbound_refusal(
    context: CycleSubstrateContext,
) -> InterventionLeverRefusal:
    """Bind one candidate-only lever refusal to the exact test context."""

    candidate = context.candidate_levers[0]
    payload = {
        "schema_version": "policyos.runtime.intervention_substrate_lift.v2",
        "status": "candidate_unbound",
        "operator_kind": candidate.lever_id,
        "instrument": candidate.instrument,
        "lever_id": candidate.lever_id,
        "reason_code": "knob_operator_unresolved",
        "candidate_entry_content_hash": candidate.entry_content_hash,
        "selected_registry_entry_hash": candidate.selected_registry_entry_hash,
        "substrate_input_content_hash": candidate.substrate_input_content_hash,
        "context_binding_hash": candidate.context_binding_hash,
        "substrate_registry_content_hash": context.substrate_registry_content_hash,
        "world_model_record_content_hash": context.world_model_record_content_hash,
        "source_refs": candidate.source_refs,
    }
    return InterventionLeverRefusal.model_validate(
        {**payload, "content_hash": gy_content_hash(payload)}
    )


def test_disposition_projection_preserves_verified_candidate_unbound_resolution() -> None:
    """N6 keeps owner-verified world identity without inventing an intervention atom."""

    _problem_value, context = _lane0_cycle_context()
    refusal = _candidate_unbound_refusal(context)
    raw_candidate_hash = gy_content_hash({"candidate": "riparian-buffer"})
    disposition = SimpleNamespace(
        candidate_id=None,
        proposal_id="candidate_unbound_riparian_buffer",
        raw_candidate_hash=raw_candidate_hash,
        disposition="unknown_blocked",
        lever_resolution=refusal,
    )

    projected = _disposition_candidates(
        SimpleNamespace(grounding_dispositions=(disposition,)),
        existing_candidates=(),
    )

    assert len(projected) == 1
    assert projected[0].lever_resolution == refusal
    assert not hasattr(projected[0], "atom")


def test_joint_port_uses_verified_candidate_unbound_resolution_for_context_wmr() -> None:
    """N5 may carry the context WMR while the intervention remains explicitly unbound."""

    problem, context = _lane0_cycle_context()
    candidate = SimpleNamespace(
        candidate_id="candidate_unbound_riparian_buffer",
        status="candidate_unbound",
        lever_resolution=_candidate_unbound_refusal(context),
    )

    observation = JointSimulationPort(
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_pending_n5"
    assert observation.world_model_record is context.world_model_record
    assert observation.diagnostics["world_model_source"] == "cycle_substrate_context"
    assert "world_identity_unresolved" not in observation.authority_blockers
    assert not hasattr(candidate, "atom")


def test_joint_port_rejects_candidate_unbound_resolution_from_another_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid refusal from another problem cannot act as shaped world identity."""

    problem, context = _lane0_cycle_context()
    _other_problem, other_context = _lane0_cycle_context(runtime_hints={"probe": "another-context"})
    candidate = SimpleNamespace(
        candidate_id="candidate_unbound_cross_context",
        status="candidate_unbound",
        lever_resolution=_candidate_unbound_refusal(other_context),
    )
    assert candidate.status == "candidate_unbound"
    assert candidate.lever_resolution.status == "candidate_unbound"

    removal = os.environ.get(_R6_FOREIGN_CONTEXT_IDENTITY_REMOVAL_ENV)
    if removal is not None:
        if removal != "1":
            pytest.fail(
                "R6 removal flag must be exactly '1'",
                pytrace=False,
            )

        def _resolve_without_context_identity_match(
            active_context: CycleSubstrateContext,
            *,
            refusal: InterventionLeverRefusal,
        ) -> CandidateLeverEvidence:
            """Keep typed refusal and lever checks, but remove context binding."""

            validated_refusal = InterventionLeverRefusal.model_validate(
                refusal.model_dump(mode="python")
            )
            assert validated_refusal.status == "candidate_unbound"
            matches = tuple(
                lever
                for lever in active_context.candidate_levers
                if lever.lever_id == validated_refusal.lever_id
                and lever.instrument == validated_refusal.instrument
                and lever.entry_content_hash == validated_refusal.candidate_entry_content_hash
            )
            assert len(matches) == 1
            return matches[0]

        monkeypatch.setattr(
            cycle_substrate_module,
            "resolve_candidate_lever_world_identity",
            _resolve_without_context_identity_match,
        )

    observation = JointSimulationPort(
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert "world_identity_unresolved" in observation.authority_blockers
    assert observation.diagnostics["world_model_error_code"] == "world_identity_unresolved"
    assert observation.world_model_record is None


def test_joint_port_missing_candidate_unbound_proof_does_not_inherit_context_wmr() -> None:
    """A candidate status marker cannot substitute for its context-bound refusal."""

    problem, context = _lane0_cycle_context()
    candidate = SimpleNamespace(
        candidate_id="candidate_unbound_without_refusal",
        status="candidate_unbound",
        lever_resolution=None,
    )

    observation = JointSimulationPort(
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert "world_identity_unresolved" in observation.authority_blockers
    assert observation.diagnostics["world_model_error_code"] == "world_identity_unresolved"
    assert observation.world_model_record is None


def test_joint_port_malformed_candidate_unbound_proof_does_not_inherit_context_wmr() -> None:
    """A typed refusal with invalid content binding cannot inherit the WMR."""

    problem, context = _lane0_cycle_context()
    malformed_refusal = _candidate_unbound_refusal(context).model_copy(
        update={"content_hash": "sha256:" + "0" * 64}
    )
    candidate = SimpleNamespace(
        candidate_id="candidate_unbound_malformed_refusal",
        status="candidate_unbound",
        lever_resolution=malformed_refusal,
    )

    observation = JointSimulationPort(
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert "world_identity_unresolved" in observation.authority_blockers
    assert observation.diagnostics["world_model_error_code"] == "world_identity_unresolved"
    assert observation.world_model_record is None


@cache
def _canonical_strict_world_case() -> tuple[
    DesignProblem,
    CycleSubstrateContext,
    object,
]:
    """Build an N5-only fixture from frozen N4 semantics and the current WMR.

    The frozen N4 artifact is historical evidence.  The current N4 validator is
    expected to reject it until its owner reissues the WMR-bound receipt; that
    typed current red must not be promoted into a current N4 capability claim.
    The atom below is therefore re-bound and re-hashed explicitly as a test
    fixture; it is never parsed as, or presented as, an owner-issued N4 candidate.
    """

    from functools import partial
    from tempfile import TemporaryDirectory

    from polisyos.runtime.quality import intervention_substrate
    from polisyos.runtime.quality.design_generation import ShadowGeneratedCandidate
    from polisyos.runtime.quality.intervention_atom_binding import (
        intervention_atom_content_hash,
    )
    from polisyos.runtime.quality.substrate_registry import (
        build_substrate_registry_from_existing_catalogs,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    # Build once for the validator's repeated lookups and this context. The
    # default workspace persists deterministic snapshots across test processes.
    with TemporaryDirectory() as workspace, pytest.MonkeyPatch.context() as patch:
        owner = cache(
            partial(
                intervention_substrate.production_composed_world_model_record,
                workspace_dir=Path(workspace),
            )
        )
        patch.setattr(intervention_substrate, "production_composed_world_model_record", owner)
        n4_result = n4_contract.validate(REPO_ROOT)
        world = owner(REPO_ROOT.resolve())
    assert n4_result["status"] == "fail"
    assert n4_result["issues"] == [{"code": "current_wmr_reissue_receipt_owner_projection_drift"}]
    assert n4_result["outputs"] == [n4_contract.OUTPUT_PATH]
    payload = json.loads((REPO_ROOT / n4_contract.OUTPUT_PATH).read_text(encoding="utf-8"))
    frozen_candidate = ShadowGeneratedCandidate.model_validate(
        n4_contract.first_shadow_bound_recorded_candidate(payload)
    )
    problems = tuple(
        n4_contract._design_problem(recording)
        for recording in n4_contract._load_recordings(REPO_ROOT)
    )
    matched = tuple(
        problem
        for problem in problems
        if gy_content_hash(problem.model_dump(mode="json"))
        == frozen_candidate.atom.problem_frame_ref
    )
    assert len(matched) == 1
    problem = matched[0]
    atom_draft = frozen_candidate.atom.model_copy(
        update={"world_model_record_ref": world.world_model_record_id}
    )
    atom = atom_draft.model_copy(
        update={"content_hash": intervention_atom_content_hash(atom_draft)}
    )
    atom = InterventionAtomBinding.model_validate(atom.model_dump(mode="python"))
    candidate = SimpleNamespace(
        candidate_id=frozen_candidate.candidate_id,
        atom=atom,
    )
    registry = build_substrate_registry_from_existing_catalogs(REPO_ROOT)
    assert registry.content_hash == world.substrate_registry_ref.content_hash
    selected_hashes = tuple(
        entry.entry_content_hash for entry in world.substrate_registry_ref.resolved_entries
    )
    substrate_input_hash = gy_content_hash(
        {
            "design_problem_ref": candidate.atom.problem_frame_ref,
            "substrate_registry_content_hash": registry.content_hash,
            "world_model_record_content_hash": world.content_hash,
            "selected_registry_entry_hashes": selected_hashes,
        }
    )
    context = build_cycle_substrate_context(
        design_problem_ref=candidate.atom.problem_frame_ref,
        domain=problem.domain,
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_hashes,
        world_model_record=world,
        intervention_substrate=None,
        candidate_levers=(),
        transport_context=None,
        source_pack_content_hash=None,
        substrate_input_content_hash=substrate_input_hash,
    )
    return problem, context, candidate


def _canonical_context_case_with_runtime_hints(
    runtime_hints: dict[str, Any],
) -> tuple[DesignProblem, CycleSubstrateContext, object]:
    """Rebind the strict candidate/context after adding request-shaping hints."""

    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
        intervention_atom_content_hash,
    )

    base_problem, base_context, base_candidate = _canonical_strict_world_case()
    problem = base_problem.model_copy(update={"runtime_hints": runtime_hints})
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    atom_draft = base_candidate.atom.model_copy(update={"problem_frame_ref": problem_ref})
    atom = atom_draft.model_copy(
        update={"content_hash": intervention_atom_content_hash(atom_draft)}
    )
    atom = InterventionAtomBinding.model_validate(atom.model_dump(mode="python"))
    candidate = SimpleNamespace(candidate_id=base_candidate.candidate_id, atom=atom)
    selected_hashes = tuple(base_context.selected_registry_entry_hashes)
    substrate_input_hash = gy_content_hash(
        {
            "design_problem_ref": problem_ref,
            "substrate_registry_content_hash": (base_context.substrate_registry_content_hash),
            "world_model_record_content_hash": (base_context.world_model_record_content_hash),
            "selected_registry_entry_hashes": selected_hashes,
        }
    )
    context = build_cycle_substrate_context(
        design_problem_ref=problem_ref,
        domain=problem.domain,
        substrate_registry=base_context.substrate_registry,
        selected_registry_entry_hashes=selected_hashes,
        world_model_record=base_context.world_model_record,
        intervention_substrate=None,
        candidate_levers=(),
        transport_context=None,
        source_pack_content_hash=None,
        substrate_input_content_hash=substrate_input_hash,
    )
    return problem, context, candidate


@_requires_owner_catalog
def test_joint_port_reuses_exact_cycle_context_wmr() -> None:
    """N5 receives the exact WMR object bound into the cycle context."""

    problem, context, candidate = _canonical_strict_world_case()

    observation = JointSimulationPort(
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(
        candidate=candidate,
        problem=problem,
        cycle_index=0,
    )

    assert observation.world_model_record is context.world_model_record
    assert observation.diagnostics["world_model_source"] == "cycle_substrate_context"
    assert observation.k_world_ref_before == context.world_model_record.content_hash
    assert observation.k_world_ref_after == context.world_model_record.content_hash


@_requires_owner_catalog
def test_joint_port_accepts_label_drift_after_atom_world_resolution() -> None:
    """World identity follows resolved slots/content, never producer label equality."""

    problem, context, candidate = _canonical_strict_world_case()

    observation = JointSimulationPort(
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert problem.domain == "ua_msme_cgf_decisive_capture"
    assert context.world_model_record.policy_domain == "fiscal_credit"
    assert observation.status == "simulation_pending_n5"
    assert observation.world_model_record is context.world_model_record
    assert observation.diagnostics["world_model_record_content_hash"] == (
        context.world_model_record.content_hash
    )
    assert observation.k_world_ref_before == context.world_model_record.content_hash


def _cyc01_owner_bound_n5_case(
    *,
    runtime_hints: dict[str, Any] | None = None,
    problem_seed: DesignProblem | None = None,
) -> tuple[DesignProblem, CycleSubstrateContext, object]:
    """Build canonical atom/context inputs without granting an NCM source."""

    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
        intervention_atom_content_hash,
    )
    from tests.unit.runtime.quality.test_joint_simulation_horizon import _request

    hints = {
        "joint_simulation_budget_ref": f"budget://cyc-01/{uuid4().hex}/n5",
        "joint_simulation_horizon": {"start": 0, "end": 0, "step": 1},
        "joint_simulation_resource": "ncm_parallel_worlds",
    }
    if runtime_hints:
        hints.update(runtime_hints)
    if problem_seed is None:
        problem_seed = _problem(f"cyc_n5_owner_boundary_{uuid4().hex}")
    problem = problem_seed.model_copy(update={"runtime_hints": hints})
    registry = _lane0_registry(
        domain=problem.domain,
        source_id="l2_cyc:serializable_n5_builder.duckdb",
    )
    selected_hash = registry.entries[0].entry_content_hash
    world = _build_boundary_world_model_record(
        repo_root=REPO_ROOT,
        problem=problem,
        outcome="firm_survival",
        policy_slot_ids=("agents.income", "government.balance", "firm_survival"),
        substrate_registry=registry,
        selected_registry_entry_hashes=(selected_hash,),
    )
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    substrate_input_hash = gy_content_hash(
        {"domain": problem.domain, "registry": registry.content_hash}
    )
    context = build_cycle_substrate_context(
        design_problem_ref=problem_ref,
        domain=problem.domain,
        substrate_registry=registry,
        selected_registry_entry_hashes=(selected_hash,),
        world_model_record=world,
        intervention_substrate=None,
        candidate_levers=(),
        transport_context=None,
        source_pack_content_hash=gy_content_hash("cyc-n5-builder-pack"),
        substrate_input_content_hash=substrate_input_hash,
    )

    # The helper constructs strict InterventionAtomBinding DTOs in memory; it
    # is not an owner/source bundle and its ready request never enters the port.
    expected = _request(record=world, world_model_record_ref=world.world_model_record_id)
    atoms = []
    for atom in expected.intervention_atoms:
        rebound = atom.model_copy(update={"problem_frame_ref": problem_ref})
        rebound = rebound.model_copy(
            update={"content_hash": intervention_atom_content_hash(rebound)}
        )
        atoms.append(InterventionAtomBinding.model_validate(rebound.model_dump(mode="python")))
    atoms = tuple(atoms)
    candidate = SimpleNamespace(
        candidate_id="candidate_cyc_n5_builder",
        atom=atoms[0],
        intervention_atoms=atoms,
    )
    return problem, context, candidate


def test_joint_port_owner_missing_ncm_blocks_with_bound_wmr_provenance() -> None:
    """Absent owner NCM blocks N5 without dropping the already-resolved WMR."""

    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationRequest

    problem, context, candidate = _cyc01_owner_bound_n5_case()
    controller_calls: list[JointSimulationRequest] = []

    class _RecordingN5Controller(JointSimulationHorizonController):
        def run(self, concrete_request: JointSimulationRequest) -> object:
            controller_calls.append(concrete_request)
            raise AssertionError("owner-blocked NCM path must not invoke N5")

    port = JointSimulationPort(
        controller=_RecordingN5Controller(),
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )
    observation = port(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert observation.authority_blockers == ("joint_simulation_ncm_spec_missing",)
    assert observation.world_model_record is context.world_model_record
    assert observation.diagnostics["world_model_source"] == "cycle_substrate_context"
    assert observation.diagnostics["world_model_record_id"] == (
        context.world_model_record.world_model_record_id
    )
    assert observation.diagnostics["world_model_record_content_hash"] == (
        context.world_model_record.content_hash
    )
    assert observation.k_world_ref_before == context.world_model_record.content_hash
    assert observation.k_world_ref_after == context.world_model_record.content_hash
    assert observation.simulation_ref is None
    assert controller_calls == []


def test_controlled_profile_basis_matches_cycle_owner_context_and_binds_hints() -> None:
    """Keep the app fixture's context-only builder equivalent to the test owner."""

    runtime_hints = {
        "joint_simulation_budget_ref": "budget://controlled-profile/equivalence/n5",
        "joint_simulation_horizon": {"start": 0, "end": 3, "step": 1},
        "joint_simulation_resource": "ncm_parallel_worlds",
    }
    problem_seed = _problem("controlled_profile_basis_equivalence")
    expected_problem, expected_context, _candidate = _cyc01_owner_bound_n5_case(
        runtime_hints=runtime_hints,
        problem_seed=problem_seed,
    )
    actual_problem, actual_context = _controlled_profile_cycle_basis(
        problem_seed,
        runtime_hints=runtime_hints,
    )

    assert actual_problem.model_dump(mode="json") == expected_problem.model_dump(mode="json")
    actual_context_data = actual_context.model_dump(mode="json")
    expected_context_data = expected_context.model_dump(mode="json")
    assert (
        actual_context_data["world_model_record"]["created_at"]
        != (expected_context_data["world_model_record"]["created_at"])
    )
    actual_context_data["world_model_record"]["created_at"] = "<generated-at>"
    expected_context_data["world_model_record"]["created_at"] = "<generated-at>"
    assert actual_context_data == expected_context_data
    assert actual_context.design_problem_ref == gy_content_hash(
        actual_problem.model_dump(mode="json")
    )
    assert actual_context.substrate_registry.content_hash == (
        expected_context.substrate_registry.content_hash
    )
    assert actual_context.world_model_record.content_hash == (
        expected_context.world_model_record.content_hash
    )
    changed_hints = {**runtime_hints, "joint_simulation_resource": "changed_resource"}
    changed_problem, changed_context = _controlled_profile_cycle_basis(
        problem_seed,
        runtime_hints=changed_hints,
    )
    assert changed_problem.model_dump(mode="json") != actual_problem.model_dump(mode="json")
    assert changed_context.design_problem_ref != actual_context.design_problem_ref


def _record_with_selected_ncm_view(record: Any, ncm_ref: Any) -> Any:
    """Create a test-only WMR projection; it does not persist an owner-produced record."""

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.pdc import (
        WORLD_MODEL_RECORD_SCHEMA_V2_VERSION,
        WorldModelArtifactViews,
    )
    from polisyos.runtime.quality.world_model_record import (
        world_model_artifact_views,
        world_model_record_content_hash,
    )

    selected_ref = ArtifactRef.model_validate(ncm_ref.model_dump(mode="python"))
    views = world_model_artifact_views(record)
    simulation = record.simulation_model_ref.model_copy(
        update={"ncm_refs": (str(selected_ref.artifact_id),)}
    )
    substrate_registry = record.substrate_registry_ref
    substrate_ref = views.substrate_registry_ref
    if substrate_ref is None and substrate_registry.registry_artifact_ref is not None:
        substrate_registry = substrate_registry.model_copy(update={"registry_artifact_ref": None})
    selected_views = WorldModelArtifactViews.model_validate(
        {
            **views.model_dump(mode="python"),
            "ncm_refs": (selected_ref,),
        }
    )
    draft = record.model_copy(
        update={
            "schema_version": WORLD_MODEL_RECORD_SCHEMA_V2_VERSION,
            "simulation_model_ref": simulation,
            "substrate_registry_ref": substrate_registry,
            "artifact_views": selected_views,
            "world_model_record_id": "world_model_record_0000000000000000",
            "content_hash": "sha256:" + "0" * 64,
        }
    )
    content_hash = world_model_record_content_hash(draft)
    return type(record).model_validate(
        {
            **draft.model_dump(mode="json"),
            "world_model_record_id": (
                f"world_model_record_{content_hash.removeprefix('sha256:')[:16]}"
            ),
            "content_hash": content_hash,
        }
    )


def test_controlled_selected_skg_source_binds_exact_fresh_owner_version(
    tmp_path: Path,
) -> None:
    """Bind the exact v1 output of a fresh canonical synthetic SKG build."""
    selected_source = _seed_controlled_selected_skg_source(
        tmp_path,
        recorded_problem=_problem(),
    )

    assert selected_source.version_id == 1
    assert selected_source.snapshot_ref == (
        f"duckdb://{selected_source.db_path.as_posix()}#v{selected_source.version_id}"
    )
    assert _validate_controlled_skg_source(selected_source) is selected_source


def _owner_n5_case_with_selected_ncm_ref(
    ncm_ref: ArtifactRef,
    *,
    artifact_store: Any,
    tmp_path: Path,
    runtime_hints: dict[str, Any] | None = None,
) -> tuple[Any, Any, Any]:
    """Build and persist a limited WMR that selects an owner-persisted NCM view."""

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality.substrate_registry import persist_substrate_registry

    if type(ncm_ref) is not ArtifactRef:
        raise TypeError("selected NCM fixture requires its typed persisted ArtifactRef")
    selected_hints = dict(runtime_hints or {})
    if "joint_simulation_baseline_state" not in selected_hints:
        from tests.unit.runtime.quality.test_joint_simulation_horizon import _request

        default_request = _request()
        default_outcomes = tuple(default_request.selected_outcomes)
        if len(default_outcomes) != 1 or default_outcomes[0] not in default_request.baseline_state:
            raise ValueError("selected_ncm_fixture_default_baseline_unavailable")
        default_outcome = default_outcomes[0]
        selected_hints["joint_simulation_baseline_state"] = {
            default_outcome: default_request.baseline_state[default_outcome]
        }
    problem, context, candidate = _cyc01_owner_bound_n5_case(
        runtime_hints=selected_hints,
    )
    source_root = tmp_path / f"selected-ncm-world-{uuid4().hex}"
    selected_skg_source = _seed_controlled_selected_skg_source(
        source_root,
        recorded_problem=problem,
    )
    with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
        registry_ref = persist_substrate_registry(artifact_store, context.substrate_registry)
    world_record = _materialize_controlled_world_model_record(
        source_world_model_record=context.world_model_record,
        artifact_store=artifact_store,
        tmp_path=source_root,
        substrate_registry=context.substrate_registry,
        selected_registry_entry_hashes=context.selected_registry_entry_hashes,
        substrate_registry_ref=registry_ref,
        policy_slot_ids=("agents.income", "government.balance", "firm_survival"),
        selected_skg_source=selected_skg_source,
        tenant_id="tenant-n5-owner",
        cell_id="cell-n5-owner",
        ncm_view_refs=(ArtifactRef.model_validate(ncm_ref.model_dump(mode="python")),),
        candidate_baseline_state=problem.runtime_hints["joint_simulation_baseline_state"],
        candidate_outcome_state_paths=_controlled_direct_ncm_outcome_state_paths(
            problem.outcome_of_interest.target_variable
        ),
    )
    rebound_context, rebound_candidate = _rebind_owner_cycle_record(
        context, candidate, world_record
    )
    return problem, rebound_context, rebound_candidate


@dataclass(frozen=True)
class _OwnerProgramGraphN5Witness:
    """Reusable persisted WMR/ProgramGraph witness for N5 and N8 tests."""

    store: Any
    problem: DesignProblem
    context: CycleSubstrateContext
    candidate: object
    simulation: SimulationPortObservation
    result: Any
    world_model_build: Any
    port: JointSimulationPort


def _rebind_owner_cycle_record(
    context: CycleSubstrateContext,
    candidate: object,
    world_record: Any,
) -> tuple[CycleSubstrateContext, object]:
    """Rebind a fixture's owner context and atoms to a WMR built from real state."""

    from polisyos.runtime.quality.intervention_atom_binding import (
        intervention_atom_content_hash,
    )

    rebound_context = build_cycle_substrate_context(
        design_problem_ref=context.design_problem_ref,
        domain=context.domain,
        substrate_registry=context.substrate_registry,
        selected_registry_entry_hashes=context.selected_registry_entry_hashes,
        world_model_record=world_record,
        intervention_substrate=context.intervention_substrate,
        candidate_levers=context.candidate_levers,
        transport_context=context.transport_context,
        source_pack_content_hash=context.source_pack_content_hash,
        substrate_input_content_hash=context.substrate_input_content_hash,
    )
    atoms = []
    for atom in getattr(candidate, "intervention_atoms", ()):
        rebound = atom.model_copy(
            update={"world_model_record_ref": world_record.world_model_record_id}
        )
        rebound = rebound.model_copy(
            update={"content_hash": intervention_atom_content_hash(rebound)}
        )
        atoms.append(type(atom).model_validate(rebound.model_dump(mode="python")))
    rebound_candidate = SimpleNamespace(
        candidate_id=candidate.candidate_id,
        atom=atoms[0],
        intervention_atoms=tuple(atoms),
    )
    return rebound_context, rebound_candidate


def _owner_program_graph_n5_witness(
    tmp_path: Path,
    *,
    income_values: tuple[float, float],
    replications: int = 1,
    problem_seed: DesignProblem | None = None,
    select_state_blob_view: bool = False,
    select_program_graph_view: bool = False,
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> _OwnerProgramGraphN5Witness:
    """Build an owner WMR and consume its state through the ordinary N5 builder.

    The returned persisted result can also be passed to the N8 consumer tests.
    Callers must close the guarded artifact store.
    """

    from polisyos.common.async_tools import run_coro_sync
    from polisyos.core.artifacts import (
        WarningRecord,
        artifact_manifest_profile_sha256,
        read_core_json_artifact,
    )
    from polisyos.core.artifacts.async_store import ensure_async_artifact_store
    from polisyos.core.artifacts.manifest import (
        SchemaInfo,
        input_ref_from_artifact_ref,
    )
    from polisyos.core.artifacts.store import PutOptions
    from polisyos.core.contracts.fabric import (
        DataSnapshot,
        DataSnapshotRef,
        data_snapshot_manifest_inputs_match,
    )
    from polisyos.core.contracts.foundry import ExecPlan, ProgramGraphRef, StateSnapshot
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.fabric.data_plane.orchestrator import (
        _build_snapshot_from_evidence_async,
    )
    from polisyos.fabric.evidence import build_evidence_bundle, persist_evidence_bundle
    from polisyos.foundry.data_plane import bindings as bindings_module
    from polisyos.foundry.execute._internal.models import load_model
    from polisyos.runtime.http.resilience import guard_runtime_cas
    from polisyos.runtime.quality.data_snapshot_lineage import (
        validate_data_snapshot_owner_lineage,
    )
    from polisyos.runtime.quality.generation_cycle import load_joint_simulation_result
    from polisyos.runtime.quality.world_model_record import build_world_model_record
    from tests._helpers import world_model_record as world_fixture
    from tests._helpers.selected_cas_ownership import assert_selected_cas_view_owned
    from tests.unit.runtime.quality.test_joint_simulation_horizon import _program_graph_plan

    case_root = tmp_path / "owner-program-graph-world"
    case_root.mkdir(parents=True, exist_ok=True)
    store = guard_runtime_cas(
        FileSystemCAS(tmp_path / "owner-runtime-cas").with_ambient_ownership_enforcement()
    )
    try:
        if select_state_blob_view:
            if monkeypatch is None:
                raise AssertionError("selected-view fixture needs a scoped monkeypatch")
            original_put_snapshot = bindings_module.put_state_snapshot

            def _put_snapshot_with_selected_blob_view(
                supplied_store: Any,
                *,
                state: Any,
                step: int | None = None,
                inputs: list[Any] | None = None,
                return_selected_profile: bool = False,
            ) -> Any:
                default_snapshot_ref = original_put_snapshot(
                    supplied_store,
                    state=state,
                    step=step,
                    inputs=inputs,
                    return_selected_profile=return_selected_profile,
                )
                default_snapshot = load_model(supplied_store, default_snapshot_ref, StateSnapshot)
                blob_bytes = supplied_store.get_bytes(default_snapshot.state_ref.artifact_id)
                context_inputs = list(default_snapshot.lineage_inputs or ())[:-1]
                selected_blob_ref = supplied_store.put_bytes(
                    blob_bytes,
                    PutOptions(
                        kind="foundry.state_blob",
                        media_type="application/x-npz",
                        inputs=context_inputs,
                    ),
                )
                if selected_blob_ref.manifest_profile_sha256 is None:
                    raise AssertionError("test fixture did not create a selected state-blob view")
                selected_edge = input_ref_from_artifact_ref(selected_blob_ref, role="state_blob")
                lineages = [*context_inputs, selected_edge]
                selected_snapshot = default_snapshot.model_copy(
                    update={
                        "state_ref": selected_blob_ref,
                        "lineage_inputs": lineages,
                    }
                )
                return supplied_store.put_json(
                    selected_snapshot,
                    PutOptions(
                        kind="foundry.state_snapshot",
                        media_type="application/json",
                        schema=SchemaInfo(name="polisyos.core.StateSnapshot", version="2.2.0"),
                        inputs=lineages,
                    ),
                )

            monkeypatch.setattr(
                bindings_module,
                "put_state_snapshot",
                _put_snapshot_with_selected_blob_view,
            )
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            graph_plan = _program_graph_plan(case_root, store=store)
            graph_plan = graph_plan.model_copy(
                update={
                    "variable_map": {"firm_survival": "agents.income"},
                    "outcome_aggregations": {
                        "firm_survival": graph_plan.outcome_aggregations["mean_income"]
                    },
                }
            )
            if select_program_graph_view:
                graph_manifest = store.get_manifest(graph_plan.program_graph_ref)
                selected_graph_ref = store.put_bytes(
                    store.get_bytes(graph_plan.program_graph_ref),
                    PutOptions(
                        kind=graph_manifest.kind,
                        media_type=graph_manifest.media_type,
                        schema=graph_manifest.artifact_schema,
                        inputs=graph_manifest.inputs,
                        canon=graph_manifest.canon,
                        warnings=[
                            WarningRecord(
                                code="fixture.selected_program_graph_view",
                                msg="The same graph bytes have a selected manifest profile.",
                            )
                        ],
                    ),
                    return_selected_profile=True,
                )
                if selected_graph_ref.manifest_profile_sha256 is None:
                    raise AssertionError("selected ProgramGraph view lacks its profile")
                selected_graph_ref = ProgramGraphRef.model_validate(
                    selected_graph_ref.model_dump(mode="python")
                )
                plan_manifest = store.get_manifest(graph_plan.exec_plan_ref)
                plan = ExecPlan.model_validate(
                    canon.from_canonical_bytes(store.get_bytes(graph_plan.exec_plan_ref))
                ).model_copy(update={"program_ref": selected_graph_ref})
                selected_graph_edge = input_ref_from_artifact_ref(
                    selected_graph_ref,
                    role="program_graph",
                )
                plan_inputs = [
                    input_ref
                    for input_ref in plan_manifest.inputs
                    if input_ref.role != "program_graph"
                ]
                plan_inputs.append(selected_graph_edge)
                selected_plan_ref = store.put_json(
                    plan,
                    PutOptions(
                        kind=plan_manifest.kind,
                        media_type=plan_manifest.media_type,
                        schema=plan_manifest.artifact_schema,
                        inputs=plan_inputs,
                    ),
                    return_selected_profile=True,
                )
                if selected_plan_ref.manifest_profile_sha256 is None:
                    raise AssertionError("selected ExecPlan view lacks its profile")
                graph_plan = graph_plan.model_copy(
                    update={
                        "program_graph_ref": selected_graph_ref,
                        "exec_plan_ref": selected_plan_ref,
                    }
                )
            raw_plan = graph_plan.model_dump(mode="python")
            # EnginePlan excludes runtime refs from model_dump; retain the refs
            # needed by the ordinary owner request builder.
            raw_plan.update(
                {
                    "program_graph_ref": graph_plan.program_graph_ref,
                    "exec_plan_ref": graph_plan.exec_plan_ref,
                }
            )
            runtime_hints = {
                "joint_simulation_budget_ref": "budget://e02-r13-owner-program-graph/n5",
                "joint_simulation_horizon": {"start": 0, "end": 1, "step": 1},
                # Candidate-only comparator: the low WMR has mean income
                # (1000 + 2000) / 2 = 1500, and this fixture maps the outcome
                # to agents.income. Keep the reference fixed across both runs;
                # it is a controlled comparison point, not observed evidence.
                "joint_simulation_baseline_state": {"firm_survival": 1500.0},
                "joint_simulation_resource": "program_graph",
                "joint_simulation_engine_plan": raw_plan,
                "joint_simulation_variable_map": {"firm_survival": "agents.income"},
            }
            if replications != 1:
                runtime_hints["joint_simulation_replications"] = replications
            problem, seed_context, seed_candidate = _cyc01_owner_bound_n5_case(
                runtime_hints=runtime_hints,
                problem_seed=problem_seed,
            )

            world_fixture._write_fabric_world_snapshot(case_root)
            payload = copy.deepcopy(world_fixture.FABRIC_PAYLOAD)
            payload["agents"]["income"] = list(income_values)
            payload_ref = store.put_json(
                payload,
                PutOptions(kind="fabric.world_payload", media_type="application/json"),
                canon_spec=canon.CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )
            if payload_ref.manifest_profile_sha256 is None:
                raise AssertionError("fixture world payload lacks its selected CAS profile")
            evidence_bundle = build_evidence_bundle(
                sources=[payload_ref],
                notes=["controlled_owner_program_graph_n5_fixture"],
            )
            evidence_ref = persist_evidence_bundle(
                store,
                evidence_bundle,
                return_selected_profile=True,
            )
            if evidence_ref.manifest_profile_sha256 is None:
                raise AssertionError("fixture evidence bundle lacks its selected CAS profile")
            produced_snapshot_ref = run_coro_sync(
                _build_snapshot_from_evidence_async(
                    store=ensure_async_artifact_store(store),
                    evidence_ref=evidence_ref,
                    datasets_fetched=1,
                    source="controlled_owner_program_graph_n5_fixture",
                )
            )
            if (
                produced_snapshot_ref is None
                or produced_snapshot_ref.manifest_profile_sha256 is None
            ):
                raise AssertionError("canonical Fabric materializer did not select a snapshot view")
            produced_snapshot_bytes = store.get_bytes(produced_snapshot_ref)
            produced_snapshot_read = read_core_json_artifact(
                store,
                produced_snapshot_ref,
                raw_payload_bytes=produced_snapshot_bytes,
            )
            assert produced_snapshot_read.status == "declared_bytes_conformant"
            assert produced_snapshot_read.selected_artifact_id == str(
                produced_snapshot_ref.artifact_id
            )
            assert produced_snapshot_read.selected_manifest_profile_sha256 == (
                produced_snapshot_ref.manifest_profile_sha256
            )
            assert hashlib.sha256(produced_snapshot_bytes).hexdigest() == (
                produced_snapshot_ref.artifact_id.hex
            )
            produced_snapshot = DataSnapshot.model_validate(produced_snapshot_read.value)
            assert produced_snapshot.data_ref == payload_ref
            assert produced_snapshot.evidence_ref == evidence_ref
            assert produced_snapshot.quality_report_ref is not None
            produced_manifest = store.get_manifest(produced_snapshot_ref)
            assert produced_manifest.artifact_schema is not None
            assert produced_manifest.kind == DataSnapshot.ARTIFACT_KIND
            assert produced_manifest.media_type == DataSnapshot.ARTIFACT_MEDIA_TYPE

            snapshot_id = world_fixture.SNAPSHOT_ID
            snapshot_with_owner_id = produced_snapshot.model_copy(
                update={
                    "stats": {**produced_snapshot.stats, "snapshot_id": snapshot_id},
                    "notes": [*produced_snapshot.notes, f"snapshot_id:{snapshot_id}"],
                }
            )
            assert data_snapshot_manifest_inputs_match(
                snapshot_with_owner_id,
                produced_manifest.inputs,
                schema_version=produced_manifest.artifact_schema.version,
            )
            data_snapshot_ref = DataSnapshotRef.model_validate(
                store.put_json(
                    snapshot_with_owner_id,
                    PutOptions(
                        kind=DataSnapshot.ARTIFACT_KIND,
                        media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
                        schema=SchemaInfo(
                            name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                            version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
                        ),
                        inputs=produced_manifest.inputs,
                    ),
                    canon_spec=canon.CanonSpec(forbid_floats=False),
                    return_selected_profile=True,
                ).model_dump(mode="python")
            )
            if data_snapshot_ref.manifest_profile_sha256 is None:
                raise AssertionError("fixture owner snapshot lacks its selected CAS profile")

            def assert_fixture_owner(reference: Any) -> None:
                assert_selected_cas_view_owned(
                    tmp_path / "owner-runtime-cas",
                    reference,
                    tenant_id="tenant-n5-owner",
                    cell_id="cell-n5-owner",
                )

            assert produced_manifest.artifact_id == produced_snapshot_ref.artifact_id
            assert_fixture_owner(produced_snapshot_ref)
            assert produced_snapshot_ref.manifest_profile_sha256 == (
                artifact_manifest_profile_sha256(produced_manifest)
            )
            for input_ref in (
                payload_ref,
                evidence_ref,
                produced_snapshot.quality_report_ref,
            ):
                assert input_ref is not None
                assert input_ref.manifest_profile_sha256 is not None
                input_manifest = store.get_manifest(input_ref)
                input_bytes = store.get_bytes(input_ref)
                assert input_manifest.artifact_id == input_ref.artifact_id
                assert input_manifest.kind == input_ref.kind
                assert input_manifest.media_type == input_ref.media_type
                assert_fixture_owner(input_ref)
                assert input_ref.manifest_profile_sha256 == (
                    artifact_manifest_profile_sha256(input_manifest)
                )
                assert input_manifest.byte_size == len(input_bytes)
                assert hashlib.sha256(input_bytes).hexdigest() == input_ref.artifact_id.hex
            persisted_snapshot_manifest = store.get_manifest(data_snapshot_ref)
            persisted_snapshot_bytes = store.get_bytes(data_snapshot_ref)
            persisted_snapshot_profile = artifact_manifest_profile_sha256(
                persisted_snapshot_manifest
            )
            assert persisted_snapshot_manifest.artifact_id == data_snapshot_ref.artifact_id
            assert persisted_snapshot_manifest.kind == DataSnapshot.ARTIFACT_KIND
            assert persisted_snapshot_manifest.media_type == DataSnapshot.ARTIFACT_MEDIA_TYPE
            assert persisted_snapshot_manifest.artifact_schema == SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            )
            assert_fixture_owner(data_snapshot_ref)
            assert persisted_snapshot_manifest.inputs == produced_manifest.inputs
            assert data_snapshot_ref.manifest_profile_sha256 == persisted_snapshot_profile
            assert persisted_snapshot_manifest.byte_size == len(persisted_snapshot_bytes)
            assert hashlib.sha256(persisted_snapshot_bytes).hexdigest() == (
                data_snapshot_ref.artifact_id.hex
            )
            persisted_snapshot_read = read_core_json_artifact(
                store,
                data_snapshot_ref,
                raw_payload_bytes=persisted_snapshot_bytes,
            )
            assert persisted_snapshot_read.status == "declared_bytes_conformant"
            assert persisted_snapshot_read.selected_artifact_id == str(
                data_snapshot_ref.artifact_id
            )
            assert persisted_snapshot_read.selected_manifest_profile_sha256 == (
                persisted_snapshot_profile
            )
            persisted_snapshot = DataSnapshot.model_validate(persisted_snapshot_read.value)
            assert persisted_snapshot == snapshot_with_owner_id
            assert data_snapshot_manifest_inputs_match(
                persisted_snapshot,
                persisted_snapshot_manifest.inputs,
                schema_version=persisted_snapshot_manifest.artifact_schema.version,
            )
            validate_data_snapshot_owner_lineage(
                store,
                data_snapshot_ref,
                persisted_snapshot,
            )
            registry_bundle = build_default_registry_bundle(store)
            model_spec = world_fixture._model_spec(
                data_snapshot_ref,
                registry_bundle.bundle_ref,
            )
            world_model_build = build_world_model_record(
                store,
                fabric_world_ref=world_fixture._fabric_ref(case_root),
                data_forge_snapshot_binding_path=world_fixture._write_data_forge_binding(case_root),
                data_snapshot_ref=data_snapshot_ref,
                model_spec=model_spec,
                skg_causal_prior_ref=world_fixture._skg_ref(case_root),
                substrate_registry=seed_context.substrate_registry,
                region_or_jurisdiction="UA-30",
                population_scope="wartime_msme",
                policy_domain="fiscal_credit",
                valid_time_scope="2026-05-24/2026-12-31",
                tx_time_scope="2026-05-24T12:00:00+00:00",
                resolution="firm_month",
                branch_mode=world_fixture.BranchMode.OBSERVED,
                policy_slot_ids=("agents.income", "government.balance"),
                producer_ref="test.cycle_owner_program_graph_n5",
                program_graph_refs=(str(graph_plan.program_graph_ref.artifact_id),),
                program_graph_view_refs=(
                    (graph_plan.program_graph_ref,) if select_program_graph_view else None
                ),
            )
            context, candidate = _rebind_owner_cycle_record(
                seed_context,
                seed_candidate,
                world_model_build.record,
            )
            port = JointSimulationPort(
                repo_root=REPO_ROOT,
                cycle_substrate_context=context,
                artifact_store=store,
            )
            simulation = port(candidate=candidate, problem=problem, cycle_index=0)
            if simulation.simulation_result_ref is None:
                raise AssertionError(
                    "owner-built ProgramGraph N5 did not persist a result: "
                    f"status={simulation.status!r}; "
                    f"blockers={simulation.authority_blockers!r}; "
                    f"diagnostics={simulation.diagnostics!r}"
                )
            result = load_joint_simulation_result(
                simulation.simulation_result_ref,
                store=store,
                expected_world_model_record_content_hash=world_model_build.record.content_hash,
            )
        return _OwnerProgramGraphN5Witness(
            store=store,
            problem=problem,
            context=context,
            candidate=candidate,
            simulation=simulation,
            result=result,
            world_model_build=world_model_build,
            port=port,
        )
    except Exception:
        store.close()
        raise


def _runtime_ncm_fixture_store(
    tmp_path: Path, *, schema_version: str = "1.0"
) -> tuple[Any, Any, ArtifactRef]:
    """Persist one typed NCM through the same guarded tenant store used by N5."""

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.ir.analytics.ncm import persist_ncm_spec
    from polisyos.runtime.http.resilience import guard_runtime_cas
    from tests.unit.runtime.quality.test_joint_simulation_horizon import _ncm_with_cross_term

    store = guard_runtime_cas(
        FileSystemCAS(tmp_path / "runtime-cas").with_ambient_ownership_enforcement()
    )
    expected = _ncm_with_cross_term()
    try:
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            persisted_ref = persist_ncm_spec(
                _ensure_ir_artifact_store(store), expected, schema_version=schema_version
            )
        ref = ArtifactRef.model_validate(persisted_ref.model_dump(mode="python"))
        return store, expected, ref
    except Exception:
        store.close()
        raise


def test_joint_port_uses_runtime_store_for_context_selected_ncm_and_keeps_no_context_control(
    tmp_path: Path,
) -> None:
    """N5 loads the exact selected model from its tenant store, with or without a context."""

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationRequest

    store, expected, ncm_ref = _runtime_ncm_fixture_store(tmp_path)
    repo_root = tmp_path / "empty-repo"
    request_seen: list[JointSimulationRequest] = []

    class _ReachedN5Error(RuntimeError):
        pass

    class _RecordingN5Controller(JointSimulationHorizonController):
        def run(self, concrete_request: JointSimulationRequest) -> object:
            request_seen.append(concrete_request)
            raise _ReachedN5Error("request reached the canonical N5 controller")

    try:
        problem, context, candidate = _owner_n5_case_with_selected_ncm_ref(
            ncm_ref, artifact_store=store, tmp_path=tmp_path
        )
        from polisyos.runtime.quality.world_model_record import world_model_artifact_views

        assert world_model_artifact_views(context.world_model_record).ncm_refs == (ncm_ref,)
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            # The resolver is independent of an optional CycleSubstrateContext.
            no_context_port = JointSimulationPort(
                repo_root=repo_root,
                artifact_store=store,
            )
            resolved_without_context = no_context_port._resolve_joint_simulation_ncm(
                problem=problem,
                world_record=context.world_model_record,
            )

            # The served N5 composition keeps the direct owner context and sends
            # its exact WMR-selected NCM to the canonical controller.
            served_port = JointSimulationPort(
                controller=_RecordingN5Controller(),
                repo_root=repo_root,
                cycle_substrate_context=context,
                artifact_store=store,
            )
            with pytest.raises(_ReachedN5Error):
                served_port(candidate=candidate, problem=problem, cycle_index=0)

        assert resolved_without_context.model_dump(mode="json") == expected.model_dump(mode="json")
        assert len(request_seen) == 1
        assert request_seen[0].world_model_record.content_hash == (
            context.world_model_record.content_hash
        )
        assert request_seen[0].engine_plan[0].ncm_spec.model_dump(mode="json") == (
            expected.model_dump(mode="json")
        )
        assert not (repo_root / ".tmp" / "gy-s-composed-wmr-cas").exists()
    finally:
        store.close()


def test_joint_port_resolves_exact_selected_candidate_ncm_view(
    tmp_path: Path,
) -> None:
    """N5's existing port consumes the full selected NCM ref, never its default ID view."""
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.ir.analytics.ncm import (
        candidate_ncm_spec_from_declaration,
    )
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationSyntheticModelDeclarationV1,
    )
    from polisyos.runtime.quality.generation_source import (
        GenerationSourceRepository,
        _candidate_simulation_write_options,
    )

    problem, context, _candidate = _cyc01_owner_bound_n5_case()
    tenant_id = "tenant-selected-ncm"
    cell_id = "cell-selected-ncm"
    job_id = "job-selected-ncm"
    run_id = "run-selected-ncm"
    declaration_fields = {
        "schema_version": ("policyos.runtime.candidate_simulation.synthetic_model_declaration.v1"),
        "profile_config_ref": "runtime-config:candidate-simulation:selected-ncm",
        "profile_content_hash": "sha256:" + "a" * 64,
        "profile_selection_ref": "sha256:" + "b" * 64,
        "target_world_slot": "agents.income",
        "outcome_variable": "firm_survival",
        "target_unit_id": "score",
        "outcome_unit_id": "score",
        "target_baseline": 2.0,
        "outcome_baseline": 10.0,
        "outcome_per_target_unit": 3.0,
        "outcome_noise_stddev": 0.01,
        "assumption": "declared_candidate_scm_not_empirically_grounded",
    }
    declaration_draft = CandidateSimulationSyntheticModelDeclarationV1.model_construct(
        **declaration_fields,
        content_hash="sha256:" + "0" * 64,
    )
    declaration = CandidateSimulationSyntheticModelDeclarationV1.model_validate(
        {
            **declaration_fields,
            "content_hash": gy_content_hash(
                declaration_draft.model_dump(mode="json", exclude={"content_hash"})
            ),
        }
    )
    selected_ncm = candidate_ncm_spec_from_declaration(declaration)
    store = FileSystemCAS(tmp_path / "selected-candidate-ncm-cas")
    repository = GenerationSourceRepository(store)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        default_options = _candidate_simulation_write_options(
            kind="ir.ncm_spec",
            schema_name="ir.ncm_spec",
            schema_version="1.0",
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            source_ref=declaration.profile_content_hash,
        )
        from polisyos.ir.model_layer.canon import CanonSpec, to_canonical_bytes

        store.put_bytes(
            to_canonical_bytes(
                selected_ncm.model_dump(mode="json"),
                CanonSpec(forbid_floats=False, exclude_none=False),
            ),
            default_options,
        )
        declaration_ref = repository.persist_candidate_model_declaration(
            declaration=declaration,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        selected_ref = repository.persist_candidate_ncm_selected_view(
            ncm_spec=selected_ncm,
            declaration_ref=declaration_ref,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            profile_content_hash=declaration.profile_content_hash,
        )
        selected_world = _record_with_selected_ncm_view(
            context.world_model_record,
            selected_ref,
        )
        port = JointSimulationPort(
            repo_root=tmp_path / "empty-repo",
            artifact_store=store,
        )
        resolved = port._resolve_joint_simulation_ncm(
            problem=problem,
            world_record=selected_world,
            selected_ncm_ref=selected_ref,
            declaration_ref=declaration_ref,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        assert resolved.model_dump(mode="json") == selected_ncm.model_dump(mode="json")
        assert selected_ref.manifest_profile_sha256 is not None
        assert selected_world.artifact_views is not None
        assert selected_world.artifact_views.ncm_refs == (selected_ref,)

        stripped_ref = selected_ref.model_copy(update={"manifest_profile_sha256": None})
        with pytest.raises(WorldModelRecordError) as raised:
            port._resolve_joint_simulation_ncm(
                problem=problem,
                world_record=selected_world,
                selected_ncm_ref=stripped_ref,
                declaration_ref=declaration_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
        assert raised.value.code == "joint_simulation_ncm_selected_view_not_wmr_bound"


def test_joint_port_refuses_same_id_sibling_ncm_views_before_n5(
    tmp_path: Path,
) -> None:
    """N5 binds the full selected profile identity, not only a shared blob ID."""
    from polisyos.core.artifacts.manifest import (
        artifact_ref_identity_key,
        input_ref_from_artifact_ref,
    )
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.ir.analytics.ncm import candidate_ncm_spec_from_declaration
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateScenarioN5Config,
        CandidateScenarioSetToRule,
        CandidateSimulationContextInputs,
        CandidateSimulationScenarioProfile,
        CandidateSimulationSyntheticModelDeclarationV1,
        candidate_simulation_profile_ref,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        ConfiguredCandidateSimulationContextAdmissionOwner,
        build_cycle_substrate_context,
    )
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from polisyos.runtime.quality.intervention_atom_binding import (
        intervention_atom_content_hash,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import HorizonSpec
    from polisyos.runtime.quality.world_model_record import (
        derive_candidate_scenario_world_model_record,
        world_model_record_content_hash,
    )

    problem, context, candidate = _cyc01_owner_bound_n5_case()
    tenant_id = "tenant-sibling-selected-ncm"
    cell_id = "cell-sibling-selected-ncm"
    job_id = "job-sibling-selected-ncm"
    run_id = "run-sibling-selected-ncm"
    store = FileSystemCAS(tmp_path / "sibling-selected-ncm-cas")
    repository = GenerationSourceRepository(store)
    context_inputs = CandidateSimulationContextInputs(
        substrate_registry=context.substrate_registry,
        selected_registry_entry_hashes=context.selected_registry_entry_hashes,
        world_model_record=context.world_model_record,
        intervention_substrate=context.intervention_substrate,
        candidate_levers=context.candidate_levers,
        transport_context=context.transport_context,
        source_pack_content_hash=context.source_pack_content_hash,
        substrate_input_content_hash=context.substrate_input_content_hash,
    )
    outcome = problem.outcome_of_interest.target_variable
    rule = CandidateScenarioSetToRule(
        operator_kind="set_to",
        parameter_id="selected-ncm-target",
        target_world_slot="agents.income",
        unit_id="score",
        minimum=0,
        maximum=1,
    )
    n5 = CandidateScenarioN5Config(
        budget_ref="budget://same-id-sibling-ncm",
        horizon=HorizonSpec(start=0, end=0, step=1),
        baseline_state={rule.target_world_slot: 2.0, outcome: 10.0},
    )
    limitations = (
        "scenario_only",
        "real_profile_not_established",
        "real_time_not_established",
        "grounding_not_established",
        "s8_blocked",
        "n9_not_admitted",
    )

    def declaration_for(label: str):
        profile_fields = {
            "profile_id": f"test.same-id-ncm.{label}",
            "profile_selection_ref": gy_content_hash(
                {"fixture": "same-id-sibling-ncm", "profile": label}
            ),
            "context_inputs": context_inputs,
            "rule": rule,
            "n5": n5,
            "limitations": limitations,
        }
        profile_draft = CandidateSimulationScenarioProfile.model_construct(
            **profile_fields,
            content_hash="sha256:" + "0" * 64,
        )
        profile = CandidateSimulationScenarioProfile.model_validate(
            {
                **profile_fields,
                "content_hash": gy_content_hash(
                    profile_draft.model_dump(mode="json", exclude={"content_hash"})
                ),
            }
        )
        declaration_fields = {
            "profile_config_ref": candidate_simulation_profile_ref(profile),
            "profile_content_hash": profile.content_hash,
            "profile_selection_ref": profile.profile_selection_ref,
            "target_world_slot": rule.target_world_slot,
            "outcome_variable": outcome,
            "target_unit_id": rule.unit_id,
            "outcome_unit_id": "score",
            "target_baseline": 2.0,
            "outcome_baseline": 10.0,
            "outcome_per_target_unit": 3.0,
            "outcome_noise_stddev": 0.01,
            "assumption": "declared_candidate_scm_not_empirically_grounded",
        }
        declaration_draft = CandidateSimulationSyntheticModelDeclarationV1.model_construct(
            **declaration_fields,
            content_hash="sha256:" + "0" * 64,
        )
        declaration = CandidateSimulationSyntheticModelDeclarationV1.model_validate(
            {
                **declaration_fields,
                "content_hash": gy_content_hash(
                    declaration_draft.model_dump(mode="json", exclude={"content_hash"})
                ),
            }
        )
        return profile, declaration

    selected_profile, selected_declaration = declaration_for("selected")
    sibling_profile, sibling_declaration = declaration_for("sibling")
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        selected_declaration_ref = repository.persist_candidate_model_declaration(
            declaration=selected_declaration,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        sibling_declaration_ref = repository.persist_candidate_model_declaration(
            declaration=sibling_declaration,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        selected_ncm = candidate_ncm_spec_from_declaration(selected_declaration)
        sibling_ncm = candidate_ncm_spec_from_declaration(sibling_declaration)
        selected_ncm_ref = repository.persist_candidate_ncm_selected_view(
            ncm_spec=selected_ncm,
            declaration_ref=selected_declaration_ref,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            profile_content_hash=selected_profile.content_hash,
        )
        sibling_ncm_ref = repository.persist_candidate_ncm_selected_view(
            ncm_spec=sibling_ncm,
            declaration_ref=sibling_declaration_ref,
            job_id=job_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            profile_content_hash=sibling_profile.content_hash,
        )

    assert selected_ncm.model_dump(mode="json") == sibling_ncm.model_dump(mode="json")
    assert selected_ncm_ref.artifact_id == sibling_ncm_ref.artifact_id
    assert artifact_ref_identity_key(selected_ncm_ref) != artifact_ref_identity_key(sibling_ncm_ref)
    selected_manifest = store.get_manifest(selected_ncm_ref)
    sibling_manifest = store.get_manifest(sibling_ncm_ref)
    assert selected_manifest.inputs == [
        input_ref_from_artifact_ref(
            selected_declaration_ref,
            role="candidate_model_declaration",
        )
    ]
    assert sibling_manifest.inputs == [
        input_ref_from_artifact_ref(
            sibling_declaration_ref,
            role="candidate_model_declaration",
        )
    ]
    assert selected_manifest.inputs != sibling_manifest.inputs

    base_record = context.world_model_record
    limited_draft = base_record.model_copy(
        update={
            "authority_status": "limited",
            "world_model_record_id": "world_model_record_0000000000000000",
            "content_hash": "sha256:" + "0" * 64,
        }
    )
    limited_hash = world_model_record_content_hash(limited_draft)
    limited_base = type(base_record).model_validate(
        {
            **limited_draft.model_dump(mode="json"),
            "world_model_record_id": (
                "world_model_record_" + limited_hash.removeprefix("sha256:")[:16]
            ),
            "content_hash": limited_hash,
        }
    )
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        substrate_registry_view_ref = ConfiguredCandidateSimulationContextAdmissionOwner(
            profiles=(),
            store=store,
        )._candidate_world_model_substrate_registry_view(
            world_model_record=limited_base,
            substrate_registry=context.substrate_registry,
        )
    selected_world = derive_candidate_scenario_world_model_record(
        limited_base,
        ncm_artifact_ref=selected_ncm_ref,
        declaration_content_hash=selected_declaration.content_hash,
        substrate_registry_view_ref=substrate_registry_view_ref,
    )
    sibling_world = derive_candidate_scenario_world_model_record(
        selected_world,
        ncm_artifact_ref=sibling_ncm_ref,
        declaration_content_hash=sibling_declaration.content_hash,
    )
    assert sibling_world.simulation_model_ref.ncm_refs == (
        str(selected_ncm_ref.artifact_id),
        str(sibling_ncm_ref.artifact_id),
    )
    assert sibling_world.artifact_views is not None
    assert sibling_world.artifact_views.ncm_refs == (
        selected_ncm_ref,
        sibling_ncm_ref,
    )

    port = JointSimulationPort(
        repo_root=tmp_path / "empty-repo",
        artifact_store=store,
    )
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        resolved = port._resolve_joint_simulation_ncm(
            problem=problem,
            world_record=selected_world,
            selected_ncm_ref=selected_ncm_ref,
            declaration_ref=selected_declaration_ref,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        with pytest.raises(WorldModelRecordError) as unbound:
            port._resolve_joint_simulation_ncm(
                problem=problem,
                world_record=selected_world,
                selected_ncm_ref=sibling_ncm_ref,
                declaration_ref=sibling_declaration_ref,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
        with pytest.raises(WorldModelRecordError) as ambiguous:
            port._resolve_joint_simulation_ncm(
                problem=problem,
                world_record=sibling_world,
            )
    assert resolved.model_dump(mode="json") == selected_ncm.model_dump(mode="json")
    assert unbound.value.code == "joint_simulation_ncm_selected_view_not_wmr_bound"
    assert ambiguous.value.code == "joint_simulation_ncm_spec_missing"

    sibling_context = build_cycle_substrate_context(
        design_problem_ref=context.design_problem_ref,
        domain=context.domain,
        substrate_registry=context.substrate_registry,
        selected_registry_entry_hashes=context.selected_registry_entry_hashes,
        world_model_record=sibling_world,
        intervention_substrate=context.intervention_substrate,
        candidate_levers=context.candidate_levers,
        transport_context=context.transport_context,
        source_pack_content_hash=context.source_pack_content_hash,
        substrate_input_content_hash=context.substrate_input_content_hash,
    )
    rebound_atoms = []
    for atom in candidate.intervention_atoms:
        rebound = atom.model_copy(
            update={"world_model_record_ref": sibling_world.world_model_record_id}
        )
        rebound = rebound.model_copy(
            update={"content_hash": intervention_atom_content_hash(rebound)}
        )
        rebound_atoms.append(type(atom).model_validate(rebound.model_dump(mode="python")))
    sibling_candidate = SimpleNamespace(
        candidate_id=candidate.candidate_id,
        atom=rebound_atoms[0],
        intervention_atoms=tuple(rebound_atoms),
    )
    controller_calls = []

    class _UnreachableN5Controller(JointSimulationHorizonController):
        def run(self, request: object) -> object:
            controller_calls.append(request)
            raise AssertionError("ambiguous selected NCM views must not reach N5")

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        blocked = JointSimulationPort(
            controller=_UnreachableN5Controller(),
            repo_root=tmp_path / "empty-repo",
            cycle_substrate_context=sibling_context,
            artifact_store=store,
        )(
            candidate=sibling_candidate,
            problem=problem,
            cycle_index=0,
        )
    assert blocked.status == "simulation_blocked"
    assert blocked.authority_blockers == ("joint_simulation_ncm_spec_missing",)
    assert controller_calls == []


def test_joint_port_falls_back_from_unbound_program_graph_to_owner_ncm(
    tmp_path: Path,
) -> None:
    """An unbound PG plan cannot suppress a later WMR-selected NCM plan."""

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality.joint_simulation_horizon import (
        EnginePlan,
        JointSimulationHorizonController,
        JointSimulationRequest,
    )

    store, _expected, ncm_ref = _runtime_ncm_fixture_store(tmp_path)
    unbound_store = FileSystemCAS(tmp_path / "unbound-program-store")
    request_seen: list[JointSimulationRequest] = []
    try:
        problem, context, candidate = _owner_n5_case_with_selected_ncm_ref(
            ncm_ref,
            artifact_store=store,
            tmp_path=tmp_path,
            runtime_hints={
                "joint_simulation_horizon": {"start": 0, "end": 0, "step": 1},
            },
        )
        owner_port = JointSimulationPort(
            repo_root=tmp_path / "empty-repo",
            cycle_substrate_context=context,
            artifact_store=store,
        )
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            owner_request = owner_port._build_joint_simulation_request(
                candidate=candidate,
                problem=problem,
            )

        assert len(owner_request.engine_plan) == 1
        assert owner_request.engine_plan[0].engine_kind == "ncm_parallel_worlds"
        unbound_program_plan = EnginePlan(
            engine_kind="program_graph",
            objective_ref="objective://firm_survival",
            eligibility_conditions=("acyclic", "state_transition"),
            program_store=unbound_store,
            program_base_state=object(),
        )
        ordered_request = owner_request.model_copy(
            update={
                "engine_plan": (unbound_program_plan, *owner_request.engine_plan),
                "baseline_state": {"firm_survival": 0.0},
            }
        )
        served_problem = problem.model_copy(
            update={"runtime_hints": {"joint_simulation_request": ordered_request}}
        )

        class _RecordingController(JointSimulationHorizonController):
            def run(self, concrete_request: JointSimulationRequest) -> object:
                request_seen.append(concrete_request)
                return super().run(concrete_request)

        recording_controller = _RecordingController()

        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            runtime_port = JointSimulationPort(
                controller=recording_controller,
                repo_root=tmp_path / "empty-repo",
                artifact_store=store,
            )
            observation = runtime_port(
                candidate=candidate,
                problem=served_problem,
                cycle_index=0,
            )
            caller_selected_plan = unbound_program_plan.model_copy(
                update={
                    "program_compilation_ref": ArtifactRef(
                        artifact_id="sha256:" + "a" * 64,
                        kind="compiler.compile_report",
                        media_type="application/json",
                        manifest_profile_sha256="sha256:" + "b" * 64,
                    )
                }
            )
            caller_selected_request = ordered_request.model_copy(
                update={"engine_plan": (caller_selected_plan, *owner_request.engine_plan)}
            )
            blocked = runtime_port(
                candidate=candidate,
                problem=problem.model_copy(
                    update={"runtime_hints": {"joint_simulation_request": caller_selected_request}}
                ),
                cycle_index=0,
            )

        assert observation.status == "joint_simulated"
        assert blocked.status == "simulation_blocked"
        assert blocked.authority_blockers == ("n5_program_compilation_owner_not_established",)
        assert len(request_seen) == 1
        assert request_seen[0].engine_plan[0].program_store is None
        assert request_seen[0].engine_plan[0].program_base_state is None
        assert [
            (item["engine_kind"], item["decision"])
            for item in observation.diagnostics["engine_decisions"]
        ] == [
            ("program_graph", "unsupported"),
            ("ncm_parallel_worlds", "selected"),
        ]
    finally:
        for backing_store in (unbound_store, store):
            close = getattr(backing_store, "close", None)
            if callable(close):
                close()


def test_owner_program_graph_n5_consumes_distinct_wmr_states_and_n8_keeps_limits(
    tmp_path: Path,
) -> None:
    """The ordinary owner request builder consumes different WMR state at N5."""

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JOINT_SIMULATION_HORIZON_SCHEMA_VERSION,
    )

    low = _owner_program_graph_n5_witness(
        tmp_path / "low",
        income_values=(1000.0, 2000.0),
    )
    high = _owner_program_graph_n5_witness(
        tmp_path / "high",
        income_values=(4000.0, 8000.0),
        problem_seed=low.problem,
    )
    try:
        assert gy_content_hash(low.problem.model_dump(mode="json")) == gy_content_hash(
            high.problem.model_dump(mode="json")
        )
        assert low.context.design_problem_ref == high.context.design_problem_ref
        assert low.candidate.candidate_id == high.candidate.candidate_id
        assert low.simulation.status == high.simulation.status == "joint_simulated"
        assert (
            low.result.schema_version
            == high.result.schema_version
            == JOINT_SIMULATION_HORIZON_SCHEMA_VERSION
        )
        assert low.result.horizon == high.result.horizon
        assert low.result.selected_outcomes == high.result.selected_outcomes

        persisted_limitation_codes = {
            "exec_plan_provenance_not_established",
            "horizon_time_alignment_not_established",
        }
        values = []
        for witness, expected_income in (
            (low, (1000.0, 2000.0)),
            (high, (4000.0, 8000.0)),
        ):
            state_record = witness.result.state_consumption
            assert state_record is not None
            assert state_record.exec_plan_provenance == "not_established"
            assert state_record.horizon_time_alignment == "not_established"
            assert state_record.world_model_record_content_hash == (
                witness.world_model_build.record.content_hash
            )
            assert state_record.input_bindings_ref == (
                witness.world_model_build.record.foundry_binding_ref.input_bindings_ref
            )
            assert state_record.bound_state_snapshot_ref == str(
                witness.world_model_build.bound_state_snapshot_ref.artifact_id
            )
            assert state_record.state_slot_digest == (
                witness.world_model_build.record.foundry_binding_ref.state_slot_digest
            )
            assert state_record.selected_state_slots
            assert tuple(item.slot_id for item in state_record.selected_state_slots) == tuple(
                sorted(item.slot_id for item in state_record.selected_state_slots)
            )
            assert all(item.state_path is not None for item in state_record.selected_state_slots)
            assert state_record.selected_slot_paths == tuple(
                sorted({item.state_path for item in state_record.selected_state_slots})
            )
            assert state_record.program_graph_ref in (
                witness.world_model_build.record.simulation_model_ref.program_graph_refs
            )
            actual_income = tuple(
                float(value) for value in witness.world_model_build.bound_global_state.agents.income
            )
            assert actual_income == pytest.approx(expected_income)
            assert persisted_limitation_codes.issubset(
                witness.result.promotion_ready_value_packet["authority_blockers"]
            )
            with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
                value = generation_cycle_module._DefaultSimulationBoundFoundryValuePort(
                    repo_root=REPO_ROOT,
                    cycle_substrate_context=witness.context,
                    artifact_store=witness.store,
                )(
                    candidate=witness.candidate,
                    simulation=witness.simulation,
                    problem=witness.problem,
                    cycle_index=0,
                )
            assert value.status == "value_conditional", (
                value.status,
                value.reason,
                value.authority_blockers,
            )
            assert value.evaluation_mode == "simulate_only"
            assert value.decision_grade == "low"
            assert persisted_limitation_codes.issubset(value.authority_blockers)
            joint = witness.result.trajectory_for(
                "joint",
                ("income_subsidy", "balance_grant"),
            )
            values.append(joint.points[-1].outcomes["firm_survival"])

        assert low.result.state_consumption.state_blob_content_hash != (
            high.result.state_consumption.state_blob_content_hash
        )
        assert low.result.state_consumption.program_graph_ref == (
            high.result.state_consumption.program_graph_ref
        )
        assert low.result.state_consumption.exec_plan_ref == (
            high.result.state_consumption.exec_plan_ref
        )
        assert values[0] != pytest.approx(values[1])
    finally:
        low.store.close()
        high.store.close()


def test_n5_fresh_reader_binds_canonical_json_state_types(tmp_path: Path) -> None:
    """Fresh N5 readers bind complete JSON-ready state identity, including scalar types."""

    from polisyos.core.artifacts.manifest import SchemaInfo
    from polisyos.core.artifacts.store import PutOptions
    from polisyos.runtime.quality.joint_simulation_horizon import (
        HorizonSpec,
        JointSimulationHorizonController,
        JointSimulationResult,
        build_content_bound_simulation_receipt,
    )
    from tests.unit.runtime.quality.test_joint_simulation_horizon import _request
    from tools.quality.validation import (
        check_layer3_gy_joint_simulation_horizon_contract as contract,
    )

    request = _request().model_copy(
        update={"horizon": HorizonSpec(start=0, end=0, step=1), "replications": 2}
    )
    from polisyos.core.security.tenant_context import tenant_scope
    from tests.unit.remediation.test_cyc_02 import _persist_legacy_n5_result

    current = JointSimulationHorizonController().run(request)
    canon_spec = canon.CanonSpec(forbid_floats=False, forbid_nan_inf=True)
    cas = FileSystemCAS(tmp_path / "typed-state-fresh-cas")

    def _with_receipt(value: dict[str, Any]) -> dict[str, Any]:
        value.pop("receipt", None)
        value["receipt"] = build_content_bound_simulation_receipt(
            engine_kind=result.receipt.engine_kind,
            payload=value,
            diagnostics=value["diagnostics"],
        ).model_dump(mode="json")
        return value

    def _sample_point(
        value: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        for trajectory in value["trajectories"]:
            for point in trajectory["points"]:
                summary = point.get("replication_sampling")
                sidecar = point.get("engine_state", {}).get("replication_engine_states")
                if (
                    isinstance(summary, dict)
                    and isinstance(sidecar, list)
                    and len(sidecar) == 2
                    and len(summary.get("samples", ())) == 2
                    and "income_delta"
                    in summary["samples"][0].get("engine_state", {}).get("intervention", {})
                ):
                    return point, summary["samples"][0]["engine_state"], sidecar[0]
        raise AssertionError("actual NCM producer result lacks its intervention state sample")

    def _persist_and_load(value: dict[str, Any]) -> JointSimulationResult:
        ref = cas.put_json(
            value,
            PutOptions(
                kind=generation_cycle_module.JOINT_SIMULATION_RESULT_ARTIFACT_KIND,
                media_type="application/json",
                schema=SchemaInfo(
                    name=generation_cycle_module.JOINT_SIMULATION_RESULT_ARTIFACT_SCHEMA,
                    version="4.0.0",
                ),
            ),
            canon_spec=canon_spec,
        )
        return generation_cycle_module.load_joint_simulation_result(ref, store=cas)

    try:
        # Keep both the complete current quality-gate wire and actual v4 history.
        projection = contract._replication_sampling_projection(current)
        assert not contract._replication_sampling_issues(projection, expected_count=2)
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            source_ref = generation_cycle_module.persist_joint_simulation_result(current, store=cas)
        _, result = _persist_legacy_n5_result(
            current, store=cas, source_ref=source_ref, schema_version=4
        )
        payload = copy.deepcopy(result.content_bound_payload())
        _, sample_state, sidecar_state = _sample_point(payload)
        current_altered = copy.deepcopy(projection)
        _, current_sample, _ = _sample_point(current_altered)
        current_sample["intervention"]["income_delta"] = True
        issues = contract._replication_sampling_issues(current_altered, expected_count=2)
        assert len(issues) == 1 and issues[0]["code"] == "replication_typed_result_invalid"
        assert "replication_engine_state_binding_mismatch" in issues[0]["detail"]
        assert type(sample_state["intervention"]["income_delta"]) is float
        assert type(sidecar_state["intervention"]["income_delta"]) is float
        assert sample_state == sidecar_state
        assert canon.to_canonical_bytes(sample_state, canon_spec) == canon.to_canonical_bytes(
            sidecar_state, canon_spec
        )
        assert not contract._replication_sampling_issues(payload, expected_count=2)
        original = _with_receipt(copy.deepcopy(payload))
        JointSimulationResult.model_validate(original)
        assert (
            _persist_and_load(original).schema_version
            == "policyos.runtime.joint_simulation_horizon.v4"
        )

        for replacement, python_equal, canonical_equal in (
            (True, True, False),
            (1, True, False),
            (1.0, True, True),
            ("1", False, False),
        ):
            altered = copy.deepcopy(payload)
            _, altered_sample, altered_sidecar = _sample_point(altered)
            altered_sample["intervention"]["income_delta"] = replacement
            assert (altered_sample == altered_sidecar) is python_equal
            assert (
                canon.to_canonical_bytes(altered_sample, canon_spec)
                == canon.to_canonical_bytes(altered_sidecar, canon_spec)
            ) is canonical_equal
            altered = _with_receipt(altered)
            issues = contract._replication_sampling_issues(altered, expected_count=2)
            if canonical_equal:
                JointSimulationResult.model_validate(altered)
                assert not issues
                continue
            with pytest.raises(ValueError, match="replication_engine_state_binding_mismatch"):
                JointSimulationResult.model_validate(altered)
            assert "replication_engine_state_binding_mismatch" in {
                issue["code"] for issue in issues
            }
            if replacement is True:
                with pytest.raises(generation_cycle_module.GenerationCycleError) as exc_info:
                    _persist_and_load(altered)
                assert exc_info.value.code == "joint_simulation_result_integrity_invalid"
                assert "replication_engine_state_binding_mismatch" in str(exc_info.value.__cause__)

        ordered = copy.deepcopy(payload)
        for index, trajectory in enumerate(ordered["trajectories"]):
            # The pairwise summary binds singleton and pairwise engine states;
            # mutate the joint-only state here so this probe isolates JSON type
            # and ordering instead of invalidating a derived interaction sample.
            if trajectory["run_level"] != "joint":
                continue
            for point_index, ordered_point in enumerate(trajectory["points"]):
                summary = ordered_point["replication_sampling"]
                sidecar = ordered_point["engine_state"]["replication_engine_states"]
                for state_index, sample in enumerate(summary["samples"]):
                    marker = f"trajectory-{index}-point-{point_index}-draw-{state_index}"
                    sample["engine_state"]["r7_order_control"] = marker
                    sidecar[state_index]["r7_order_control"] = marker
        ordered = _with_receipt(ordered)
        JointSimulationResult.model_validate(ordered)
        for trajectory in ordered["trajectories"]:
            for ordered_point in trajectory["points"]:
                ordered_point["engine_state"]["replication_engine_states"].reverse()
        ordered = _with_receipt(ordered)
        with pytest.raises(ValueError, match="replication_engine_state_binding_mismatch"):
            JointSimulationResult.model_validate(ordered)
        assert "replication_engine_state_binding_mismatch" in {
            issue["code"]
            for issue in contract._replication_sampling_issues(ordered, expected_count=2)
        }

        removed_sidecar = copy.deepcopy(payload)
        removed_point = removed_sidecar["trajectories"][0]["points"][0]
        removed_point["engine_state"]["replication_engine_states"].pop()
        removed_sidecar = _with_receipt(removed_sidecar)
        with pytest.raises(ValueError, match="replication_engine_state_denominator_mismatch"):
            JointSimulationResult.model_validate(removed_sidecar)
        assert "replication_engine_state_denominator_invalid" in {
            issue["code"]
            for issue in contract._replication_sampling_issues(removed_sidecar, expected_count=2)
        }

        malformed = copy.deepcopy(payload)
        _, malformed_sample, _ = _sample_point(malformed)
        malformed_sample["intervention"]["income_delta"] = float("nan")
        with pytest.raises(ValueError, match="replication_sample_engine_state_not_canonical_json"):
            JointSimulationResult.model_validate(malformed)
        assert "replication_engine_state_not_canonical_json" in {
            issue["code"]
            for issue in contract._replication_sampling_issues(malformed, expected_count=2)
        }
    finally:
        close = getattr(cas, "close", None)
        if callable(close):
            close()


def test_owner_program_graph_n5_consumes_selected_wmr_view_and_rejects_sibling(
    tmp_path: Path,
) -> None:
    """N5 executes the exact graph view named by WMRv2, not its same-blob sibling."""

    from polisyos.core.artifacts import WarningRecord
    from polisyos.core.artifacts.store import PutOptions
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.pdc import WorldModelArtifactViews, WorldModelRecord
    from polisyos.runtime.quality.world_model_record import (
        load_world_model_record,
        world_model_record_content_hash,
    )

    witness = _owner_program_graph_n5_witness(
        tmp_path,
        income_values=(1000.0, 2000.0),
        select_program_graph_view=True,
    )
    try:
        record = witness.world_model_build.record
        assert record.artifact_views is not None
        selected_graph_ref = record.artifact_views.program_graph_refs[0]
        assert selected_graph_ref.manifest_profile_sha256 is not None
        assert witness.result.state_consumption is not None
        assert witness.result.state_consumption.program_graph_ref == str(
            selected_graph_ref.artifact_id
        )
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            assert (
                load_world_model_record(
                    witness.store,
                    witness.world_model_build.record_ref,
                )
                == record
            )

            selected_manifest = witness.store.get_manifest(selected_graph_ref)
            sibling_graph_ref = witness.store.put_bytes(
                witness.store.get_bytes(selected_graph_ref),
                PutOptions(
                    kind=selected_manifest.kind,
                    media_type=selected_manifest.media_type,
                    schema=selected_manifest.artifact_schema,
                    inputs=selected_manifest.inputs,
                    canon=selected_manifest.canon,
                    warnings=[
                        WarningRecord(
                            code="fixture.sibling_program_graph_view",
                            msg="The same graph bytes have a different manifest profile.",
                        )
                    ],
                ),
                return_selected_profile=True,
            )
            assert sibling_graph_ref.manifest_profile_sha256 is not None
            assert sibling_graph_ref.artifact_id == selected_graph_ref.artifact_id
            assert sibling_graph_ref.manifest_profile_sha256 != (
                selected_graph_ref.manifest_profile_sha256
            )
            sibling_views = WorldModelArtifactViews.model_validate(
                {
                    **record.artifact_views.model_dump(mode="python"),
                    "program_graph_refs": (sibling_graph_ref,),
                }
            )
            draft = record.model_copy(
                update={
                    "artifact_views": sibling_views,
                    "world_model_record_id": "world_model_record_0000000000000000",
                    "content_hash": "sha256:" + "0" * 64,
                }
            )
            sibling_hash = world_model_record_content_hash(draft)
            sibling_record = WorldModelRecord.model_validate(
                {
                    **draft.model_dump(mode="json"),
                    "world_model_record_id": (
                        f"world_model_record_{sibling_hash.removeprefix('sha256:')[:16]}"
                    ),
                    "content_hash": sibling_hash,
                }
            )
            sibling_context, sibling_candidate = _rebind_owner_cycle_record(
                witness.context,
                witness.candidate,
                sibling_record,
            )
            sibling_port = JointSimulationPort(
                repo_root=REPO_ROOT,
                cycle_substrate_context=sibling_context,
                artifact_store=witness.store,
            )
            request = sibling_port._build_joint_simulation_request(
                candidate=sibling_candidate,
                problem=witness.problem,
            )
            with pytest.raises(
                WorldModelRecordError,
                match="n5_program_graph_view_not_wmr_bound",
            ):
                sibling_port._bound_program_plan(request, request.engine_plan[0])
    finally:
        witness.store.close()


def test_n5_snapshot_reader_recognizes_2_3_but_refuses_sparse_method_layout() -> None:
    assert _n5_snapshot_manifest_version(schema_version="2.2", layout=None) == "2.2.0"
    assert _n5_snapshot_manifest_version(schema_version="2.3", layout=None) is None
    with pytest.raises(
        generation_cycle_module.WorldModelRecordError,
        match="n5_bound_state_snapshot_layout_not_global_state",
    ):
        _n5_snapshot_manifest_version(
            schema_version="2.3",
            layout="method_input_slots",
        )


def test_owner_program_graph_n5_consumes_selected_state_blob_view(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N5 replays a v2.2 selected state-blob view bound by its wrapper lineage."""

    from polisyos.core.contracts.foundry import StateSnapshot
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.foundry.execute._internal.models import load_model
    from polisyos.foundry.execute._internal.snapshots import load_state_snapshot

    witness = _owner_program_graph_n5_witness(
        tmp_path,
        income_values=(1000.0, 2000.0),
        select_state_blob_view=True,
        monkeypatch=monkeypatch,
    )
    try:
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            snapshot = load_model(
                witness.store,
                witness.world_model_build.bound_state_snapshot_ref,
                StateSnapshot,
            )
            wrapper_manifest = witness.store.get_manifest(
                witness.world_model_build.bound_state_snapshot_ref.artifact_id
            )
            tiny = core_contracts.ModelStateResourceLimits(max_snapshot_payload_bytes=1)
            controller = JointSimulationHorizonController(model_state_limits=tiny)
            with pytest.raises(ValueError, match="n5_model_state_limits_mismatch"):
                JointSimulationPort(
                    controller=controller,
                    model_state_limits=core_contracts.ModelStateResourceLimits(),
                )
            restricted = JointSimulationPort(
                controller=controller,
                repo_root=REPO_ROOT,
                cycle_substrate_context=witness.context,
                artifact_store=witness.store,
            )
            blocked = restricted(
                candidate=witness.candidate, problem=witness.problem, cycle_index=0
            )
            assert blocked.status == "simulation_blocked"
            assert "canon_profile_bounded_bytes_exceeded" in blocked.authority_blockers
            assert blocked.diagnostics["program_binding_failures"]
            replayed = load_state_snapshot(
                witness.store,
                snapshot_ref=witness.world_model_build.bound_state_snapshot_ref,
            )

        assert snapshot.schema_version == "2.2"
        assert snapshot.state_ref.manifest_profile_sha256 is not None
        assert snapshot.lineage_inputs is not None
        assert snapshot.lineage_inputs[-1].manifest_profile_sha256 == (
            snapshot.state_ref.manifest_profile_sha256
        )
        assert wrapper_manifest.inputs == snapshot.lineage_inputs
        assert witness.simulation.status == "joint_simulated"
        assert witness.result.state_consumption is not None
        assert witness.result.state_consumption.state_blob_content_hash == str(
            snapshot.state_ref.artifact_id
        )
        assert tuple(float(value) for value in replayed.agents.income) == pytest.approx(
            (1000.0, 2000.0)
        )
    finally:
        witness.store.close()


def test_owner_program_graph_n5_rejects_state_ref_selector_removal_with_markers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persisted selector-free snapshot cannot retain selected lineage markers."""

    from polisyos.core.artifacts.manifest import SchemaInfo, input_ref_from_artifact_ref
    from polisyos.core.artifacts.store import PutOptions
    from polisyos.core.contracts.foundry import (
        FoundryInputBindings,
        FoundryInputBindingsRef,
        StateSnapshot,
        StateSnapshotRef,
    )
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.foundry.execute._internal.models import load_model
    from polisyos.runtime.quality.world_model_record import (
        WorldModelRecordError,
        load_world_model_record,
        persist_world_model_record,
        world_model_artifact_views,
        world_model_record_content_hash,
    )

    witness = _owner_program_graph_n5_witness(
        tmp_path,
        income_values=(1000.0, 2000.0),
        select_state_blob_view=True,
        monkeypatch=monkeypatch,
    )
    try:
        record = witness.world_model_build.record
        views = world_model_artifact_views(record)
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            original_snapshot_ref = StateSnapshotRef.model_validate(
                views.bound_state_snapshot_ref.model_dump(mode="python")
            )
            snapshot = load_model(witness.store, original_snapshot_ref, StateSnapshot)
            selected_profile = snapshot.state_ref.manifest_profile_sha256
            assert snapshot.schema_version == "2.2"
            assert selected_profile is not None
            assert snapshot.lineage_inputs is not None
            assert snapshot.lineage_inputs[-1].manifest_profile_sha256 == selected_profile
            assert (
                witness.store.get_manifest(original_snapshot_ref).inputs == snapshot.lineage_inputs
            )

            # Persist a genuinely changed wrapper: the state_ref loses its
            # selected manifest selector while the v2.2 lineage edge and
            # wrapper manifest keep the original selected profile.
            unselected_state_ref = snapshot.state_ref.model_copy(
                update={"manifest_profile_sha256": None}
            )
            selector_removed_snapshot = snapshot.model_copy(
                update={"state_ref": unselected_state_ref}
            )
            new_snapshot_raw_ref = witness.store.put_json(
                selector_removed_snapshot,
                PutOptions(
                    kind="foundry.state_snapshot",
                    media_type="application/json",
                    schema=SchemaInfo(
                        name="polisyos.core.StateSnapshot",
                        version="2.2.0",
                    ),
                    inputs=selector_removed_snapshot.lineage_inputs,
                ),
            )
            new_snapshot_ref = StateSnapshotRef.model_validate(
                new_snapshot_raw_ref.model_dump(mode="python")
            )
            assert new_snapshot_ref.artifact_id != original_snapshot_ref.artifact_id
            assert witness.store.verify(new_snapshot_ref).ok
            persisted_snapshot = load_model(
                witness.store,
                new_snapshot_ref,
                StateSnapshot,
            )
            assert persisted_snapshot.state_ref.manifest_profile_sha256 is None
            assert persisted_snapshot.lineage_inputs is not None
            assert persisted_snapshot.lineage_inputs[-1].manifest_profile_sha256 == selected_profile
            assert witness.store.get_manifest(new_snapshot_ref).inputs == (
                persisted_snapshot.lineage_inputs
            )

            original_bindings = load_model(
                witness.store,
                views.input_bindings_ref,
                FoundryInputBindings,
            )
            selector_removed_bindings = original_bindings.model_copy(
                update={"bound_state_snapshot_ref": new_snapshot_ref}
            )
            binding_inputs = [
                input_ref_from_artifact_ref(
                    selector_removed_bindings.data_snapshot_ref,
                    role="input.data_snapshot_ref",
                ),
                input_ref_from_artifact_ref(
                    selector_removed_bindings.registry_bundle_ref,
                    role="input.registry_bundle_ref",
                ),
                input_ref_from_artifact_ref(
                    new_snapshot_ref,
                    role="artifact.bound_state_snapshot_ref",
                ),
            ]
            if selector_removed_bindings.quality_report_ref is not None:
                binding_inputs.append(
                    input_ref_from_artifact_ref(
                        selector_removed_bindings.quality_report_ref,
                        role="input.quality_report_ref",
                    )
                )
            new_bindings_raw_ref = witness.store.put_json(
                selector_removed_bindings,
                PutOptions(
                    kind="foundry.input_bindings",
                    media_type="application/json",
                    schema=SchemaInfo(
                        name="polisyos.core.FoundryInputBindings",
                        version="1.0",
                    ),
                    inputs=binding_inputs,
                ),
            )
            new_bindings_ref = FoundryInputBindingsRef.model_validate(
                new_bindings_raw_ref.model_dump(mode="python")
            )
            assert witness.store.verify(new_bindings_ref).ok

            report_payload = canon.from_canonical_bytes(
                witness.store.get_bytes(views.input_binding_report_ref)
            )
            assert report_payload["schema_version"] == "1.1"
            report_payload["bound_state_snapshot_ref"] = new_snapshot_ref.model_dump(mode="json")
            report_inputs = [
                input_ref_from_artifact_ref(
                    new_bindings_ref,
                    role="artifact.input_bindings_ref",
                ),
                input_ref_from_artifact_ref(
                    new_snapshot_ref,
                    role="artifact.bound_state_snapshot_ref",
                ),
                input_ref_from_artifact_ref(
                    selector_removed_bindings.data_snapshot_ref,
                    role="input.data_snapshot_ref",
                ),
                input_ref_from_artifact_ref(
                    selector_removed_bindings.registry_bundle_ref,
                    role="input.registry_bundle_ref",
                ),
            ]
            if selector_removed_bindings.quality_report_ref is not None:
                report_inputs.append(
                    input_ref_from_artifact_ref(
                        selector_removed_bindings.quality_report_ref,
                        role="input.quality_report_ref",
                    )
                )
            new_report_ref = witness.store.put_json(
                report_payload,
                PutOptions(
                    kind="foundry.input_binding_report",
                    media_type="application/json",
                    schema=SchemaInfo(
                        name="polisyos.core.FoundryInputBindingReport",
                        version="1.1",
                    ),
                    inputs=report_inputs,
                ),
            )
            assert witness.store.verify(new_report_ref).ok

        selector_removed_views = type(views).model_validate(
            {
                **views.model_dump(mode="python"),
                "input_bindings_ref": new_bindings_ref,
                "bound_state_snapshot_ref": new_snapshot_ref,
                "input_binding_report_ref": new_report_ref,
            }
        )
        state_slot_digest = gy_content_hash(
            {
                "bound_state_snapshot_ref": str(new_snapshot_ref.artifact_id),
                "policy_slot_map": [
                    item.model_dump(mode="json") for item in record.policy_slot_map
                ],
            }
        )
        foundry_binding_ref = record.foundry_binding_ref.model_copy(
            update={
                "input_bindings_ref": str(new_bindings_ref.artifact_id),
                "bound_state_snapshot_ref": str(new_snapshot_ref.artifact_id),
                "mapping_rules_ref": str(new_report_ref.artifact_id),
                "state_slot_digest": state_slot_digest,
            }
        )
        draft = record.model_copy(
            update={
                "artifact_views": selector_removed_views,
                "foundry_binding_ref": foundry_binding_ref,
                "world_model_record_id": "world_model_record_0000000000000000",
                "content_hash": "sha256:" + "0" * 64,
            }
        )
        record_hash = world_model_record_content_hash(draft)
        selector_removed_record = type(record).model_validate(
            {
                **draft.model_dump(mode="json"),
                "world_model_record_id": (
                    f"world_model_record_{record_hash.removeprefix('sha256:')[:16]}"
                ),
                "content_hash": record_hash,
            }
        )
        assert selector_removed_record.artifact_views is not None
        assert (
            selector_removed_record.artifact_views.bound_state_snapshot_ref.artifact_id
            == new_snapshot_ref.artifact_id
        )
        assert selector_removed_record.foundry_binding_ref.bound_state_snapshot_ref == str(
            new_snapshot_ref.artifact_id
        )
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            selector_removed_record_ref = persist_world_model_record(
                witness.store,
                selector_removed_record,
            )
            persisted_record = load_world_model_record(
                witness.store,
                selector_removed_record_ref,
            )
        assert persisted_record == selector_removed_record

        context, candidate = _rebind_owner_cycle_record(
            witness.context,
            witness.candidate,
            persisted_record,
        )
        port = JointSimulationPort(
            repo_root=REPO_ROOT,
            cycle_substrate_context=context,
            artifact_store=witness.store,
        )
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            request = port._build_joint_simulation_request(
                candidate=candidate,
                problem=witness.problem,
            )
            assert request.engine_plan[0].engine_kind == "program_graph"
            with pytest.raises(
                WorldModelRecordError,
                match="n5_bound_state_lineage_mismatch",
            ):
                port._bound_program_plan(request, request.engine_plan[0])
    finally:
        witness.store.close()


def test_owner_program_graph_n5_state_handoff_removal_probe_keeps_markers_red(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing only the state assignment makes behavior fail while markers stay."""

    from polisyos.core.security.tenant_context import tenant_scope

    original = JointSimulationPort._bound_program_plan
    common_state: list[Any] = []

    def without_state_handoff(
        self: JointSimulationPort,
        request: Any,
        plan: Any,
    ) -> tuple[Any, Any]:
        owner_plan, consumption = original(self, request, plan)
        assert owner_plan.program_base_ref is not None
        assert owner_plan.program_base_state is not None
        if not common_state:
            common_state.append(owner_plan.program_base_state)
        return owner_plan.model_copy(update={"program_base_state": common_state[0]}), consumption

    monkeypatch.setattr(JointSimulationPort, "_bound_program_plan", without_state_handoff)
    low = _owner_program_graph_n5_witness(
        tmp_path / "low",
        income_values=(1000.0, 2000.0),
    )
    high = _owner_program_graph_n5_witness(
        tmp_path / "high",
        income_values=(4000.0, 8000.0),
        problem_seed=low.problem,
    )
    try:
        first = low.result.state_consumption
        second = high.result.state_consumption
        assert first is not None and second is not None
        assert first.world_model_record_content_hash == low.context.world_model_record.content_hash
        assert (
            second.world_model_record_content_hash == high.context.world_model_record.content_hash
        )
        assert first.bound_state_snapshot_ref != second.bound_state_snapshot_ref
        assert first.state_blob_content_hash != second.state_blob_content_hash
        assert first.state_slot_digest != second.state_slot_digest
        assert first.program_graph_ref == second.program_graph_ref
        assert first.exec_plan_ref == second.exec_plan_ref

        def joint_outcome(witness: _OwnerProgramGraphN5Witness) -> float:
            return (
                witness.result.trajectory_for(
                    "joint",
                    ("income_subsidy", "balance_grant"),
                )
                .points[-1]
                .outcomes["firm_survival"]
            )

        # The first owner-resolved state is reused for both calls. The second
        # run retains its WMR markers, but its behavioral input is wrong.
        with pytest.raises(AssertionError):
            assert joint_outcome(low) != pytest.approx(joint_outcome(high))
    finally:
        low.store.close()
        high.store.close()

    ncm_store, _expected_ncm, ncm_ref = _runtime_ncm_fixture_store(tmp_path / "ncm-control")
    try:
        # Match the canonical _request() fixture: firm_survival is a probability
        # with an explicit unit-survival reference of 1.0. This is a candidate-
        # only NCM control comparator, not observed or promotion evidence.
        ncm_control_hints = {
            "joint_simulation_horizon": {"start": 0, "end": 0, "step": 1},
            "joint_simulation_baseline_state": {"firm_survival": 1.0},
        }
        problem, context, candidate = _owner_n5_case_with_selected_ncm_ref(
            ncm_ref,
            artifact_store=ncm_store,
            tmp_path=tmp_path / "ncm-control",
            runtime_hints=ncm_control_hints,
        )
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            control = JointSimulationPort(
                repo_root=REPO_ROOT,
                cycle_substrate_context=context,
                artifact_store=ncm_store,
            )(
                candidate=candidate,
                problem=problem,
                cycle_index=0,
            )
        assert control.status == "joint_simulated"
        assert control.diagnostics["engine_decisions"][-1]["engine_kind"] == ("ncm_parallel_worlds")
    finally:
        ncm_store.close()


@pytest.mark.asyncio
async def test_generation_cycle_serves_persisted_n5_into_default_n8_value_port(
    tmp_path: Path,
) -> None:
    """B26: the ordinary N6 run reaches N5, persists it, and N8 reads that exact result."""

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality.generation_cycle import (
        load_joint_simulation_result,
        simulation_evaluation_input_ref,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JOINT_SIMULATION_HORIZON_SCHEMA_VERSION,
    )

    store, _expected_ncm, ncm_ref = _runtime_ncm_fixture_store(tmp_path)
    hints = {
        "joint_simulation_horizon": {"start": 0, "end": 0, "step": 1},
        "joint_simulation_baseline_state": {"firm_survival": 0.0},
    }
    problem, context, candidate = _owner_n5_case_with_selected_ncm_ref(
        ncm_ref,
        artifact_store=store,
        tmp_path=tmp_path,
        runtime_hints=hints,
    )

    class _ControlledN4:
        async def __call__(self, generated_problem: DesignProblem, *, cycle_index: int) -> Any:
            assert generated_problem.design_problem_id == problem.design_problem_id
            assert cycle_index == 0
            return _GenerationResult(
                status="generated",
                candidates=(candidate,),
                surrogate_rankings=(
                    _Ranking(candidate_id=candidate.candidate_id, score=0.9, voi_estimate=4.0),
                ),
            )

    def limited_candidate_grounding(
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> CandidateGroundingObservation:
        del problem, cycle_index, generation_result
        return CandidateGroundingObservation(
            candidate_id=candidate.candidate_id,
            status="grounding_unavailable",
            grounding_score=0.2,
            issue_codes=("controlled_profile_grounding_unavailable",),
            grounding_source="grounding_unavailable",
        )

    controller = GenerationCycleController(
        generation_port=_ControlledN4(),
        grounding_port=limited_candidate_grounding,
        repo_root=tmp_path,
        cycle_substrate_context=context,
        artifact_store=store,
        authority_scope="contract_testing",
    )
    assert isinstance(controller._simulation_port, JointSimulationPort)
    assert controller._simulation_port._artifact_store is store
    assert controller._value_port.artifact_store is store

    try:
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            run = await controller.run(
                problem,
                budget_state=_budget(),
                min_cycles=1,
                max_cycles=1,
            )
            assert run.synthetic is True
            cycle = run.cycles[0]
            assert cycle.simulation.status == "joint_simulated"
            assert cycle.simulation.simulation_result_ref is not None
            simulation_blockers = cycle.simulation.authority_blockers
            assert "interaction_evidence_incomplete" not in simulation_blockers
            assert cycle.value_port.status == "value_conditional"
            assert cycle.value_port.evaluation_mode == "simulate_only"
            assert cycle.value_port.decision_grade == "low"
            value_blockers = cycle.value_port.authority_blockers
            assert "standard_error_not_estimated" in value_blockers
            assert "interaction_sampling_not_established" in value_blockers
            assert "interaction_numeric_classification_unsupported" in value_blockers
            assert cycle.value_port.numeric_interaction == "unsupported"
            assert cycle.value_port.numeric_interaction_basis == "not_established"
            assert cycle.value_port.interaction_sampling_status == "standard_error_not_estimated"
            assert "interaction_evidence_incomplete" not in value_blockers
            assert "simulation_only_k_sim_not_world_evidence" in (
                cycle.value_port.authority_blockers
            )
            assert (
                simulation_evaluation_input_ref(
                    cycle.simulation,
                    artifact_store=store,
                )
                is None
            )
            persisted = load_joint_simulation_result(
                cycle.simulation.simulation_result_ref,
                store=store,
                expected_world_model_record_content_hash=(context.world_model_record.content_hash),
                expected_atom_ids=tuple(
                    atom.intervention_id for atom in candidate.intervention_atoms
                ),
                expected_selected_outcomes=("firm_survival",),
            )

        assert persisted.atom_ids == tuple(
            atom.intervention_id for atom in candidate.intervention_atoms
        )
        assert persisted.selected_outcomes == ("firm_survival",)
        assert persisted.world_model_record_content_hash == context.world_model_record.content_hash
        assert persisted.schema_version == JOINT_SIMULATION_HORIZON_SCHEMA_VERSION
        assert all(
            point.replication_sampling is not None
            and point.replication_sampling.status == "standard_error_not_estimated"
            and point.replication_sampling.replicate_count == 1
            for trajectory in persisted.trajectories
            for point in trajectory.points
        )
        assert cycle.value_port.value_ref == str(cycle.simulation.simulation_result_ref.artifact_id)
    finally:
        store.close()


@pytest.mark.asyncio
async def test_partial_native_ncm_n5_is_freshly_persisted_and_n8_refuses_evalsafety(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A real partial N5 remains visible in CAS but cannot cross the N8 authority gate."""

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.foundry.methods.catalog.causal.ncm_engine import NCMEngineMethod
    from polisyos.runtime.http.resilience import guard_runtime_cas
    from polisyos.runtime.quality.generation_cycle import (
        load_joint_simulation_result,
        simulation_evaluation_input_ref,
        simulation_value_execution_context,
    )

    store, _expected_ncm, ncm_ref = _runtime_ncm_fixture_store(tmp_path)
    fresh_reader = guard_runtime_cas(
        FileSystemCAS(tmp_path / "runtime-cas").with_ambient_ownership_enforcement()
    )
    hints = {
        "joint_simulation_horizon": {"start": 0, "end": 0, "step": 1},
        "joint_simulation_baseline_state": {"firm_survival": 0.0},
    }
    problem, context, candidate = _owner_n5_case_with_selected_ncm_ref(
        ncm_ref,
        artifact_store=store,
        tmp_path=tmp_path,
        runtime_hints=hints,
    )

    original = NCMEngineMethod.pure_step
    native_outputs: list[dict[str, Any]] = []

    def corrupt_second_native_output(state: Any, params: Any) -> dict[str, Any]:
        output = original(state, params)
        native_outputs.append(copy.deepcopy(output))
        if len(native_outputs) == 2:
            # Keep the real native call, then inject the same malformed envelope
            # as SIM-02 at its output boundary. N5 must retain only prior work.
            return {"counterfactual_result": {"world_summaries": []}}
        return output

    monkeypatch.setattr(
        NCMEngineMethod,
        "pure_step",
        staticmethod(corrupt_second_native_output),
    )

    class _ControlledN4:
        async def __call__(self, generated_problem: DesignProblem, *, cycle_index: int) -> Any:
            assert generated_problem.design_problem_id == problem.design_problem_id
            assert cycle_index == 0
            return _GenerationResult(
                status="generated",
                candidates=(candidate,),
                surrogate_rankings=(
                    _Ranking(candidate_id=candidate.candidate_id, score=0.9, voi_estimate=4.0),
                ),
            )

    def limited_candidate_grounding(
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> CandidateGroundingObservation:
        del problem, cycle_index, generation_result
        return CandidateGroundingObservation(
            candidate_id=candidate.candidate_id,
            status="grounding_unavailable",
            grounding_score=0.2,
            issue_codes=("controlled_profile_grounding_unavailable",),
            grounding_source="grounding_unavailable",
        )

    fresh_n8_port = generation_cycle_module._DefaultSimulationBoundFoundryValuePort(
        repo_root=tmp_path,
        cycle_substrate_context=context,
        artifact_store=fresh_reader,
    )
    controller = GenerationCycleController(
        generation_port=_ControlledN4(),
        grounding_port=limited_candidate_grounding,
        value_port=fresh_n8_port,
        repo_root=tmp_path,
        cycle_substrate_context=context,
        artifact_store=store,
        authority_scope="contract_testing",
    )
    assert isinstance(controller._simulation_port, JointSimulationPort)
    assert controller._simulation_port._artifact_store is store
    assert controller._value_port.artifact_store is fresh_reader

    try:
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            run = await controller.run(
                problem,
                budget_state=_budget(),
                min_cycles=1,
                max_cycles=1,
            )
            assert len(native_outputs) == 2
            assert run.promotion_port.status == "not_promoted"
            assert run.promotion_port.receipts == ()
            cycle = run.cycles[0]
            simulation = cycle.simulation
            # The producer returns a selected result for the completed scope.
            # The persisted interruption still withholds joint value at N8.
            assert simulation.status == "joint_simulated"
            assert simulation.simulation_result_ref is not None
            assert "n5_physical_work_failed" in simulation.authority_blockers
            assert "interaction_evidence_incomplete" in simulation.authority_blockers

            persisted = load_joint_simulation_result(
                simulation.simulation_result_ref,
                store=fresh_reader,
                expected_world_model_record_content_hash=context.world_model_record.content_hash,
                expected_atom_ids=tuple(
                    atom.intervention_id for atom in candidate.intervention_atoms
                ),
                expected_selected_outcomes=("firm_survival",),
            )
            assert persisted.receipt.payload_hash == simulation.simulation_ref
            assert len(persisted.trajectories) == 1
            assert persisted.trajectories[0].run_level == "individual"
            assert persisted.trajectories[0].atom_ids == (
                candidate.intervention_atoms[0].intervention_id,
            )
            assert persisted.diagnostics["physical_work_interruption"] == (
                "n5_physical_work_failed"
            )
            work = persisted.physical_work_observations
            assert [item.status for item in work] == ["completed", "failed"]
            assert work[0].error_code is None
            assert work[1].error_type == "JointSimulationControllerError"
            assert work[1].error_code == "ncm_world_summaries_missing"
            assert work[1].error_context == {"slot": "counterfactual_result.world_summaries"}
            assert persisted.diagnostics["interaction_evidence_issues"]
            assert (
                "interaction_evidence_incomplete"
                in persisted.diagnostics["interaction_sampling_issues"]
            )
            persisted_blockers = set(persisted.promotion_ready_value_packet["authority_blockers"])
            assert "n5_physical_work_failed" in persisted_blockers
            assert "interaction_evidence_incomplete" in persisted_blockers

            # N8 is invoked by the ordinary N6 path, but its EvalSafety intake
            # refuses this real partial result and records the refusal.
            assert cycle.value_port.status == "value_blocked"
            assert cycle.value_port.value_ref is None
            assert "eval_safety_simulation_provenance_mismatch" in (
                cycle.value_port.authority_blockers
            )
            assert (
                simulation_evaluation_input_ref(
                    simulation,
                    artifact_store=fresh_reader,
                )
                is None
            )
            with pytest.raises(
                ValueError,
                match="eval_safety_simulation_input_unresolved",
            ):
                simulation_value_execution_context(
                    candidate=candidate,
                    simulation=simulation,
                    problem=problem,
                    artifact_store=fresh_reader,
                )
    finally:
        fresh_reader.close()
        store.close()


@pytest.mark.asyncio
async def test_static_ncm_sampling_variation_reaches_candidate_n8_but_not_evalsafety(
    tmp_path: Path,
) -> None:
    """The served N6 path keeps sampled NCM variation candidate-only through N8."""

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality.generation_cycle import (
        load_joint_simulation_result,
        simulation_evaluation_input_ref,
        simulation_value_execution_context,
    )

    store, _expected_ncm, ncm_ref = _runtime_ncm_fixture_store(tmp_path)
    hints = {
        # Keep the static NCM on its supported one-step horizon. Its observed
        # sampling variation limits classification without claiming missing
        # trajectory coverage.
        "joint_simulation_horizon": {"start": 0, "end": 0, "step": 1},
        "joint_simulation_baseline_state": {"firm_survival": 0.0},
        "joint_simulation_replications": 2,
    }
    problem, context, candidate = _owner_n5_case_with_selected_ncm_ref(
        ncm_ref,
        artifact_store=store,
        tmp_path=tmp_path,
        runtime_hints=hints,
    )

    class _ControlledN4:
        async def __call__(self, generated_problem: DesignProblem, *, cycle_index: int) -> Any:
            assert generated_problem.design_problem_id == problem.design_problem_id
            assert cycle_index == 0
            return _GenerationResult(
                status="generated",
                candidates=(candidate,),
                surrogate_rankings=(
                    _Ranking(candidate_id=candidate.candidate_id, score=0.9, voi_estimate=4.0),
                ),
            )

    def limited_candidate_grounding(
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> CandidateGroundingObservation:
        del problem, cycle_index, generation_result
        return CandidateGroundingObservation(
            candidate_id=candidate.candidate_id,
            status="grounding_unavailable",
            grounding_score=0.2,
            issue_codes=("controlled_profile_grounding_unavailable",),
            grounding_source="grounding_unavailable",
        )

    controller = GenerationCycleController(
        generation_port=_ControlledN4(),
        grounding_port=limited_candidate_grounding,
        repo_root=tmp_path,
        cycle_substrate_context=context,
        artifact_store=store,
        authority_scope="contract_testing",
    )

    try:
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            run = await controller.run(
                problem,
                budget_state=_budget(),
                min_cycles=1,
                max_cycles=1,
            )
            assert run.promotion_port.status == "not_promoted"
            assert run.promotion_port.receipts == ()
            cycle = run.cycles[0]
            simulation = cycle.simulation
            assert simulation.status == "joint_simulated"
            assert simulation.simulation_result_ref is not None
            assert "interaction_evidence_incomplete" not in simulation.authority_blockers
            assert "interaction_sampling_variation_observed" in simulation.authority_blockers
            assert "interaction_numeric_classification_unsupported" in (
                simulation.authority_blockers
            )

            persisted = load_joint_simulation_result(
                simulation.simulation_result_ref,
                store=store,
                expected_world_model_record_content_hash=context.world_model_record.content_hash,
                expected_atom_ids=tuple(
                    atom.intervention_id for atom in candidate.intervention_atoms
                ),
                expected_selected_outcomes=("firm_survival",),
            )
            assert set(persisted.interaction_terms[0].by_step) == {0}
            observed_interaction = persisted.interaction_terms[0].by_step[0]
            assert abs(observed_interaction) > 1e-6
            assert persisted.diagnostics["interaction_evidence_issues"] == []
            packet = persisted.promotion_ready_value_packet
            persisted_blockers = set(packet["authority_blockers"])
            assert "interaction_evidence_incomplete" not in persisted_blockers
            assert "interaction_sampling_variation_observed" in persisted_blockers
            assert "interaction_numeric_classification_unsupported" in persisted_blockers
            assert all(
                point.replication_sampling is not None
                and point.replication_sampling.status == "estimated"
                and point.replication_sampling.replicate_count == 2
                and len(set(point.replication_sampling.seeds)) == 2
                and all(
                    value is not None
                    for value in (
                        *point.replication_sampling.outcomes_standard_error.values(),
                        *point.replication_sampling.effects_standard_error.values(),
                    )
                )
                for trajectory in persisted.trajectories
                for point in trajectory.points
            )

            value = cycle.value_port
            assert value.status == "value_conditional", (
                value.status,
                value.reason,
                value.authority_blockers,
            )
            assert value.evaluation_mode == "simulate_only"
            assert value.decision_grade == "low"
            assert value.value_ref == str(simulation.simulation_result_ref.artifact_id)
            assert "interaction_evidence_incomplete" not in value.authority_blockers
            assert "interaction_sampling_variation_observed" in value.authority_blockers
            assert "interaction_sampling_not_established" not in value.authority_blockers
            assert "interaction_numeric_classification_unsupported" in value.authority_blockers
            assert value.numeric_interaction == "unsupported"
            assert value.numeric_interaction_basis == "finite_checked_model_point_estimate_only"
            assert value.interaction_sampling_status == "estimated"
            assert "standard_error_not_estimated" not in value.authority_blockers
            assert "legacy_sampling_not_established" not in value.authority_blockers
            assert "simulation_only_k_sim_not_world_evidence" in value.authority_blockers
            assert value.value_receipt is None
            assert value.method_selection_receipt is None

            # This narrow N8 candidate allowance does not widen the EvalSafety
            # intake predicate that feeds promotion authority.
            assert simulation_evaluation_input_ref(simulation, artifact_store=store) is None
            with pytest.raises(
                ValueError,
                match="eval_safety_simulation_input_unresolved",
            ):
                simulation_value_execution_context(
                    candidate=candidate,
                    simulation=simulation,
                    problem=problem,
                    artifact_store=store,
                )
    finally:
        store.close()


@pytest.mark.asyncio
async def test_n8_recovers_persisted_blocker_after_lossy_simulation_projection(
    tmp_path: Path,
) -> None:
    """N8 restores a real N5 limitation dropped by the served simulation projection."""

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality.generation_cycle import (
        load_joint_simulation_result,
        simulation_evaluation_input_ref,
        simulation_value_execution_context,
    )

    store, _expected_ncm, ncm_ref = _runtime_ncm_fixture_store(tmp_path)
    hints = {
        # This is a complete one-step static NCM result. The lossy projection
        # below removes a real persisted numeric-classification limitation.
        "joint_simulation_horizon": {"start": 0, "end": 0, "step": 1},
        "joint_simulation_baseline_state": {"firm_survival": 0.0},
    }
    problem, context, candidate = _owner_n5_case_with_selected_ncm_ref(
        ncm_ref,
        artifact_store=store,
        tmp_path=tmp_path,
        runtime_hints=hints,
    )

    class _ControlledN4:
        async def __call__(self, generated_problem: DesignProblem, *, cycle_index: int) -> Any:
            assert generated_problem.design_problem_id == problem.design_problem_id
            assert cycle_index == 0
            return _GenerationResult(
                status="generated",
                candidates=(candidate,),
                surrogate_rankings=(
                    _Ranking(candidate_id=candidate.candidate_id, score=0.9, voi_estimate=4.0),
                ),
            )

    def limited_candidate_grounding(
        *,
        candidate: Any,
        problem: DesignProblem,
        cycle_index: int,
        generation_result: Any | None = None,
    ) -> CandidateGroundingObservation:
        del problem, cycle_index, generation_result
        return CandidateGroundingObservation(
            candidate_id=candidate.candidate_id,
            status="grounding_unavailable",
            grounding_score=0.2,
            issue_codes=("controlled_profile_grounding_unavailable",),
            grounding_source="grounding_unavailable",
        )

    producer = JointSimulationPort(
        repo_root=tmp_path,
        cycle_substrate_context=context,
        artifact_store=store,
    )

    class _LossySimulationPort:
        def __init__(self) -> None:
            self.original_authority_blockers: tuple[str, ...] = ()

        def __call__(
            self,
            *,
            candidate: object,
            problem: DesignProblem,
            cycle_index: int,
        ) -> SimulationPortObservation:
            observation = producer(
                candidate=candidate,
                problem=problem,
                cycle_index=cycle_index,
            )
            self.original_authority_blockers = observation.authority_blockers
            return observation.model_copy(
                update={
                    "authority_blockers": tuple(
                        blocker
                        for blocker in observation.authority_blockers
                        if blocker != "interaction_numeric_classification_unsupported"
                    )
                }
            )

    lossy_port = _LossySimulationPort()
    controller = GenerationCycleController(
        generation_port=_ControlledN4(),
        grounding_port=limited_candidate_grounding,
        simulation_port=lossy_port,
        repo_root=tmp_path,
        cycle_substrate_context=context,
        artifact_store=store,
        authority_scope="contract_testing",
    )
    assert controller._simulation_port is lossy_port
    assert controller._value_port.artifact_store is store

    try:
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            run = await controller.run(
                problem,
                budget_state=_budget(),
                min_cycles=1,
                max_cycles=1,
            )
            assert run.promotion_port.status == "not_promoted"
            assert run.promotion_port.receipts == ()
            cycle = run.cycles[0]
            simulation = cycle.simulation
            assert simulation.status == "joint_simulated"
            assert simulation.simulation_result_ref is not None
            assert (
                "interaction_numeric_classification_unsupported"
                in lossy_port.original_authority_blockers
            )
            assert "interaction_numeric_classification_unsupported" not in (
                simulation.authority_blockers
            )

            persisted = load_joint_simulation_result(
                simulation.simulation_result_ref,
                store=store,
                expected_world_model_record_content_hash=context.world_model_record.content_hash,
                expected_atom_ids=tuple(
                    atom.intervention_id for atom in candidate.intervention_atoms
                ),
                expected_selected_outcomes=("firm_survival",),
            )
            assert set(persisted.interaction_terms[0].by_step) == {0}
            assert abs(persisted.interaction_terms[0].by_step[0]) > 1e-6
            assert "interaction_evidence_incomplete" not in set(
                persisted.promotion_ready_value_packet["authority_blockers"]
            )
            assert "interaction_numeric_classification_unsupported" in set(
                persisted.promotion_ready_value_packet["authority_blockers"]
            )
            assert "standard_error_not_estimated" in set(
                persisted.promotion_ready_value_packet["authority_blockers"]
            )

            value = cycle.value_port
            assert value.status == "value_conditional"
            assert "standard_error_not_estimated" in value.authority_blockers
            assert value.evaluation_mode == "simulate_only"
            assert value.decision_grade == "low"
            assert "interaction_evidence_incomplete" not in value.authority_blockers
            assert "interaction_numeric_classification_unsupported" in value.authority_blockers
            assert "simulation_only_k_sim_not_world_evidence" in value.authority_blockers
            assert value.value_receipt is None
            assert value.method_selection_receipt is None
            assert (
                simulation_evaluation_input_ref(
                    simulation,
                    artifact_store=store,
                )
                is None
            )
            with pytest.raises(
                ValueError,
                match="eval_safety_simulation_input_unresolved",
            ):
                simulation_value_execution_context(
                    candidate=candidate,
                    simulation=simulation,
                    problem=problem,
                    artifact_store=store,
                )
    finally:
        store.close()


@pytest.mark.parametrize(
    ("persisted_blockers", "expected_blocker"),
    [
        pytest.param(
            ["n8_future_persisted_blocker"],
            "n8_persisted_blocker_not_candidate_allowlisted",
            id="unknown-persisted-blocker",
        ),
        pytest.param(
            {"malformed": "container"},
            "n8_persisted_blocker_set_invalid",
            id="malformed-blocker-container",
        ),
        pytest.param(
            [None],
            "n8_persisted_blocker_item_invalid",
            id="malformed-blocker-item",
        ),
    ],
)
def test_n8_types_unknown_or_malformed_content_bound_persisted_blockers(
    tmp_path: Path,
    persisted_blockers: object,
    expected_blocker: str,
) -> None:
    """Unknown or malformed signed N5 blockers stop before EvalSafety and value owners."""

    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality.joint_simulation_horizon import (
        build_content_bound_simulation_receipt,
    )

    witness = _owner_program_graph_n5_witness(
        tmp_path,
        income_values=(1000.0, 2000.0),
    )

    class _UnexpectedCallProbe:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def __getattr__(self, method_name: str) -> Any:
            self.calls.append(method_name)
            raise AssertionError(f"unexpected downstream call: {method_name}")

    owner_probe = _UnexpectedCallProbe()
    eval_safety_probe = _UnexpectedCallProbe()
    try:
        payload = copy.deepcopy(witness.result.content_bound_payload())
        packet = dict(payload["promotion_ready_value_packet"])
        if isinstance(persisted_blockers, dict):
            assert witness.result.state_consumption is not None
            raw_blockers: object = {
                **dict.fromkeys(
                    witness.result.state_consumption.authority_limitations,
                    "retained-for-loader-handshake",
                ),
                **persisted_blockers,
            }
        else:
            assert isinstance(persisted_blockers, list)
            raw_blockers = [
                *packet.get("authority_blockers", ()),
                *persisted_blockers,
            ]
        packet["authority_blockers"] = raw_blockers
        payload["promotion_ready_value_packet"] = packet
        receipt = build_content_bound_simulation_receipt(
            engine_kind=witness.result.receipt.engine_kind,
            payload=payload,
            diagnostics=payload["diagnostics"],
        )
        persisted_result = type(witness.result).model_validate(
            {
                **payload,
                "receipt": receipt.model_dump(mode="json"),
            }
        )
        persisted_result._content_payload = payload

        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            result_ref = generation_cycle_module.persist_joint_simulation_result(
                persisted_result,
                store=witness.store,
            )
            loaded = generation_cycle_module.load_joint_simulation_result(
                result_ref,
                store=witness.store,
                expected_world_model_record_content_hash=(
                    witness.context.world_model_record.content_hash
                ),
            )
            assert loaded.promotion_ready_value_packet["authority_blockers"] == raw_blockers
            simulation = witness.simulation.model_copy(
                update={
                    "simulation_ref": receipt.payload_hash,
                    "simulation_result_ref": result_ref,
                }
            )
            value = generation_cycle_module._DefaultSimulationBoundFoundryValuePort(
                repo_root=REPO_ROOT,
                cycle_substrate_context=witness.context,
                artifact_store=witness.store,
                owner_gateway=owner_probe,
                eval_safety_verifier=eval_safety_probe,
            )(
                candidate=witness.candidate,
                simulation=simulation,
                problem=witness.problem,
                cycle_index=0,
            )

        assert value.status == "value_blocked"
        assert value.authority_blockers == (expected_blocker,)
        assert value.evaluation_mode == "simulate_only"
        assert value.decision_grade == "blocked"
        assert value.value_ref is None
        assert value.value_receipt is None
        assert value.method_selection_receipt is None
        assert owner_probe.calls == []
        assert eval_safety_probe.calls == []
    finally:
        witness.store.close()


def test_joint_port_blocks_context_selected_ncm_owned_by_another_tenant(tmp_path: Path) -> None:
    """The served N5 path cannot read a selected NCM outside the active tenant scope."""

    from polisyos.core.security.tenant_context import tenant_scope

    store, _expected, ncm_ref = _runtime_ncm_fixture_store(tmp_path)
    try:
        problem, context, candidate = _owner_n5_case_with_selected_ncm_ref(
            ncm_ref, artifact_store=store, tmp_path=tmp_path
        )
        port = JointSimulationPort(
            repo_root=tmp_path / "empty-repo",
            cycle_substrate_context=context,
            artifact_store=store,
        )

        with tenant_scope(None, tenant_id="tenant-n5-foreign", cell_id="cell-n5-owner"):
            observation = port(candidate=candidate, problem=problem, cycle_index=0)

        assert observation.status == "simulation_blocked"
        assert observation.authority_blockers == ("joint_simulation_ncm_spec_unresolved",)
        diagnostic = observation.diagnostics["request_builder_error"]
        assert "read_manifest" in diagnostic
        assert "tenant-n5-foreign/cell-n5-owner" in diagnostic
        # A refusal can name the requesting scope without disclosing ownership.
        assert "tenant-n5-owner/cell-n5-owner" not in diagnostic
        assert observation.world_model_record is context.world_model_record
    finally:
        store.close()


def test_joint_port_blocks_context_selected_ncm_absent_from_runtime_store(tmp_path: Path) -> None:
    """A well-shaped selected digest absent from the runtime store is refused."""

    from polisyos.core.security.tenant_context import tenant_scope

    store, _expected, stored_ref = _runtime_ncm_fixture_store(tmp_path)
    missing_ref = "sha256:" + "f" * 64
    repo_root = tmp_path / "empty-repo"
    try:
        problem, context, candidate = _owner_n5_case_with_selected_ncm_ref(
            stored_ref, artifact_store=store, tmp_path=tmp_path
        )
        # This is a deliberate post-build candidate mutation for the missing-CAS
        # refusal control; it is not represented as an owner-produced WMR.
        missing_view_ref = stored_ref.model_copy(update={"artifact_id": missing_ref})
        missing_world_record = _record_with_selected_ncm_view(
            context.world_model_record,
            missing_view_ref,
        )
        context, candidate = _rebind_owner_cycle_record(context, candidate, missing_world_record)
        port = JointSimulationPort(
            repo_root=repo_root,
            cycle_substrate_context=context,
            artifact_store=store,
        )

        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            observation = port(candidate=candidate, problem=problem, cycle_index=0)

        assert observation.status == "simulation_blocked"
        assert observation.authority_blockers == ("joint_simulation_ncm_spec_unresolved",)
        diagnostic = observation.diagnostics["request_builder_error"]
        assert "joint_simulation_ncm_spec_unresolved:" in diagnostic
        assert missing_ref.removeprefix("sha256:") in diagnostic
        assert not (repo_root / ".tmp" / "gy-s-composed-wmr-cas").exists()
    finally:
        store.close()


def test_joint_port_blocks_selected_ncm_with_mismatched_manifest_schema(
    tmp_path: Path,
) -> None:
    """Matching bytes with an unsupported NCM manifest schema cannot enter N5."""

    from polisyos.core.artifacts import ProducerInfo, SchemaInfo
    from polisyos.core.security.tenant_context import tenant_scope

    store, _expected, stored_ref = _runtime_ncm_fixture_store(tmp_path)
    try:
        problem, context, candidate = _owner_n5_case_with_selected_ncm_ref(
            stored_ref, artifact_store=store, tmp_path=tmp_path
        )
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            manifest = store.get_manifest(stored_ref)
            original_wire = store.get_bytes(stored_ref)
            # The IR owner correctly refuses an unregistered schema at write
            # time. A real opaque Core view supplies this adversarial input;
            # it is not represented as an owner-produced WMR or NCM view.
            wrong_ref = store.put_bytes(
                original_wire,
                ArtifactWriteOptions(
                    kind=stored_ref.kind,
                    media_type=stored_ref.media_type,
                    schema=SchemaInfo(name="ir.ncm_spec", version="2.0"),
                    producer=ProducerInfo(component=__name__, version="fixture"),
                    canon=manifest.canon,
                    tenant_context=manifest.tenant_context,
                ),
                return_selected_profile=True,
            )
            assert wrong_ref.artifact_id == stored_ref.artifact_id
            assert wrong_ref.manifest_profile_sha256 is not None
            assert store.get_bytes(wrong_ref) == original_wire
            assert store.get_manifest(wrong_ref).artifact_schema.version == "2.0"
        wrong_world = _record_with_selected_ncm_view(context.world_model_record, wrong_ref)
        context, candidate = _rebind_owner_cycle_record(context, candidate, wrong_world)
        port = JointSimulationPort(
            repo_root=tmp_path / "empty-repo",
            cycle_substrate_context=context,
            artifact_store=store,
        )

        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            observation = port(candidate=candidate, problem=problem, cycle_index=0)

        assert observation.status == "simulation_blocked"
        assert observation.authority_blockers == ("joint_simulation_ncm_spec_unresolved",)
        assert "selected_manifest_mismatch" in observation.diagnostics["request_builder_error"]
    finally:
        store.close()


def test_joint_port_refuses_selected_ncm_without_runtime_store(tmp_path: Path) -> None:
    """A genuine selected WMR view cannot trigger repository-root CAS reconstruction."""

    store, _expected, ncm_ref = _runtime_ncm_fixture_store(tmp_path)
    repo_root = tmp_path / "empty-repo"
    try:
        problem, context, _candidate = _owner_n5_case_with_selected_ncm_ref(
            ncm_ref, artifact_store=store, tmp_path=tmp_path
        )
        port = JointSimulationPort(repo_root=repo_root, cycle_substrate_context=context)

        with pytest.raises(WorldModelRecordError) as raised:
            port._resolve_joint_simulation_ncm(
                problem=problem,
                world_record=context.world_model_record,
            )

        assert raised.value.code == "joint_simulation_ncm_store_not_established"
        assert not (repo_root / ".tmp" / "gy-s-composed-wmr-cas").exists()
    finally:
        store.close()


def test_joint_port_reports_runtime_ncm_store_unavailability_as_typed_block(
    tmp_path: Path,
) -> None:
    """A guarded-store outage is an N5 limitation, not an exception escape."""

    from polisyos.runtime.http.errors import RuntimeDependencyUnavailableError

    store, _expected, ncm_ref = _runtime_ncm_fixture_store(tmp_path)

    class _UnavailableNcmStore:
        def get_manifest(self, _artifact_id: object) -> object:
            raise RuntimeDependencyUnavailableError(
                "content_addressed_storage",
                detail="fixture store unavailable",
            )

    try:
        problem, context, _candidate = _owner_n5_case_with_selected_ncm_ref(
            ncm_ref, artifact_store=store, tmp_path=tmp_path
        )
        port = JointSimulationPort(
            repo_root=tmp_path / "empty-repo",
            cycle_substrate_context=context,
            artifact_store=_UnavailableNcmStore(),
        )
        with pytest.raises(WorldModelRecordError) as raised:
            port._resolve_joint_simulation_ncm(
                problem=problem,
                world_record=context.world_model_record,
            )

        assert raised.value.code == "joint_simulation_ncm_store_unavailable"
    finally:
        store.close()


def test_joint_port_preserves_typed_missing_ncm_ref_without_context(tmp_path: Path) -> None:
    """No context and no selected NCM keep the existing typed N5 limitation."""

    problem, context, _candidate = _cyc01_owner_bound_n5_case()
    repo_root = tmp_path / "empty-repo"
    port = JointSimulationPort(repo_root=repo_root)

    with pytest.raises(WorldModelRecordError) as raised:
        port._resolve_joint_simulation_ncm(
            problem=problem,
            world_record=context.world_model_record,
        )

    assert raised.value.code == "joint_simulation_ncm_spec_missing"
    assert not (repo_root / ".tmp" / "gy-s-composed-wmr-cas").exists()


@pytest.mark.parametrize("hostile_location", ["runtime_hint", "engine_plan"])
def test_joint_port_rejects_unverified_ncm_authority_sources(hostile_location: str) -> None:
    """Neither caller hints nor nested plans can replace the owner NCM resolver."""

    from polisyos.runtime.quality.joint_simulation_horizon import (
        JointSimulationHorizonController,
        JointSimulationRequest,
        JointSimulationResult,
    )

    # This payload is deliberately caller-provided and non-authoritative. Keep
    # it inline so the rejection witness cannot depend on the N5 fixture helper
    # or accidentally promote a test-built NCM into the owner boundary.
    hostile_ncm_payload = {
        "endogenous_vars": ["income_delta", "balance_delta", "firm_survival"],
        "exogenous_specs": [
            {
                "variable": "u_income",
                "associated_endogenous": "income_delta",
            },
            {
                "variable": "u_balance",
                "associated_endogenous": "balance_delta",
            },
            {
                "variable": "u_survival",
                "associated_endogenous": "firm_survival",
            },
        ],
        "structural_equations": [
            {
                "variable": "income_delta",
                "parents": [],
                "exogenous": "u_income",
                "equation_type": "linear",
                "equation_params": {"intercept": 0.0, "coefficients": {}},
            },
            {
                "variable": "balance_delta",
                "parents": [],
                "exogenous": "u_balance",
                "equation_type": "linear",
                "equation_params": {"intercept": 0.0, "coefficients": {}},
            },
            {
                "variable": "firm_survival",
                "parents": ["income_delta", "balance_delta"],
                "exogenous": "u_survival",
                "equation_type": "nonlinear",
                "equation_params": {
                    "noise_expression": (
                        "1.0 + (2.0 * income_delta) + (3.0 * balance_delta) "
                        "+ (5.0 * income_delta * balance_delta) + u"
                    ),
                },
            },
        ],
        "is_acyclic": True,
        "markov_condition_verified": True,
        "independence_model": "dag_markov",
        "fit_method": "caller_payload",
    }
    if hostile_location == "runtime_hint":
        hostile_hints = {"joint_simulation_ncm_spec": hostile_ncm_payload}
    else:
        hostile_hints = {
            "joint_simulation_engine_plan": {
                "engine_kind": "ncm_parallel_worlds",
                "objective_ref": "objective://firm_survival",
                "ncm_spec": hostile_ncm_payload,
                "variable_map": {
                    "agents.income": "income_delta",
                    "government.balance": "balance_delta",
                    "firm_survival": "firm_survival",
                },
                "eligibility_conditions": ("acyclic", "counterfactual_do_worlds"),
            }
        }
    problem, context, candidate = _cyc01_owner_bound_n5_case(runtime_hints=hostile_hints)
    controller_calls: list[JointSimulationRequest] = []
    real_n5 = JointSimulationHorizonController()

    class _RecordingN5Controller(JointSimulationHorizonController):
        def run(self, concrete_request: JointSimulationRequest) -> JointSimulationResult:
            controller_calls.append(concrete_request)
            return real_n5.run(concrete_request)

    observation = JointSimulationPort(
        controller=_RecordingN5Controller(),
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert observation.authority_blockers == ("joint_simulation_ncm_spec_missing",)
    assert observation.world_model_record is context.world_model_record
    assert observation.k_world_ref_before == context.world_model_record.content_hash
    assert observation.k_world_ref_after == context.world_model_record.content_hash
    assert controller_calls == []


def test_joint_port_rejects_changed_problem_and_catalog_after_owner_block() -> None:
    """The owner-blocked path retains the existing identity refusal boundaries."""

    problem, context, candidate = _cyc01_owner_bound_n5_case()
    port = JointSimulationPort(repo_root=REPO_ROOT, cycle_substrate_context=context)
    problem_ref = context.design_problem_ref

    foreign_problem = problem.model_copy(update={"domain": "foreign_cyc_domain"})
    rejected_problem = port(candidate=candidate, problem=foreign_problem, cycle_index=0)
    assert rejected_problem.status == "simulation_blocked"
    assert "cycle_substrate_design_problem_mismatch" in rejected_problem.authority_blockers

    foreign_registry = _lane0_registry(
        domain=problem.domain,
        source_id="l2_cyc:changed_catalog.duckdb",
    )
    foreign_hash = foreign_registry.entries[0].entry_content_hash
    foreign_world = _build_boundary_world_model_record(
        repo_root=REPO_ROOT,
        problem=problem,
        outcome="firm_survival",
        policy_slot_ids=("agents.income", "government.balance", "firm_survival"),
        substrate_registry=foreign_registry,
        selected_registry_entry_hashes=(foreign_hash,),
    )
    foreign_context = build_cycle_substrate_context(
        design_problem_ref=problem_ref,
        domain=problem.domain,
        substrate_registry=foreign_registry,
        selected_registry_entry_hashes=(foreign_hash,),
        world_model_record=foreign_world,
        intervention_substrate=None,
        candidate_levers=(),
        transport_context=None,
        source_pack_content_hash=gy_content_hash("cyc-n5-changed-catalog"),
        substrate_input_content_hash=gy_content_hash(
            {"domain": problem.domain, "registry": foreign_registry.content_hash}
        ),
    )
    rejected_catalog = JointSimulationPort(
        repo_root=REPO_ROOT,
        cycle_substrate_context=foreign_context,
    )(candidate=candidate, problem=problem, cycle_index=0)
    assert rejected_catalog.status == "simulation_blocked"
    assert "world_identity_unresolved" in rejected_catalog.authority_blockers


def test_real_unsupported_n5_result_is_serialized_as_simulation_blocked() -> None:
    """A real gated N5 receipt cannot be relabeled as a completed simulation."""

    from polisyos.runtime.quality.joint_simulation_horizon import (
        JointSimulationHorizonController,
    )
    from tools.quality.validation import (
        check_layer3_gy_joint_simulation_horizon_contract as n5_contract,
    )

    request = n5_contract._request().model_copy(
        update={"coupling_graph": n5_contract._coupling_graph("feedback")}
    )
    result = JointSimulationHorizonController().run(request)

    status, blockers = _joint_simulation_port_outcome(result)

    assert result.receipt.calibration_status == "unsupported_coupling_gated"
    assert not result.trajectories
    assert status == "simulation_blocked", "unsupported_n5_result_must_block"
    assert "unsupported_coupling_class:feedback" in blockers
    assert "n5_coupling_blocked" in blockers


def test_n5_coupling_blocker_survives_selected_summary_projection() -> None:
    """The typed N5 blocker reaches the exact summary N9 consumes."""

    summary = _open_world_summary("candidate_n5_coupling_blocked")
    simulation = SimulationPortObservation(
        candidate_id=summary.candidate_id,
        status="simulation_blocked",
        authority_blockers=(
            "unsupported_coupling_class:feedback",
            "n5_coupling_blocked",
        ),
    )
    value = ValuePortObservation(
        candidate_id=summary.candidate_id,
        authority_blockers=(),
    )

    projected = _summary_with_value_observation(
        summary,
        simulation=simulation,
        value_port=value,
        counterexample_ref="counterexample://n5/coupling",
    )

    assert projected.value_blockers == ("n5_coupling_blocked",)


@_requires_owner_catalog
def test_joint_port_rejects_candidate_ref_mismatched_to_context_wmr() -> None:
    """A candidate's shaped WMR ref cannot override the resolved context world."""

    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
        intervention_atom_content_hash,
    )

    problem, context, canonical_candidate = _canonical_strict_world_case()
    draft = canonical_candidate.atom.model_copy(
        update={"world_model_record_ref": "world_model_record_0123456789abcdef"}
    )
    atom = draft.model_copy(update={"content_hash": intervention_atom_content_hash(draft)})
    atom = InterventionAtomBinding.model_validate(atom.model_dump(mode="python"))
    candidate = SimpleNamespace(
        candidate_id="candidate_first_vertical_wrong_world",
        atom=atom,
    )

    observation = JointSimulationPort(
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert "world_identity_unresolved" in observation.authority_blockers


@_requires_owner_catalog
def test_cycle_world_identity_rejects_shaped_atom_even_when_strings_match() -> None:
    """Matching ref/slot strings are not a substitute for the strict atom owner."""

    _problem_value, context, _candidate = _canonical_strict_world_case()
    shaped = _Atom(
        "candidate_shaped_world_identity",
        "sha256:" + "7" * 64,
        world_model_record_ref=context.world_model_record.content_hash,
        target_world_slots=("global.tax_rate",),
    )

    with pytest.raises(WorldModelRecordError, match="world_identity_unresolved"):
        resolve_cycle_substrate_world_identity(context, atom=shaped)


@_requires_owner_catalog
def test_cycle_world_identity_rejects_atom_from_another_problem() -> None:
    """A valid atom cannot cross a DesignProblem boundary within the same world."""

    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
        intervention_atom_content_hash,
    )

    _problem_value, context, candidate = _canonical_strict_world_case()
    draft = candidate.atom.model_copy(update={"problem_frame_ref": "sha256:" + "9" * 64})
    atom = draft.model_copy(update={"content_hash": intervention_atom_content_hash(draft)})
    atom = InterventionAtomBinding.model_validate(atom.model_dump(mode="python"))

    with pytest.raises(WorldModelRecordError, match="world_identity_unresolved"):
        resolve_cycle_substrate_world_identity(context, atom=atom)


@_requires_owner_catalog
def test_joint_port_rejects_empty_atom_slots_as_unresolved_world_identity() -> None:
    """A world ref without at least one resolved slot is not world identity."""

    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
        intervention_atom_content_hash,
    )

    problem, context, canonical_candidate = _canonical_strict_world_case()
    draft = canonical_candidate.atom.model_copy(update={"target_world_slots": ()})
    atom = draft.model_copy(update={"content_hash": intervention_atom_content_hash(draft)})
    atom = InterventionAtomBinding.model_validate(atom.model_dump(mode="python"))
    candidate = SimpleNamespace(candidate_id="candidate_empty_slots", atom=atom)

    observation = JointSimulationPort(
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert "world_identity_unresolved" in observation.authority_blockers


@_requires_owner_catalog
def test_joint_port_types_tampered_strict_atom_as_unresolved_world_identity() -> None:
    """A model-constructed atom with a stale hash fails closed at the port."""

    problem, context, canonical_candidate = _canonical_strict_world_case()
    atom = canonical_candidate.atom.model_copy(update={"content_hash": "sha256:" + "0" * 64})
    candidate = SimpleNamespace(candidate_id="candidate_tampered_atom", atom=atom)

    observation = JointSimulationPort(
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert "world_identity_unresolved" in observation.authority_blockers


@_requires_owner_catalog
def test_explicit_joint_request_requires_complete_plan_after_world_identity() -> None:
    """A matching WMR does not authorize a partial typed request."""
    from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationRequest

    _, base_context, _ = _canonical_strict_world_case()
    world = base_context.world_model_record
    request = JointSimulationRequest.model_construct(
        world_model_record_ref=world.world_model_record_id, world_model_record=world
    )
    problem, context, candidate = _canonical_context_case_with_runtime_hints(
        {"joint_simulation_request": request}
    )
    assert context.world_model_record.content_hash == world.content_hash

    class NoDispatch(JointSimulationHorizonController):
        def run(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("incomplete request reached N5")

    observation = JointSimulationPort(
        controller=NoDispatch(),
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert observation.authority_blockers == ("joint_simulation_request_invalid",)


@_requires_owner_catalog
@pytest.mark.parametrize("defect", ["plan", "world"])
def test_nested_request_damage_stops_before_store_or_dispatch(defect: str) -> None:
    """Catching an incomplete outer object must not mask malformed inner models."""
    from polisyos.runtime.quality.joint_simulation_horizon import (
        EnginePlan,
        HorizonSpec,
        JointSimulationRequest,
    )

    _, base_context, base_candidate = _canonical_strict_world_case()
    world = base_context.world_model_record
    plan = EnginePlan(engine_kind="program_graph", objective_ref="objective://growth")
    request = JointSimulationRequest(
        world_model_record_ref=world.world_model_record_id,
        world_model_record=world,
        intervention_atoms=(base_candidate.atom,),
        selected_outcomes=("employment_retention",),
        horizon=HorizonSpec(start=0, end=1),
        engine_plan=(plan,),
    )
    if defect == "plan":
        request = request.model_copy(
            update={"engine_plan": (plan.model_copy(update={"objective_ref": ""}),)}
        )
    else:
        request = request.model_copy(
            update={"world_model_record": world.model_copy(update={"resolution": "changed"})}
        )
    problem, context, candidate = _canonical_context_case_with_runtime_hints(
        {"joint_simulation_request": request}
    )
    assert context.world_model_record.content_hash == world.content_hash
    observation = JointSimulationPort(repo_root=REPO_ROOT, cycle_substrate_context=context)(
        candidate=candidate,
        problem=problem,
        cycle_index=0,
    )
    assert observation.status == "simulation_blocked"
    # Reaching the (absent) runtime store would give n5_runtime_store_not_established.
    assert observation.authority_blockers == ("joint_simulation_request_invalid",)


@_requires_owner_catalog
def test_explicit_joint_request_cannot_bypass_context_wmr() -> None:
    """An explicit N5 request with another concrete WMR is refused before simulation."""

    from polisyos.runtime.quality.joint_simulation_horizon import (
        JointSimulationRequest,
    )

    base_problem, base_context, _base_candidate = _canonical_strict_world_case()
    request_registry = _lane0_registry(
        domain="first_vertical_request_probe",
        source_id="l2_watershed_graph:explicit_request.duckdb",
    )
    request_world = _build_boundary_world_model_record(
        repo_root=REPO_ROOT,
        problem=base_problem,
        outcome="employment_retention",
        policy_slot_ids=("global.tax_rate",),
        substrate_registry=request_registry,
        selected_registry_entry_hashes=(request_registry.entries[0].entry_content_hash,),
    )
    request = JointSimulationRequest.model_construct(
        world_model_record_ref=request_world.world_model_record_id,
        world_model_record=request_world,
    )
    problem, context, candidate = _canonical_context_case_with_runtime_hints(
        {"joint_simulation_request": request}
    )
    assert context.world_model_record.content_hash == base_context.world_model_record.content_hash
    calls: list[object] = []

    class _RecordingController(JointSimulationHorizonController):
        def run(self, concrete_request: object) -> object:
            calls.append(concrete_request)
            return SimpleNamespace(
                receipt=SimpleNamespace(payload_hash="sha256:" + "1" * 64),
                uncertainty_kind="K_sim",
                promotion_ready_value_packet={},
                engine_decisions=(),
                trajectories=(),
                interaction_terms=(),
            )

    observation = JointSimulationPort(
        controller=_RecordingController(),
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert "cycle_substrate_request_wmr_mismatch" in observation.authority_blockers
    assert calls == []


@_requires_owner_catalog
def test_explicit_joint_request_atom_refs_bind_before_injected_controller() -> None:
    """A valid nested atom for another world is refused at the single N5 intake."""

    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
        intervention_atom_content_hash,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JointSimulationRequest,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    base_problem, base_context, _base_candidate = _canonical_strict_world_case()
    n4_payload = json.loads(
        (
            REPO_ROOT / "architecture/policy_design_case/layer3_gy_design_generation_contract.json"
        ).read_text(encoding="utf-8")
    )
    candidate_payload = n4_contract.first_shadow_bound_recorded_candidate(n4_payload)
    atom = InterventionAtomBinding.model_validate(candidate_payload["atom"])
    mismatched_atom = atom.model_copy(
        update={"world_model_record_ref": "world_model_record_0123456789abcdef"}
    )
    mismatched_atom = mismatched_atom.model_copy(
        update={"content_hash": intervention_atom_content_hash(mismatched_atom)}
    )
    mismatched_atom = InterventionAtomBinding.model_validate(
        mismatched_atom.model_dump(mode="python")
    )
    request = JointSimulationRequest.model_construct(
        world_model_record_ref=base_context.world_model_record.world_model_record_id,
        world_model_record=base_context.world_model_record,
        intervention_atoms=(mismatched_atom,),
    )
    problem, context, candidate = _canonical_context_case_with_runtime_hints(
        {"joint_simulation_request": request}
    )
    assert problem.domain == base_problem.domain
    assert context.world_model_record.content_hash == base_context.world_model_record.content_hash
    calls: list[object] = []

    class _RecordingController(JointSimulationHorizonController):
        def run(self, concrete_request: object) -> object:
            calls.append(concrete_request)
            return SimpleNamespace(
                receipt=SimpleNamespace(payload_hash="sha256:" + "3" * 64),
                uncertainty_kind="K_sim",
                promotion_ready_value_packet={},
                engine_decisions=(),
                trajectories=(),
                interaction_terms=(),
            )

    observation = JointSimulationPort(
        controller=_RecordingController(),
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert "world_identity_unresolved" in observation.authority_blockers
    assert calls == []


@_requires_owner_catalog
def test_explicit_request_nested_atom_missing_slot_fails_world_identity() -> None:
    """Every nested request atom resolves before any N5 controller injection."""

    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
        intervention_atom_content_hash,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import (
        JointSimulationRequest,
    )

    problem, context, candidate = _canonical_strict_world_case()
    draft = candidate.atom.model_copy(
        update={
            "target_world_slots": ("missing.world_slot",),
            "normalized_from": None,
        }
    )
    nested_atom = draft.model_copy(update={"content_hash": intervention_atom_content_hash(draft)})
    nested_atom = InterventionAtomBinding.model_validate(nested_atom.model_dump(mode="python"))
    request = JointSimulationRequest.model_construct(
        world_model_record_ref=context.world_model_record.world_model_record_id,
        world_model_record=context.world_model_record,
        intervention_atoms=(nested_atom,),
    )
    problem = problem.model_copy(update={"runtime_hints": {"joint_simulation_request": request}})
    calls: list[object] = []

    class _RecordingController(JointSimulationHorizonController):
        def run(self, concrete_request: object) -> None:
            calls.append(concrete_request)

    observation = JointSimulationPort(
        controller=_RecordingController(),
        repo_root=REPO_ROOT,
    )(candidate=candidate, problem=problem, cycle_index=0)

    assert observation.status == "simulation_blocked"
    assert observation.authority_blockers == ("world_identity_unresolved",)
    assert calls == []


def test_joint_port_cache_key_tracks_canonical_registry_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed canonical registry rebuilds the WMR instead of reusing stale world state."""

    from polisyos.runtime.quality import generation_cycle

    problem, _context = _lane0_cycle_context()
    first_registry = _lane0_registry(
        domain="water_quality",
        source_id="l2_watershed_graph:causal_edges.v1.duckdb",
    )
    second_registry = _lane0_registry(
        domain="water_quality",
        source_id="l2_watershed_graph:causal_edges.v2.duckdb",
    )
    registries = iter((first_registry, second_registry))

    def _next_registry(_repo_root: Path) -> SubstrateRegistry:
        return next(registries)

    monkeypatch.setattr(
        generation_cycle,
        "build_substrate_registry_from_existing_catalogs",
        _next_registry,
    )
    candidate = _Candidate(
        candidate_id="candidate_water_quality_cache",
        atom=_Atom(
            "candidate_water_quality_cache",
            "sha256:" + "d" * 64,
            world_model_record_ref=None,
            target_world_slots=("nitrate_load",),
        ),
        diversity_key=("buffer", "watershed", "water", "cache"),
    )
    port = JointSimulationPort(repo_root=REPO_ROOT)

    first = port(candidate=candidate, problem=problem, cycle_index=0)
    second = port(candidate=candidate, problem=problem, cycle_index=1)

    assert first.world_model_record is not None
    assert second.world_model_record is not None
    assert first.world_model_record.content_hash != second.world_model_record.content_hash
    assert (
        first.world_model_record.substrate_registry_ref.content_hash == first_registry.content_hash
    )
    assert (
        second.world_model_record.substrate_registry_ref.content_hash
        == second_registry.content_hash
    )


def test_joint_port_revalidates_context_before_reusing_wmr() -> None:
    """A stale registry checksum cannot retain an old WMR through the context route."""

    _problem_value, context = _lane0_cycle_context()
    stale_context = context.model_copy(
        update={"substrate_registry_content_hash": "sha256:" + "e" * 64}
    )

    with pytest.raises(ValueError, match="cycle_substrate_registry_hash_mismatch"):
        JointSimulationPort(
            repo_root=REPO_ROOT,
            cycle_substrate_context=stale_context,
        )


@_requires_owner_catalog
def test_shaped_wmr_ref_without_resolved_object_is_rejected() -> None:
    """A WMR-looking string cannot substitute for a resolved owner object."""

    problem = _problem("shaped_wmr_ref").model_copy(
        update={"runtime_hints": {"world_model_record_ref": "world_model_record_0123456789abcdef"}}
    )
    candidate = _Candidate(
        candidate_id="candidate_shaped_wmr",
        atom=_Atom("candidate_shaped_wmr", "sha256:" + "c" * 64),
        diversity_key=("grant", "firms", "shaped", "wmr"),
    )

    observation = JointSimulationPort(repo_root=REPO_ROOT)(
        candidate=candidate,
        problem=problem,
        cycle_index=0,
    )

    assert observation.status == "simulation_blocked"
    assert "world_model_record_unresolved" in observation.authority_blockers


@pytest.mark.asyncio
async def test_missing_canonical_registry_never_mints_n6_bootstrap_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N7 remains requested when S0 is unavailable; N6 mints no registry."""

    from polisyos.runtime.quality import generation_cycle

    def _owner_unavailable(_repo_root: Path) -> SubstrateRegistry:
        raise FileNotFoundError("lane0 owner unavailable")

    monkeypatch.setattr(
        generation_cycle,
        "build_substrate_registry_from_existing_catalogs",
        _owner_unavailable,
    )
    run = await GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_AcquisitionGrounding(),
        value_port=PendingN8ValuePort(),
        promotion_port=_NoPromotionPort(),
        authority_scope="contract_testing",
        measurement_root_execution_binding=measurement_execution_binding(tmp_path),
        acquisition_owner_gateway=RecordedAcquisitionOwnerGateway(artifacts_by_requirement={}),
        repo_root=REPO_ROOT,
    ).run(
        _problem("missing_canonical_registry"),
        budget_state=_budget(),
        min_cycles=1,
        max_cycles=1,
    )

    cycle = run.cycles[0]
    assert cycle.terminal_kind == "acquisition_required"
    assert cycle.acquisition_receipt is None
    assert "n7_substrate_registry_unresolved" in cycle.counterexample.diagnostic.code
    assert "n7_substrate_registry_unresolved" not in cycle.grounding.issue_codes
    assert "n7_route" not in cycle.revision_request.strategy_payload
    assert "n6.bootstrap" not in json.dumps(run.model_dump(mode="json"))


def test_boundary_wmr_uses_injected_registry_and_problem_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The canonical boundary owner must not rebuild or stamp first-vertical scope."""

    from polisyos.runtime.quality import generation_cycle

    registry = _lane0_registry(
        domain="water_quality",
        source_id="l2_watershed_graph:causal_edges.duckdb",
    )
    problem = _domain_problem(
        domain="water_quality",
        region="dnieper_basin",
        valid_time="2021/2024",
        as_of="2026-07-12",
        outcome="nitrate_load",
        stakeholder_id="watershed_communities",
    )

    def _unexpected_registry_rebuild(_repo_root: Path) -> SubstrateRegistry:
        raise AssertionError("injected_registry_was_ignored")

    monkeypatch.setattr(
        generation_cycle,
        "build_substrate_registry_from_existing_catalogs",
        _unexpected_registry_rebuild,
    )
    record = _build_boundary_world_model_record(
        repo_root=REPO_ROOT,
        problem=problem,
        outcome="nitrate_load",
        policy_slot_ids=("nitrate_load",),
        substrate_registry=registry,
        selected_registry_entry_hashes=(registry.entries[0].entry_content_hash,),
    )

    assert record.policy_domain == "water_quality"
    assert record.region_or_jurisdiction == "dnieper_basin"
    assert record.valid_time_scope == "2021/2024"
    assert record.tx_time_scope == "2026-07-12"
    assert "watershed_communities" in record.population_scope
    assert record.substrate_registry_ref.content_hash == registry.content_hash
    assert {item.entry_content_hash for item in record.substrate_registry_ref.resolved_entries} == {
        registry.entries[0].entry_content_hash
    }
    assert not record.fabric_world_ref.snapshot_root.startswith("/")
    assert "UA" not in json.dumps(record.model_dump(mode="json"))


def test_boundary_wmr_rejects_selected_entry_absent_from_registry() -> None:
    """A shaped selected hash cannot become a boundary-world authority receipt."""

    registry = _lane0_registry(
        domain="water_quality",
        source_id="l2_watershed_graph:causal_edges.duckdb",
    )
    problem = _domain_problem(
        domain="water_quality",
        region="dnieper_basin",
        valid_time="2021/2024",
        as_of="2026-07-12",
        outcome="nitrate_load",
        stakeholder_id="watershed_communities",
    )

    with pytest.raises(WorldModelRecordError, match="boundary_registry_entry_unresolved"):
        _build_boundary_world_model_record(
            repo_root=REPO_ROOT,
            problem=problem,
            outcome="nitrate_load",
            policy_slot_ids=("nitrate_load",),
            substrate_registry=registry,
            selected_registry_entry_hashes=("sha256:" + "0" * 64,),
        )


def _n7_data_requirement_spec() -> DataRequirementSpec:
    return DataRequirementSpec(
        requirement_id="data-requirement:owner-panel-missing",
        claim_id="claim-owner-panel-missing",
        required_data_families=("owner_panel_missing",),
        scope=DataRequirementScope(
            population="firms",
            geography="UA",
            time="annual",
            time_role="observation_time",
        ),
        recency_horizon="P90D",
        lineage_strictness="strict",
        quality_minima=DataQualityMinimums(min_quality_score=0.8, min_completeness=0.95),
        missingness_tolerance=0.02,
        transformation_tolerance="none",
        admissibility_predicates=("source_family_matches_compiled_requirement",),
        mandatory_facets=("source_contract_ref", "lineage_refs"),
        concept_spine_refs=("concept:firm",),
        authority_profile_refs=("authority_profile.research",),
    )


def _canonical_n7_test_atom(
    problem: DesignProblem,
    *,
    candidate_id: str,
    target_world_slot: str,
) -> InterventionAtomBinding:
    """Build a content-valid canonical atom for the isolated N7 consumer test."""

    from polisyos.ir.analytics.interventions import (
        ProofKernelInterventionType,
        QueryTargetKind,
    )
    from polisyos.runtime.quality.intervention_atom_binding import (
        CausalDoExpression,
        DirectEffectBundle,
        IdentificationPlanRef,
        IntendedDownstreamEstimand,
        InterventionAtomBinding,
        OperatorKind,
        TargetSelectorBinding,
        _content_payload_from_fields,
    )

    proof_type = ProofKernelInterventionType.NODE
    selector_ref = gy_content_hash({"target_world_slot": target_world_slot})
    fields = {
        "schema_version": "policyos.runtime.intervention_atom_binding.v1",
        "problem_frame_ref": gy_content_hash(problem.model_dump(mode="json")),
        "policy_spec_ref": gy_content_hash({"policy_spec": candidate_id}),
        "intervention_id": candidate_id,
        "operator_kind": OperatorKind(
            trinity_kind="probe",
            proof_kernel_type=proof_type,
        ),
        "target_selector": TargetSelectorBinding(
            trinity_target={"scope": "all"},
            selector_content_ref=selector_ref,
        ),
        "target_world_slots": (target_world_slot,),
        "read_slots": (),
        "direct_effect_bundle": DirectEffectBundle(
            params={"candidate": candidate_id},
            schedule={"kind": "immediate"},
            mechanism_id="tests.n7.candidate",
        ),
        "causal_do_expr": CausalDoExpression(
            intervention_type=proof_type,
            expression_payload={"intervention_type": "node", "assignments": []},
            write_variables=(target_world_slot,),
            selection_context_ref=selector_ref,
        ),
        "intended_downstream_estimand": IntendedDownstreamEstimand(
            target_kind=QueryTargetKind.EXPECTATION,
            outcome_variables=(target_world_slot,),
        ),
        "causal_path_or_identification_plan_ref": IdentificationPlanRef(
            plan_ref=gy_content_hash({"identification_plan": candidate_id}),
            intervention_type=proof_type,
            backend="test_fixture",
            status="identified",
            theorem_family="test_fixture",
        ),
        "world_model_record_ref": "world_model_record_test",
        "measurement_expectations": {},
        "measurement_expectations_authority": "supporting_metadata",
        "normalized_from": None,
        "producer_ref": "tests.unit.runtime.quality.test_generation_cycle",
        "provenance_refs": ("fixture:n7-candidate",),
        "status": "candidate_unverified",
    }
    content_hash = gy_content_hash(_content_payload_from_fields(fields))
    return InterventionAtomBinding.model_validate(
        {
            **fields,
            "atom_id": f"atom_{content_hash.removeprefix('sha256:')[:16]}",
            "content_hash": content_hash,
        }
    )


def _n7_owner_payload(
    *,
    acquired_family: str,
    source_id: str,
    candidate_id: str,
    candidate_content_hash: str,
    target_world_slots: tuple[str, ...],
) -> dict[str, object]:
    owner_response: dict[str, object] = {
        "owner_response_kind": "recorded_unit_owner_response",
        "acquired_family": acquired_family,
        "source_id": source_id,
        "candidate_id": candidate_id,
    }
    return {
        "owner_response_kind": "real_owner_capture",
        "owner_response": owner_response,
        "raw_owner_response_hash": _n7_stable_json_hash(owner_response),
        "acquired_substrate_registrations": [
            _n7_registration(
                source_id=source_id,
                family_id=acquired_family,
                snapshot_id=f"snapshot:{acquired_family}:2026-07-05",
            ).model_dump(mode="json")
        ],
        "candidate_bindings": [
            {
                "candidate_id": candidate_id,
                "candidate_content_hash": candidate_content_hash,
                "target_world_slots": list(target_world_slots),
            }
        ],
    }


def _n7_stable_json_hash(value: dict[str, object]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _n9_receipt(
    candidate_id: str,
    *,
    consumer_promotable: bool,
    promotion_lane: str = "production",
    non_promotable_reason: str | None = None,
) -> dict[str, object]:
    return {
        "candidate_id": candidate_id,
        "promoted": True,
        "promotion_lane": promotion_lane,
        "consumer_promotable": consumer_promotable,
        "non_promotable_reason": non_promotable_reason,
    }


def _n7_substrate_registry(*, family_id: str = "owner_panel_missing") -> SubstrateRegistry:
    entry = build_substrate_registry_entry(
        _n7_registration(
            source_id=f"baseline.{family_id}",
            family_id=family_id,
            snapshot_id=f"baseline:{family_id}",
        )
    )
    return build_substrate_registry(
        (entry,),
        producer_ref="tests.unit.runtime.quality.test_generation_cycle",
        source_catalog_refs=("test://n6-n7/substrate-registry",),
    )


def _n7_registration(*, source_id: str, family_id: str, snapshot_id: str) -> SubstrateRegistration:
    return SubstrateRegistration(
        source_id=source_id,
        family_id=family_id,
        layer=SubstrateLayer.L1,
        coverage=SubstrateCoverage(
            coverage_score=0.9,
            coverage_kind="recorded_owner_response",
            coverage_rule_ref=f"test://coverage/{family_id}",
            dataset_count=1,
            metric_binding_count=1,
            observation_count=1,
        ),
        trust_tier=SubstrateTrustTier(
            tier="recorded",
            trust_cap=0.8,
            trust_multiplier=0.8,
            authority_ref=f"test://trust/{family_id}",
        ),
        identification_mode="observed_panel",
        schema_regime=SubstrateSchemaRegime(
            schema_regime_id=f"manifest:{family_id}",
            authority_ref=f"test://schema/{family_id}",
        ),
        data_version="2026-07-05",
        snapshot_id=snapshot_id,
        source_snapshot_id=snapshot_id,
        provenance_refs=(f"test://provenance/{source_id}",),
        authority_refs=(f"test://authority/{family_id}",),
    )


def _real_n4_generation_result_with_candidate() -> tuple[dict[str, Any], dict[str, Any]]:
    """Select one content-matched real candidate without pinning a receipt-local id."""

    payload = json.loads(
        (
            REPO_ROOT / "architecture/policy_design_case/layer3_gy_design_generation_contract.json"
        ).read_text(encoding="utf-8")
    )
    for result in payload["generation_results"]:
        dispositions = {
            item.get("candidate_id"): item
            for item in result.get("grounding_dispositions") or ()
            if item.get("candidate_id")
        }
        for candidate in result.get("candidates") or ():
            disposition = dispositions.get(candidate.get("candidate_id"))
            if disposition is not None and disposition.get(
                "shadow_atom_content_hash"
            ) == candidate.get("atom", {}).get("content_hash"):
                return result, candidate
    raise AssertionError("missing content-matched real N4 candidate")


def _recorded_problem_for_candidate(candidate: dict[str, Any]) -> DesignProblem:
    """Resolve the exact historical basis named by a recorded N4 candidate."""

    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    expected_ref = str(candidate["atom"]["problem_frame_ref"])
    matches = tuple(
        n4_contract._design_problem(recording)
        for recording in n4_contract._load_recordings(REPO_ROOT)
        if gy_content_hash(n4_contract._design_problem(recording).model_dump(mode="json"))
        == expected_ref
    )
    assert len(matches) == 1
    return matches[0]


def _real_cg4_proxy_gap_result() -> tuple[dict[str, Any], dict[str, Any]]:
    cg4_payload = json.loads(
        (
            REPO_ROOT / "architecture/policy_design_case/grounding_phrasing_defense_contract.json"
        ).read_text(encoding="utf-8")
    )
    handoff = next(
        item
        for item in cg4_payload["certificate"]["quarantine_handoffs"]
        if item["action"] == "adversarial_validate"
    )
    result, candidate = _real_n4_generation_result_with_candidate()
    disposition = copy.deepcopy(
        next(
            item
            for item in result["grounding_dispositions"]
            if item.get("candidate_id") == candidate["candidate_id"]
        )
    )
    candidate = copy.deepcopy(candidate)
    disposition["candidate_id"] = candidate["candidate_id"]
    disposition["shadow_atom_content_hash"] = candidate["atom"]["content_hash"]
    disposition["disposition"] = "shadow_bound"
    disposition["certificate_chain"] = {
        **(disposition.get("certificate_chain") or {}),
        "quarantine_handoff": handoff,
    }
    return {
        "status": "generated",
        "design_problem_ref": result["design_problem_ref"],
        "candidates": [candidate],
        "grounding_dispositions": [disposition],
    }, candidate


@pytest.mark.asyncio
async def test_controller_runs_counterexample_driven_revision_over_two_real_cycles() -> None:
    generator = _CounterexampleAwareGenerator()
    controller = GenerationCycleController(
        generation_port=generator,
        grounding_port=_AlwaysLowGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=REPO_ROOT,
    )

    run = await controller.run(
        _problem(),
        budget_state=_budget(),
        min_cycles=2,
        max_cycles=3,
    )

    assert isinstance(run, GenerationCycleRun)
    assert [cycle.selected_candidate_ref for cycle in run.cycles[:2]] == [
        "candidate_cycle_1",
        "candidate_cycle_2",
    ]
    assert (
        run.cycles[1].selected_candidate_content_hash
        != run.cycles[0].selected_candidate_content_hash
    )
    assert (
        run.cycles[1].driven_by_counterexample_ref
        == run.cycles[0].counterexample.counterexample_ref
    )
    assert run.cycles[0].revision_request.revision_strategy == "adversarial_validate"
    assert run.cycles[0].revision_request.new_grammar_elements == (
        "lever:grant:adversarial_validate:missing_supporting_data",
    )
    revision = run.cycles[0].revision_request
    assert (
        generation_cycle_module.DesignRevisionRequest.model_validate(
            revision.model_dump(mode="json")
        )
        == revision
    )
    assert run.cycles[1].introduced_grammar_elements == (
        "lever:grant:adversarial_validate:missing_supporting_data",
    )
    assert (
        generator.problems[1].runtime_hints["generation_cycle_revision"]["revision_strategy"]
        == "adversarial_validate"
    )
    assert run.cycles[1].revision_driver == "counterexample"
    assert run.cycles[0].voi_decision.next_action == "advance"
    assert run.terminal_status == "blocked"
    assert run.blocked_reason == "fake_cycle_same_candidate_repeated"
    assert run.cycles[-1].voi_decision.next_action == "advance"
    assert run.cycles[-1].voi_decision.reason == "voi_scheduler_advanced"
    assert run.cycles[-1].refinement_decision.decision == "block_candidate"
    assert run.cycles[-1].search_iteration.status == "blocked_no_retry"
    assert run.fronts.decision.candidate_ids == ()
    assert run.fronts.quarantine.candidate_ids == ("candidate_cycle_1",)
    assert run.fronts.research.candidate_ids == ("candidate_cycle_2",)
    assert run.fronts.portfolio.candidate_ids == ()
    assert run.value_port.status == "value_pending_n8"
    validation_codes = {
        issue.get("code") for issue in validate_generation_cycle_run(run, repo_root=REPO_ROOT)
    }
    # This hash-only repeat guard remains diagnostic, not producer-byte proof.
    assert "fake_cycle_same_candidate_repeated" in validation_codes


@pytest.mark.asyncio
async def test_blocked_scheduler_budget_stop_preserves_recursive_frontier_reason() -> None:
    """Only an observed scheduler deferral may stop traversal for lack of budget."""

    class CandidateController(GenerationCycleController):
        def decide_next_action(self, **kwargs: Any) -> Any:
            decision = super().decide_next_action(**kwargs)
            # Match the candidate handoff's block before promotion. Keep the
            # actual scheduler decision, simulation, and value observations.
            return decision.model_copy(
                update={"next_action": "blocked", "reason": decision.scheduler_reason}
            )

    controller = CandidateController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_StableShadowGrounding(),
        value_port=PendingN8ValuePort(),
    )
    run = await controller.run(_problem(), budget_state=_budget("0"), max_cycles=1)
    cycle = run.cycles[-1]
    assert run.terminal_status == "blocked"
    assert run.blocked_reason == "budget_exhausted_for_next_level"
    assert run.promotion_port.status == "not_promoted"
    assert cycle.terminal_kind == "budget_exhausted"
    assert cycle.voi_decision.next_action == "blocked"
    assert cycle.voi_decision.scheduler_action == "defer"
    terminal = generation_cycle_terminal_state(run)
    assert terminal.kind.value == "budget_exhausted"
    assert terminal.blocking_obligations == [run.blocked_reason]
    assert terminal.budget_kind == "scheduler"
    assert generation_cycle_module.eligible_n9_source_for_run(run) is None

    for changes in (
        {"terminal_kind": "recursive_blocked"},
        {"voi_decision": cycle.voi_decision.model_copy(update={"scheduler_action": "advance"})},
        {"simulation": cycle.simulation.model_copy(update={"diagnostics": {}})},
        {"value_port": cycle.value_port.model_copy(update={"authority_blockers": ()})},
    ):
        altered = run.model_copy(update={"cycles": (cycle.model_copy(update=changes),)})
        assert generation_cycle_terminal_state(altered).kind.value == "recursive_blocked"


@pytest.mark.asyncio
async def test_blocked_voi_action_blocks_run_and_recursive_terminal(tmp_path: Path) -> None:
    class _BlockedActionController(GenerationCycleController):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.n7_route_checks = 0
            self.promotion_calls = 0

        def _promote_completed_generation(self, **kwargs: Any) -> Any:
            self.promotion_calls += 1
            return generation_cycle_module.PromotionPortObservation(
                status="not_promoted", reason="scratch_promotion_spy"
            )

        def decide_next_action(self, **kwargs: Any) -> Any:
            decision = super().decide_next_action(**kwargs)
            return decision.model_copy(
                update={"next_action": "blocked", "reason": "explicit_voi_block"}
            )

        def _plan_n7_requirement_gap_if_requested(
            self, problem: DesignProblem, *, cycle: Any
        ) -> None:
            del problem, cycle
            self.n7_route_checks += 1
            return None

    controller = _BlockedActionController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_AlwaysLowGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=tmp_path,
    )
    run = await controller.run(_problem(), budget_state=_budget(), min_cycles=2, max_cycles=3)

    assert run.terminal_status == "blocked"
    assert run.blocked_reason == "explicit_voi_block"
    assert len(run.cycles) == 1
    assert run.cycles[-1].voi_decision.next_action == "blocked"
    assert run.cycles[-1].voi_decision.reason == "explicit_voi_block"
    assert run.cycles[-1].refinement_decision.decision == "block_candidate"
    assert run.cycles[-1].search_iteration.status == "blocked_no_retry"
    assert controller.n7_route_checks == 0
    assert controller.promotion_calls == 0
    assert run.promotion_port.status == "not_promoted"
    assert run.promotion_port.reason == "generation_cycle_blocked_before_n9:explicit_voi_block"
    terminal = generation_cycle_terminal_state(run)
    assert terminal.kind.value == "recursive_blocked"
    assert terminal.blocking_obligations == ["explicit_voi_block"]

    removed_projection = run.model_copy(
        update={"terminal_status": "completed", "blocked_reason": None}
    )
    issues = generation_cycle_module._validate_generation_cycle_run(
        removed_projection, require_currentness=False
    )
    assert "voi_blocked_action_run_terminal_mismatch" in {issue.get("code") for issue in issues}
    assert generation_cycle_terminal_state(removed_projection).kind.value == "recursive_blocked"

    retained_promotion_marker = run.model_copy(
        update={
            "promotion_port": generation_cycle_module.PromotionPortObservation(
                status="certified_current_valid",
                certified_candidate_ids=("candidate_cycle_1",),
                receipts=({"marker": "retained_without_n9_owner"},),
            )
        }
    )
    promotion_issues = generation_cycle_module._validate_generation_cycle_run(
        retained_promotion_marker, require_currentness=False
    )
    assert "blocked_generation_cycle_n9_admission_mismatch" in {
        issue.get("code") for issue in promotion_issues
    }


@pytest.mark.asyncio
async def test_same_candidate_new_basis_preserves_history_and_current_front() -> None:
    """A changed basis is a new occurrence, not a second current-front row."""

    generator = _SameCandidateNewBasisGenerator()
    problem = _problem("same_subject_new_basis")
    run = await GenerationCycleController(
        generation_port=generator,
        grounding_port=_AlwaysLowGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=REPO_ROOT,
    ).run(
        problem,
        budget_state=_budget(),
        min_cycles=2,
        max_cycles=2,
    )

    assert len(run.candidate_summaries) == 2
    assert tuple(summary.candidate_id for summary in run.candidate_summaries) == (
        "candidate_same_subject",
        "candidate_same_subject",
    )
    assert tuple(summary.content_hash for summary in run.candidate_summaries) == (
        "sha256:" + "1" * 64,
        "sha256:" + "2" * 64,
    )
    assert (
        len(
            {
                (summary.candidate_id, summary.content_hash, summary.cycle_index)
                for summary in run.candidate_summaries
            }
        )
        == 2
    )
    assert tuple(
        cycle.revision_request.revised_problem.design_problem_id for cycle in run.cycles
    ) == (problem.design_problem_id, problem.design_problem_id)
    assert run.cycles[0].design_problem_ref != run.cycles[1].design_problem_ref
    front_ids = tuple(
        candidate_id
        for candidate_ids in run.fronts.candidate_ids_by_front().values()
        for candidate_id in candidate_ids
    )
    assert front_ids == ("candidate_same_subject",)
    assert validate_generation_cycle_candidate_run(run) == ()
    strict_issue_codes = {
        issue["code"] for issue in validate_generation_cycle_run(run, repo_root=REPO_ROOT)
    }
    assert "strangle_receipt_currentness_not_established" in strict_issue_codes
    assert "single_pass_fixture_survives_as_production_cycle" not in strict_issue_codes


@pytest.mark.asyncio
async def test_blocked_n6_preempts_deployment_identity_mismatch_and_keeps_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blocked N6 run is terminal for N9 even when identity would also refuse."""

    current = confidence_ledger_module.capture_loaded_deployment_identity()
    assert current.status == "established"
    mismatched = "policy-engine-deployment:sha256:" + "f" * 64
    if mismatched == current.deployment_identity:
        mismatched = "policy-engine-deployment:sha256:" + "e" * 64
    monkeypatch.setattr(
        confidence_ledger_module,
        "capture_loaded_deployment_identity",
        lambda: LoadedDeploymentIdentityObservation(
            status="established",
            deployment_identity=mismatched,
        ),
    )
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    n9_preparation: list[bool] = []
    monkeypatch.setattr(
        runtime,
        "_prepare_completed_generation",
        lambda **_kwargs: n9_preparation.append(True),
    )

    run = await GenerationCycleController(
        generation_port=_SameCandidateNewBasisGenerator(),
        grounding_port=_AlwaysLowGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=REPO_ROOT,
        promotion_runtime=runtime,
    ).run(
        _problem("deployment_identity_mismatch"),
        budget_state=_budget(),
        min_cycles=2,
        max_cycles=2,
    )

    assert run.terminal_status == "blocked"
    assert run.blocked_reason == "voi_safety_cap_reached_without_scheduler_stop"
    assert run.cycles
    assert run.candidate_summaries
    assert run.deployment_identity_status == "established"
    assert run.deployment_identity == mismatched
    assert run.promotion_port.status == "not_promoted"
    assert run.promotion_port.reason == (
        "generation_cycle_blocked_before_n9:voi_safety_cap_reached_without_scheduler_stop"
    )
    assert run.promotion_port.receipts == ()
    assert n9_preparation == []
    assert generation_cycle_module.eligible_n9_source_for_run(run) is None


@pytest.mark.asyncio
async def test_nonblocked_candidate_source_preserves_canonical_identity_gate(
    tmp_path: Path,
) -> None:
    class _SchedulerStopController(GenerationCycleController):
        def decide_next_action(self, **kwargs: Any) -> Any:
            decision = super().decide_next_action(**kwargs)
            return decision.model_copy(
                update={"next_action": "stop", "reason": "ordinary_scheduler_stop"}
            )

    problem = _problem("nonblocked_identity_gate_control")
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "runtime-store"))
    controller = _SchedulerStopController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_CurrentValidGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=REPO_ROOT,
        promotion_runtime=runtime,
    )
    run = await controller.run(
        problem,
        budget_state=_budget(),
        min_cycles=2,
        max_cycles=3,
    )
    assert run.terminal_status == "completed"
    assert run.schema_version == generation_cycle_module.GENERATION_CYCLE_SCHEMA_VERSION
    assert run.source_custody_limitation is None
    assert "source_custody_limitation" not in run.model_dump(mode="json")
    assert "source_custody_limitation" not in run.model_dump(mode="python")
    legacy = {**run.model_dump(mode="json"), "source_custody_limitation": None}
    assert type(run).model_validate(legacy).model_dump(mode="json") == legacy
    assert controller._source_repository is not None
    assert controller._source_repository.store is runtime.store
    assert run.cycles[-1].terminal_kind == "grounded_abstention"
    assert run.cycles[-1].voi_decision.next_action == "stop"
    reconciled_status, reconciled_reason, reconciled_cycle = (
        generation_cycle_module._reconcile_blocked_voi_action(
            run.cycles[-1],
            terminal_status=run.terminal_status,
            blocked_reason=run.blocked_reason,
        )
    )
    assert reconciled_status == "completed"
    assert reconciled_reason is None
    assert reconciled_cycle is run.cycles[-1]
    n9_source = generation_cycle_module.eligible_n9_source_for_run(run)
    assert n9_source is not None
    assert n9_source.run is run

    current = promotion_sequence_module.capture_loaded_deployment_identity()
    assert current.status == "established"
    assert current.deployment_identity is not None
    mismatched = "policy-engine-deployment:sha256:" + "f" * 64
    if mismatched == current.deployment_identity:
        mismatched = "policy-engine-deployment:sha256:" + "e" * 64
    port = CanonicalN9PromotionPort(repo_root=REPO_ROOT)
    refusal = port(
        admitted_batch=None,
        problem=problem,
        deployment_identity=mismatched,
    )
    assert refusal.reason == "confidence_ledger_refused:deployment_identity_mismatch"
    matching_identity_control = port(
        admitted_batch=None,
        problem=problem,
        deployment_identity=current.deployment_identity,
    )
    assert matching_identity_control.reason == (
        "epoch_validity_refused:promotion_runtime_not_established"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("loaded_identities", "expected_reason"),
    [
        (
            ("a" * 64, "b" * 64),
            "generation_cycle_n6_deployment_identity_stale:"
            "generation_cycle_deployment_identity_mismatch",
        ),
        (
            ("a" * 64, "a" * 64),
            "generation_cycle_n6_census_not_established:n6_census_issuer_not_appointed",
        ),
    ],
    ids=("identity-changes-before-n9", "same-identity-census-remains-unrun"),
)
async def test_pre_n9_rechecks_canonical_identity_without_refusing_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    loaded_identities: tuple[str, str],
    expected_reason: str,
) -> None:
    """The pre-N9 owner recheck blocks authority while retaining N6 candidates."""

    observations = iter(
        LoadedDeploymentIdentityObservation(
            status="established",
            deployment_identity=f"policy-engine-deployment:sha256:{identity}",
        )
        for identity in (*loaded_identities, loaded_identities[-1])
    )
    capture_count = 0

    def capture_loaded_identity() -> LoadedDeploymentIdentityObservation:
        nonlocal capture_count
        capture_count += 1
        return next(observations)

    monkeypatch.setattr(
        confidence_ledger_module,
        "capture_loaded_deployment_identity",
        capture_loaded_identity,
    )
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    n9_preparation: list[bool] = []
    monkeypatch.setattr(
        runtime,
        "_prepare_completed_generation",
        lambda **_kwargs: n9_preparation.append(True),
    )

    class _SchedulerStopController(GenerationCycleController):
        def decide_next_action(self, **kwargs: Any) -> Any:
            decision = super().decide_next_action(**kwargs)
            return decision.model_copy(
                update={"next_action": "stop", "reason": "ordinary_scheduler_stop"}
            )

    run = await _SchedulerStopController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_CurrentValidGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=REPO_ROOT,
        promotion_runtime=runtime,
    ).run(
        _problem("pre_n9_identity_recheck"),
        budget_state=_budget(),
        min_cycles=2,
        max_cycles=3,
    )

    assert capture_count == 2
    assert run.terminal_status == "completed"
    assert run.candidate_summaries
    assert run.deployment_identity_status == "established"
    assert run.deployment_identity == (f"policy-engine-deployment:sha256:{loaded_identities[0]}")
    assert run.promotion_port.status == "not_promoted"
    assert run.promotion_port.reason == expected_reason
    assert n9_preparation == []
    candidate_issues = validate_generation_cycle_candidate_run(run)
    candidate_issue_codes = {issue["code"] for issue in candidate_issues}
    if loaded_identities[0] != loaded_identities[1]:
        stale_issue = next(
            issue
            for issue in candidate_issues
            if issue["code"] == "strangle_receipt_stale"
        )
        assert stale_issue["reason"] == "generation_cycle_deployment_identity_mismatch"
        assert capture_count == 3
    else:
        assert "strangle_receipt_stale" not in candidate_issue_codes
        assert capture_count == 3


@pytest.mark.asyncio
async def test_missing_deployment_identity_does_not_refuse_candidate_computation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown identity keeps N6 candidates but blocks real N9 before preparation."""

    monkeypatch.setattr(
        confidence_ledger_module,
        "capture_loaded_deployment_identity",
        lambda: LoadedDeploymentIdentityObservation(
            status="not_established",
            reason_code="canonical_loaded_runtime_mismatch",
        ),
    )

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    n9_preparation: list[bool] = []
    monkeypatch.setattr(
        runtime,
        "_prepare_completed_generation",
        lambda **_kwargs: n9_preparation.append(True),
    )

    run = await GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
        repo_root=REPO_ROOT,
        promotion_runtime=runtime,
    ).run(_problem("candidate_with_unknown_deployment"), budget_state=_budget(), max_cycles=1)

    assert len(run.cycles) == 1
    assert run.deployment_identity_status == "not_established"
    assert run.deployment_identity is None
    assert run.deployment_identity_reason == "canonical_loaded_runtime_mismatch"
    currentness = generation_cycle_module.currentness_for_generation_cycle_run(run)
    assert currentness.reason_code == "historical_deployment_identity_not_recorded"
    assert currentness.loaded_identity_reason_code == "canonical_loaded_runtime_mismatch"
    assert run.promotion_port.status == "not_promoted"
    assert run.promotion_port.reason == (
        "generation_cycle_n6_census_not_established:loaded_deployment_identity_not_established"
    )
    assert n9_preparation == []

    unprovided_identity_payload = run.model_dump(mode="json")
    unprovided_identity_payload.pop("deployment_identity_status")
    unprovided_identity_payload.pop("deployment_identity")
    unprovided_identity_payload.pop("deployment_identity_reason")
    defaulted_run = GenerationCycleRun.model_validate(unprovided_identity_payload)
    assert defaulted_run.deployment_identity_status == "not_established"
    assert defaulted_run.deployment_identity is None
    assert defaulted_run.deployment_identity_reason == "loaded_deployment_identity_not_supplied"


@pytest.mark.asyncio
async def test_inspect_generation_cycle_run_uses_one_confidence_ledger_observation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Strict currentness issues and the retained observation share one owner read."""
    run = await GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
        repo_root=REPO_ROOT,
        promotion_runtime=PromotionRuntime(store=FileSystemCAS(tmp_path / "sources")),
    ).run(_problem("single_n6_observation"), budget_state=_budget(), max_cycles=1)
    assert run.source_custody_limitation is None
    recorded_identity = "policy-engine-deployment:sha256:" + "a" * 64
    loaded_identity = "policy-engine-deployment:sha256:" + "b" * 64
    run = run.model_copy(
        update={
            "deployment_identity_status": "established",
            "deployment_identity": recorded_identity,
            "deployment_identity_reason": None,
        }
    )
    stale = generation_cycle_module.N6DeploymentCurrentnessObservation(
        status="stale",
        census_verdict="FAIL",
        recorded_identity_status="established",
        recorded_deployment_identity=recorded_identity,
        loaded_identity_status="established",
        loaded_deployment_identity=loaded_identity,
        reason_code="generation_cycle_deployment_identity_mismatch",
        unresolved_by_construction=(),
    )
    later_current = generation_cycle_module.N6DeploymentCurrentnessObservation(
        status="current",
        census_verdict="PASS",
        recorded_identity_status="established",
        recorded_deployment_identity=recorded_identity,
        loaded_identity_status="established",
        loaded_deployment_identity=recorded_identity,
        reason_code="n6_currentness_established",
        unresolved_by_construction=(),
    )
    observations = [stale, later_current]
    calls: list[dict[str, object]] = []

    def observe(**kwargs: object) -> generation_cycle_module.N6DeploymentCurrentnessObservation:
        calls.append(dict(kwargs))
        return observations[min(len(calls) - 1, 1)]

    monkeypatch.setattr(generation_cycle_module, "observe_n6_deployment_currentness", observe)

    inspection = generation_cycle_module.inspect_generation_cycle_run(run)

    assert len(calls) == 1
    assert inspection.currentness == stale
    assert {(issue["code"], issue.get("reason")) for issue in inspection.issues} >= {
        ("strangle_receipt_stale", "generation_cycle_deployment_identity_mismatch")
    }

    # A second inspection sees a matching deployment. The fixture still
    # lacks producer source receipts, so the single terminal cannot close.
    from tools.quality.validation import check_layer3_gy_second_domain_pack as pack

    plan = pack.build_gy_comparison_projection_plan(run.model_dump(mode="json"), admissions=())
    closure = pack._n6_single_terminal_gap_closure(run, comparison_plan=plan)
    assert len(calls) == 2
    assert calls[0] == calls[1]
    assert closure["cycle_count"] == 1
    assert closure["validation_issues"] == [
        {
            "code": "generation_cycle_source_preservation_not_established",
            "reason": "not_established",
        }
    ]
    assert closure["closed"] is False
    assert closure["reason_code"] == "n6_single_terminal_validation_not_proven"
    assert closure["receipt_ref"].startswith("sha256:")


@pytest.mark.asyncio
async def test_blocked_run_preserves_current_occurrence_and_basis_without_n9(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The current N6 occurrence survives a terminal block without entering N9."""

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    n9_preparation: list[bool] = []
    monkeypatch.setattr(
        runtime,
        "_prepare_completed_generation",
        lambda **_kwargs: n9_preparation.append(True),
    )
    run = await GenerationCycleController(
        generation_port=_SameCandidateNewBasisGenerator(),
        grounding_port=_AlwaysLowGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=REPO_ROOT,
        promotion_runtime=runtime,
    ).run(
        _problem("same_subject_owner_basis"),
        budget_state=_budget(),
        min_cycles=2,
        max_cycles=2,
    )

    assert run.terminal_status == "blocked"
    assert run.blocked_reason == "voi_safety_cap_reached_without_scheduler_stop"
    assert len(run.cycles) == 2
    assert run.cycles[0].design_problem_ref != run.cycles[1].design_problem_ref
    assert run.cycles[-1].design_problem_basis_ref == run.cycles[-1].design_problem_ref
    assert tuple(summary.content_hash for summary in run.candidate_summaries) == (
        "sha256:" + "1" * 64,
        "sha256:" + "2" * 64,
    )
    front_ids = tuple(
        candidate_id
        for candidate_ids in run.fronts.candidate_ids_by_front().values()
        for candidate_id in candidate_ids
    )
    assert front_ids == ("candidate_same_subject",)
    assert n9_preparation == []
    assert run.promotion_port.reason == (
        "generation_cycle_blocked_before_n9:voi_safety_cap_reached_without_scheduler_stop"
    )
    assert generation_cycle_module.eligible_n9_source_for_run(run) is None


@pytest.mark.asyncio
async def test_nonblocked_latest_occurrence_reaches_runtime_or_types_currentness_unrun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep ordinary N6 work visible and pass its latest basis when currentness permits."""

    generator = _SameCandidateNewBasisGenerator()
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    observed: dict[str, object] = {}
    prepare = runtime._prepare_completed_generation

    def capture_prepare(*, problem: DesignProblem, summaries: Any) -> Any:
        observed["problem"] = problem
        observed["summaries"] = tuple(summaries)
        return prepare(problem=problem, summaries=summaries)

    monkeypatch.setattr(runtime, "_prepare_completed_generation", capture_prepare)

    class _CurrentValidOnSecondCycleGrounding:
        def __init__(self) -> None:
            self._initial_gap = _AlwaysLowGrounding()
            self._current_grounding = _CurrentValidGrounding()

        def __call__(
            self,
            *,
            candidate: Any,
            problem: DesignProblem,
            cycle_index: int,
            generation_result: Any | None = None,
        ) -> CandidateGroundingObservation:
            grounding = self._initial_gap if cycle_index == 0 else self._current_grounding
            return grounding(
                candidate=candidate,
                problem=problem,
                cycle_index=cycle_index,
                generation_result=generation_result,
            )

    problem = _problem("same_subject_owner_basis_nonblocked_control")
    run = await GenerationCycleController(
        generation_port=generator,
        grounding_port=_CurrentValidOnSecondCycleGrounding(),
        value_port=_ReadyValuePort(),
        repo_root=REPO_ROOT,
        promotion_runtime=runtime,
    ).run(
        problem,
        budget_state=_budget(),
        min_cycles=2,
        max_cycles=3,
    )

    assert run.terminal_status == "completed"
    assert run.blocked_reason is None
    assert len(run.cycles) == 2
    assert run.cycles[0].terminal_kind == "search_ceiling_repair_required"
    assert run.cycles[0].voi_decision.next_action == "advance"
    assert run.cycles[0].voi_decision.reason == "voi_scheduler_advanced"
    assert run.cycles[-1].terminal_kind == "grounded_admissible"
    assert run.cycles[-1].voi_decision.next_action == "stop"
    assert run.cycles[-1].voi_decision.reason == ("terminal_stops_loop:grounded_admissible")
    assert run.cycles[0].design_problem_ref != run.cycles[-1].design_problem_ref
    assert gy_content_hash(generator.problems[-1].model_dump(mode="json")) == (
        run.cycles[-1].design_problem_basis_ref
    )
    assert tuple(summary.content_hash for summary in run.candidate_summaries) == (
        "sha256:" + "1" * 64,
        "sha256:" + "2" * 64,
    )
    front_ids = tuple(
        candidate_id
        for candidate_ids in run.fronts.candidate_ids_by_front().values()
        for candidate_id in candidate_ids
    )
    assert front_ids == ("candidate_same_subject",)

    currentness = confidence_ledger_module.observe_n6_deployment_currentness(
        recorded_identity_status=run.deployment_identity_status,
        recorded_deployment_identity=run.deployment_identity,
    )
    unrun_reason = "generation_cycle_n6_census_not_established:n6_census_issuer_not_appointed"
    if run.promotion_port.reason != unrun_reason:
        assert currentness.status == "current"
        assert currentness.census_verdict == "PASS"
        assert run.promotion_port.status == "not_promoted"
        assert run.promotion_port.reason == "epoch_validity_refused:policy_admission_missing"
        owner_summaries = observed.get("summaries")
        assert isinstance(owner_summaries, tuple)
        assert len(owner_summaries) == 1
        assert owner_summaries[0].candidate_id == "candidate_same_subject"
        assert owner_summaries[0].content_hash == "sha256:" + "2" * 64
        owner_problem = observed.get("problem")
        assert isinstance(owner_problem, DesignProblem)
        assert owner_problem == generator.problems[-1]
        assert gy_content_hash(owner_problem.model_dump(mode="json")) == (
            run.cycles[-1].design_problem_basis_ref
        )
    else:
        assert currentness.status == "not_established"
        assert currentness.census_verdict == "UNRUN"
        assert currentness.reason_code == "n6_census_issuer_not_appointed"
        assert run.strangle_receipt.status == "not_established"
        assert "n6_census_issuer_not_appointed" in run.strangle_receipt.limitation_refs
        assert run.promotion_port.status == "not_promoted"
        assert run.promotion_port.reason == unrun_reason
        assert observed == {}


@pytest.fixture
def actual_n4_source_for_generation_cycle(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[DesignProblem, Any]:
    """Reuse the actual N4 owner fixture before the async N6 test starts."""

    from tests.unit.runtime.quality.test_generation_source import actual_n4_source

    build_source = getattr(actual_n4_source, "__wrapped__", None)
    if not callable(build_source):
        raise AssertionError("actual_n4_source_fixture_builder_unavailable")
    return build_source(tmp_path_factory)


class _SingleActualN4OrganGenerator:
    """Return one genuine N4 organ for its exact problem and cycle."""

    def __init__(self, *, problem: DesignProblem, organ: Any) -> None:
        self._problem = problem
        self._organ = organ

    async def __call__(self, problem: DesignProblem, *, cycle_index: int) -> Any:
        if problem != self._problem or cycle_index != 0:
            raise AssertionError("actual_n4_organ_input_or_cycle_mismatch")
        return self._organ


@pytest.mark.asyncio
async def test_unappointed_n6_replays_exact_isolated_n9_without_consumer_eligibility(
    tmp_path: Path,
    actual_n4_source_for_generation_cycle: tuple[DesignProblem, Any],
) -> None:
    """N6 may replay N9 only in an isolated ledger while its census stays unresolved."""

    problem, organ = actual_n4_source_for_generation_cycle
    generator = _SingleActualN4OrganGenerator(problem=problem, organ=organ)
    initial_currentness = confidence_ledger_module.observe_n6_deployment_currentness(
        recorded_identity_status=None,
        recorded_deployment_identity=None,
    )
    assert initial_currentness.status == "not_established"

    factory = contract._OneShotVerificationSessionFactory(REPO_ROOT, tmp_path / "n9-verification")
    verification_port = CanonicalN9PromotionPort._for_verification(
        repo_root=REPO_ROOT,
        confidence_ledger_session_factory=factory,
    )
    source_store = FileSystemCAS(tmp_path / "n6-source-cas")
    controller = GenerationCycleController(
        generation_port=generator,
        grounding_port=_CurrentValidGrounding(),
        value_port=_ReadyValuePort(),
        promotion_port=verification_port,
        artifact_store=source_store,
        repo_root=REPO_ROOT,
        authority_scope="contract_testing",
    )
    run = await controller.run(
        problem,
        budget_state=_budget(),
        min_cycles=1,
        max_cycles=1,
    )

    assert run.terminal_status == "completed"
    assert len(run.cycles) == 1
    currentness = generation_cycle_module.currentness_for_generation_cycle_run(run)
    source_receipt = run.source_preservation_receipt
    assert source_receipt is not None
    assert source_receipt.status == "strangled"
    assert source_receipt.synthetic is True
    assert source_receipt.expected_identity_count == len(organ.result.candidates)
    assert source_receipt.retained_identity_count == len(organ.result.candidates)
    assert source_receipt.source_refs == tuple(run.source_handoff_refs)
    assert source_receipt.source_refs
    exact_unappointed_identity = (
        initial_currentness.reason_code == "n6_census_issuer_not_appointed"
        and initial_currentness.census_verdict == "UNRUN"
        and initial_currentness.loaded_identity_status == "established"
        and initial_currentness.loaded_deployment_identity is not None
    )
    host = sys.modules.get("_polisyos_early_host")
    session = vars(host).get("_HOST_SESSION") if host is not None else None
    locked = isinstance(session, dict) and session.get("native_capture_profile") == (
        "locked_wheel_providers"
    )
    if locked or initial_currentness.loaded_identity_status == "established":
        assert exact_unappointed_identity, initial_currentness
    else:
        assert initial_currentness.reason_code == "loaded_deployment_identity_not_established"
    source_refusal = generation_cycle_module._source_custody_authority_refusal(
        run.source_custody_limitation,
        source_receipt,
    )
    assert source_refusal is None
    source_replay_args = {
        "source_receipt": source_receipt,
        "source_run_id": source_receipt.run_id,
        "source_synthetic": controller._source_synthetic,
        "source_custody_limitation": controller._source_custody_limitation,
        "source_handoff_refs": tuple(controller._source_handoff_refs),
        "source_handoff_selected_refs": tuple(controller._source_handoff_selected_refs),
        "source_handoff_read_refs": tuple(controller._source_handoff_read_refs),
        "source_expected_identities": tuple(controller._source_expected_identities),
        "source_issues": tuple(controller._source_issues),
        "source_organs": tuple(controller._source_organs),
    }
    if not exact_unappointed_identity:
        assert factory.callback_attempt_count == 0
        assert factory.session_open_count == 0
        assert run.promotion_port.status == "not_promoted"
        assert run.promotion_port.reason == (
            "generation_cycle_n6_census_not_established:"
            + (
                initial_currentness.reason_code
                if run.deployment_identity_status != "established"
                else currentness.reason_code
            )
        )
        assert run.promotion_port.receipts == ()
        assert run.strangle_receipt.status == "not_established"
        return

    assert run.promotion_port.status == "not_promoted"
    assert run.promotion_port.reason == "verification_n9_sequence_non_consumer"
    assert run.promotion_port.certified_candidate_ids == ()
    assert factory.callback_attempt_count == 1
    assert factory.session_open_count == 1
    assert factory.problem == problem
    assert factory.session is not None
    assert factory.session.is_authority_session is False
    assert factory.session.authority_provenance == "verification"

    expected_candidate_ids = tuple(
        summary.candidate_id
        for summary in generation_cycle_module._current_candidate_summaries(run.candidate_summaries)
    )
    assert factory.candidate_ids == expected_candidate_ids
    assert expected_candidate_ids == tuple(
        candidate.candidate_id for candidate in organ.result.candidates
    )
    receipts = tuple(
        CanonicalPromotionReceipt.model_validate(payload) for payload in run.promotion_port.receipts
    )
    assert tuple(receipt.candidate_id for receipt in receipts) == expected_candidate_ids
    assert len(receipts) == len(expected_candidate_ids)
    assert all(
        receipt.status == "shadow"
        and receipt.promoted is False
        and receipt.consumer_promotable is False
        and receipt.authority_derivation_trace is None
        and receipt.trace_content_hash is None
        and receipt.promotion_lane == "unresolved"
        and receipt.cg2_resolution_reason is None
        and receipt.owner_projection.grounding_decision_certificate is None
        and receipt.owner_projection.credal_reference is None
        and receipt.non_promotable_reason == "verification_only_replay"
        and receipt.confidence_ledger_projection.authority_provenance == "verification"
        and receipt.confidence_ledger_semantic_projection is not None
        and receipt.confidence_ledger_semantic_projection.authority_provenance == "verification"
        for receipt in receipts
    )

    assert currentness.status == "not_established"
    assert currentness.census_verdict == "UNRUN"
    assert currentness.reason_code == "n6_census_issuer_not_appointed"
    assert currentness.loaded_identity_status == "established"
    assert currentness.loaded_deployment_identity == run.deployment_identity
    assert run.strangle_receipt.status == "not_established"
    assert "n6_census_issuer_not_appointed" in run.strangle_receipt.limitation_refs
    assert all(summary.certified_by_n9 is False for summary in run.candidate_summaries)
    assert generation_cycle_module.eligible_n9_source_for_run(run) is None

    assert generation_cycle_module._verification_n9_replay_is_permitted(
        authority_scope="contract_testing",
        promotion_runtime=None,
        promotion_port=verification_port,
        candidate_source_only=False,
        source_refusal=source_refusal,
        **source_replay_args,
        n6_currentness=initial_currentness,
        post_loop_currentness=currentness,
        deployment_identity_status=run.deployment_identity_status,
        deployment_identity=run.deployment_identity,
        candidate_summaries=generation_cycle_module._current_candidate_summaries(
            run.candidate_summaries
        ),
    )

    class _PortWrapper:
        def __call__(self, **kwargs: Any) -> PromotionPortObservation:
            del kwargs
            raise AssertionError("a wrapper must not enter isolated N9 verification")

    assert not generation_cycle_module._verification_n9_replay_is_permitted(
        authority_scope="contract_testing",
        promotion_runtime=None,
        promotion_port=_PortWrapper(),
        candidate_source_only=False,
        source_refusal=source_refusal,
        **source_replay_args,
        n6_currentness=initial_currentness,
        post_loop_currentness=currentness,
        deployment_identity_status=run.deployment_identity_status,
        deployment_identity=run.deployment_identity,
        candidate_summaries=generation_cycle_module._current_candidate_summaries(
            run.candidate_summaries
        ),
    )
    assert not generation_cycle_module._verification_n9_replay_is_permitted(
        authority_scope="contract_testing",
        promotion_runtime=object(),
        promotion_port=verification_port,
        candidate_source_only=False,
        source_refusal=source_refusal,
        **source_replay_args,
        n6_currentness=initial_currentness,
        post_loop_currentness=currentness,
        deployment_identity_status=run.deployment_identity_status,
        deployment_identity=run.deployment_identity,
        candidate_summaries=generation_cycle_module._current_candidate_summaries(
            run.candidate_summaries
        ),
    )


@pytest.mark.asyncio
async def test_unappointed_n6_replays_exact_empty_synthetic_source_as_nonconsumer(
    tmp_path: Path,
) -> None:
    """Lane-0's empty synthetic source stays limited while N9 emits only verifier receipts."""

    initial_currentness = confidence_ledger_module.observe_n6_deployment_currentness(
        recorded_identity_status=None,
        recorded_deployment_identity=None,
    )
    factory = contract._OneShotVerificationSessionFactory(REPO_ROOT, tmp_path / "n9-verification")
    verification_port = CanonicalN9PromotionPort._for_verification(
        repo_root=REPO_ROOT,
        confidence_ledger_session_factory=factory,
    )

    controller = GenerationCycleController(
        generation_port=contract._Lane0GenerationPort(),
        grounding_port=PolicyGroundingPort(),
        value_port=PendingN8ValuePort(),
        promotion_port=verification_port,
        artifact_store=FileSystemCAS(tmp_path / "n6-source-cas"),
        repo_root=REPO_ROOT,
        generated_at=contract._FIXED_GENERATED_AT,
        authority_scope="contract_testing",
    )
    run = await controller.run(
        contract._design_problem(),
        budget_state=_budget(),
        min_cycles=2,
        max_cycles=3,
    )

    assert run.terminal_status == "completed"
    assert len(run.cycles) == 2
    assert run.cycles[0].terminal_kind == "search_ceiling_repair_required"
    assert run.cycles[0].voi_decision.next_action == "advance"
    assert run.cycles[1].terminal_kind == "acquisition_required"
    assert run.cycles[1].voi_decision.next_action == "escalate"
    assert (
        "generation_result_problem_scope_unestablished" not in run.cycles[0].grounding.issue_codes
    )
    assert "candidate_cgf_proposal_id_mismatch" not in run.cycles[1].grounding.issue_codes
    assert "candidate_cgf_raw_hash_mismatch" not in run.cycles[1].grounding.issue_codes
    assert "novel_cg3" in run.cycles[1].grounding.issue_codes
    source_receipt = run.source_preservation_receipt
    assert source_receipt is not None
    source_refusal = generation_cycle_module._source_custody_authority_refusal(
        run.source_custody_limitation,
        source_receipt,
    )
    assert source_refusal == (
        "generation_cycle_source_preservation_not_established",
        "not_established",
    )
    assert source_receipt.status == "not_established"
    assert source_receipt.synthetic is True
    assert source_receipt.source_refs == ()
    assert source_receipt.expected_identity_count == 0
    assert source_receipt.retained_identity_count == 0
    assert source_receipt.expected_identity_digest == gy_content_hash([])
    assert source_receipt.expected_identity_digest == source_receipt.retained_identity_digest
    assert source_receipt.issues == ()
    assert run.synthetic is True
    assert run.source_custody_limitation is None
    assert controller._source_synthetic is True
    assert controller._source_handoff_refs == []
    assert controller._source_handoff_selected_refs == []
    assert controller._source_handoff_read_refs == []
    assert controller._source_expected_identities == []
    assert controller._source_issues == []
    assert controller._source_organs == []

    source_replay_args = {
        "source_refusal": source_refusal,
        "source_receipt": source_receipt,
        "source_run_id": controller._source_run_id,
        "source_synthetic": controller._source_synthetic,
        "source_custody_limitation": controller._source_custody_limitation,
        "source_handoff_refs": tuple(controller._source_handoff_refs),
        "source_handoff_selected_refs": tuple(controller._source_handoff_selected_refs),
        "source_handoff_read_refs": tuple(controller._source_handoff_read_refs),
        "source_expected_identities": tuple(controller._source_expected_identities),
        "source_issues": tuple(controller._source_issues),
        "source_organs": tuple(controller._source_organs),
    }
    assert generation_cycle_module._verification_n9_empty_synthetic_source_is_exact(
        authority_scope="contract_testing",
        **source_replay_args,
    )
    assert not generation_cycle_module._verification_n9_empty_synthetic_source_is_exact(
        authority_scope="contract_testing",
        **{
            **source_replay_args,
            "source_receipt": source_receipt.model_copy(
                update={"source_refs": ("sha256:" + "a" * 64,)}
            ),
        },
    )
    assert not generation_cycle_module._verification_n9_empty_synthetic_source_is_exact(
        authority_scope="contract_testing",
        **{
            **source_replay_args,
            "source_receipt": source_receipt.model_copy(
                update={"issues": ("source_replay_failed",)}
            ),
        },
    )
    assert not generation_cycle_module._verification_n9_empty_synthetic_source_is_exact(
        authority_scope="contract_testing",
        **{
            **source_replay_args,
            "source_expected_identities": (
                ("sha256:" + "b" * 64, "candidate_x", "sha256:" + "c" * 64),
            ),
        },
    )
    assert not generation_cycle_module._verification_n9_empty_synthetic_source_is_exact(
        authority_scope="contract_testing",
        **{
            **source_replay_args,
            "source_synthetic": None,
        },
    )
    assert not generation_cycle_module._verification_n9_empty_synthetic_source_is_exact(
        authority_scope="contract_testing",
        **{
            **source_replay_args,
            "source_refusal": (
                "generation_cycle_source_preservation_not_established",
                "drift",
            ),
            "source_receipt": source_receipt.model_copy(
                update={
                    "status": "drift",
                    "issues": ("source_replay_failed",),
                }
            ),
        },
    )

    exact_unappointed_identity = (
        initial_currentness.reason_code == "n6_census_issuer_not_appointed"
        and initial_currentness.census_verdict == "UNRUN"
        and initial_currentness.loaded_identity_status == "established"
        and initial_currentness.loaded_deployment_identity is not None
    )
    host = sys.modules.get("_polisyos_early_host")
    session = vars(host).get("_HOST_SESSION") if host is not None else None
    locked = isinstance(session, dict) and session.get("native_capture_profile") == (
        "locked_wheel_providers"
    )
    if locked or initial_currentness.loaded_identity_status == "established":
        assert exact_unappointed_identity, initial_currentness
    else:
        assert initial_currentness.reason_code == "loaded_deployment_identity_not_established"

    if not exact_unappointed_identity:
        assert factory.callback_attempt_count == 0
        assert factory.session_open_count == 0
        assert run.promotion_port.status == "not_promoted"
        assert run.promotion_port.receipts == ()
        assert run.strangle_receipt.status == "not_established"
        return

    expected_candidate_ids = tuple(
        summary.candidate_id
        for summary in generation_cycle_module._current_candidate_summaries(run.candidate_summaries)
    )
    assert expected_candidate_ids == (
        "candidate_lane0_cycle_001",
        "candidate_lane0_cycle_002",
    )
    assert factory.candidate_ids == expected_candidate_ids
    assert factory.callback_attempt_count == 1
    assert factory.session_open_count == 1
    assert run.promotion_port.status == "not_promoted"
    assert run.promotion_port.reason == "verification_n9_sequence_non_consumer"
    assert run.promotion_port.certified_candidate_ids == ()
    receipts = tuple(
        CanonicalPromotionReceipt.model_validate(payload) for payload in run.promotion_port.receipts
    )
    assert tuple(receipt.candidate_id for receipt in receipts) == expected_candidate_ids
    assert len(receipts) == 2
    assert all(
        receipt.status == "shadow"
        and receipt.promoted is False
        and receipt.consumer_promotable is False
        and receipt.authority_derivation_trace is None
        and receipt.trace_content_hash is None
        and receipt.promotion_lane == "unresolved"
        and receipt.cg2_resolution_reason is None
        and receipt.owner_projection.grounding_decision_certificate is None
        and receipt.owner_projection.credal_reference is None
        and receipt.non_promotable_reason == "verification_only_replay"
        and receipt.confidence_ledger_projection.authority_provenance == "verification"
        and receipt.confidence_ledger_semantic_projection is not None
        and receipt.confidence_ledger_semantic_projection.authority_provenance == "verification"
        for receipt in receipts
    )
    assert factory.session is not None
    assert factory.session.is_authority_session is False
    assert factory.session.authority_provenance == "verification"
    currentness = generation_cycle_module.currentness_for_generation_cycle_run(run)
    assert currentness.status == "not_established"
    assert currentness.census_verdict == "UNRUN"
    assert currentness.reason_code == "n6_census_issuer_not_appointed"
    assert run.strangle_receipt.status == "not_established"
    assert "n6_census_issuer_not_appointed" in run.strangle_receipt.limitation_refs
    assert all(summary.certified_by_n9 is False for summary in run.candidate_summaries)
    assert generation_cycle_module.eligible_n9_source_for_run(run) is None

    # A testing operation cannot assign a CG2 lane to an unresolved receipt.
    for field, value in (
        ("promotion_lane", "contract_testing"),
        ("promotion_lane", "production"),
        ("cg2_resolution_reason", "synthetic_input_cannot_grant_authority"),
        ("non_promotable_reason", None),
        ("consumer_promotable", True),
    ):
        claimed = dict(run.promotion_port.receipts[0], **{field: value})
        observation = run.promotion_port.model_copy(
            update={"receipts": (claimed, *run.promotion_port.receipts[1:])}
        )
        assert not generation_cycle_module._verification_n9_observation_is_nonconsumer(
            observation, expected_candidate_ids=expected_candidate_ids
        )


def test_changed_population_and_model_rebind_owner_basis_and_occurrence(
    tmp_path: Path,
) -> None:
    """A population/model change must not reuse the prior promotion basis."""

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem("changed_basis_owner")
    summary = _open_world_summary("changed_basis_candidate")
    original = runtime._prepare_completed_generation(problem=problem, summaries=(summary,))
    assert hasattr(original, "contexts")

    changed_problem = problem.model_copy(
        update={
            "model_spec_ref": "sha256:" + "9" * 64,
            "stakeholders": [
                DesignStakeholder(
                    stakeholder_id="large_firms",
                    name="Large firms",
                    role="target_population",
                )
            ],
        }
    )
    changed = runtime._prepare_completed_generation(
        problem=changed_problem,
        summaries=(summary,),
    )
    assert hasattr(changed, "contexts")

    original_statement = original.contexts.aggregate_context.statement
    changed_statement = changed.contexts.aggregate_context.statement
    assert (
        original_statement.design_problem_binding_ref
        != changed_statement.design_problem_binding_ref
    )
    assert (
        original_statement.design_problem_binding_content_hash
        != changed_statement.design_problem_binding_content_hash
    )
    original_occurrence = original.contexts.ordered_bound_members[0].statement
    changed_occurrence = changed.contexts.ordered_bound_members[0].statement
    assert (
        original_occurrence.candidate_occurrence_ref != changed_occurrence.candidate_occurrence_ref
    )
    original_occurrence_record = runtime.context_repository.resolve_occurrence(
        occurrence_ref=original_occurrence.candidate_occurrence_ref
    )
    changed_occurrence_record = runtime.context_repository.resolve_occurrence(
        occurrence_ref=changed_occurrence.candidate_occurrence_ref
    )
    assert core_contracts.c4_semantic_digest(
        "candidate_occurrence", original_occurrence_record
    ) != core_contracts.c4_semantic_digest("candidate_occurrence", changed_occurrence_record)


def test_generation_cycle_revision_scope_preserves_problem_population_and_model() -> None:
    """Only the two N6-owned revision hints may vary across a context rebind."""

    problem = _problem("context_rebind_scope")
    revised = problem.model_copy(
        update={
            "runtime_hints": {
                **problem.runtime_hints,
                "generation_cycle_grammar": ("seed", "owned_axis"),
                "generation_cycle_revision": {"revision_strategy": "counterexample"},
            }
        }
    )

    assert generation_cycle_module._generation_cycle_revision_problem_scope_projection(
        problem
    ) == generation_cycle_module._generation_cycle_revision_problem_scope_projection(revised)
    for changed in (
        revised.model_copy(update={"model_spec_ref": "sha256:" + "9" * 64}),
        revised.model_copy(
            update={
                "stakeholders": [
                    DesignStakeholder(
                        stakeholder_id="different_population",
                        name="Different population",
                        role="target_population",
                    )
                ]
            }
        ),
        revised.model_copy(
            update={
                "jurisdiction_time": revised.jurisdiction_time.model_copy(update={"region": "PL"})
            }
        ),
    ):
        assert generation_cycle_module._generation_cycle_revision_problem_scope_projection(
            problem
        ) != generation_cycle_module._generation_cycle_revision_problem_scope_projection(changed)


def test_cycle_context_revision_rejects_changed_problem_scope() -> None:
    """Population, model, and jurisdiction edits cannot ride an N6 hint rebind."""

    problem, context = _lane0_cycle_context()
    controller = GenerationCycleController(cycle_substrate_context=context)
    revised = problem.model_copy(
        update={
            "runtime_hints": {
                **problem.runtime_hints,
                "generation_cycle_grammar": ("seed", "owned_axis"),
                "generation_cycle_revision": {"revision_strategy": "counterexample"},
            }
        }
    )
    changed_problems = (
        revised.model_copy(update={"model_spec_ref": "sha256:" + "9" * 64}),
        revised.model_copy(
            update={
                "stakeholders": [
                    DesignStakeholder(
                        stakeholder_id="different_population",
                        name="Different population",
                        role="target_population",
                    )
                ]
            }
        ),
        revised.model_copy(
            update={
                "jurisdiction_time": revised.jurisdiction_time.model_copy(update={"region": "PL"})
            }
        ),
    )

    for changed in changed_problems:
        with pytest.raises(
            GenerationCycleError,
            match="generation_cycle_revision_problem_scope_changed",
        ):
            controller._rebind_cycle_substrate_context_for_revision(problem, changed)


@_requires_owner_catalog
def test_cycle_context_revision_discovers_generation_port_context() -> None:
    """A controller cannot skip rebinding by storing context only on its N4 port."""

    problem, context, _candidate = _canonical_strict_world_case()
    generation_port = SimpleNamespace(_cycle_substrate_context=context)
    controller = GenerationCycleController(generation_port=generation_port)
    revised = problem.model_copy(
        update={
            "runtime_hints": {
                **problem.runtime_hints,
                "generation_cycle_grammar": ("seed", "owned_axis"),
                "generation_cycle_revision": {"revision_strategy": "counterexample"},
            }
        }
    )

    with pytest.raises(
        GenerationCycleError,
        match="generation_cycle_context_rebind_owner_missing",
    ):
        controller._rebind_cycle_substrate_context_for_revision(problem, revised)


@_requires_owner_catalog
def test_cycle_context_revision_rejects_stale_context_content() -> None:
    """A stale context self-hash is refused before any new owner artifact is written."""

    from pydantic import ValidationError

    problem, context, _candidate = _canonical_strict_world_case()
    stale_context = context.model_copy(update={"content_hash": "sha256:" + "0" * 64})
    with pytest.raises(ValidationError, match="cycle_substrate_content_hash_mismatch"):
        GenerationCycleController(cycle_substrate_context=stale_context)

    # A port may also supply a stale context after the controller was constructed.
    generation_port = SimpleNamespace(_cycle_substrate_context=context)
    controller = GenerationCycleController(generation_port=generation_port)
    generation_port._cycle_substrate_context = stale_context
    revised = problem.model_copy(
        update={
            "runtime_hints": {
                **problem.runtime_hints,
                "generation_cycle_grammar": ("seed", "owned_axis"),
                "generation_cycle_revision": {"revision_strategy": "counterexample"},
            }
        }
    )

    with pytest.raises(
        GenerationCycleError,
        match="generation_cycle_context_rebind_prior_context_invalid",
    ):
        controller._rebind_cycle_substrate_context_for_revision(problem, revised)


@pytest.mark.asyncio
async def test_cycle_context_revision_refuses_without_verified_job_scope(
    tmp_path: Path,
) -> None:
    """A controller cannot turn an unissued job scope into a current owner write."""

    from types import SimpleNamespace

    from polisyos.core.security import (
        AccessScope,
        reset_current_access_scope,
        set_current_access_scope,
        tenant_scope,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        CycleSubstrateContextArtifactOwner,
        build_cycle_substrate_context,
    )

    problem, context = _lane0_cycle_context()
    context = build_cycle_substrate_context(
        design_problem_ref=context.design_problem_ref,
        domain=context.domain,
        substrate_registry=context.substrate_registry,
        selected_registry_entry_hashes=context.selected_registry_entry_hashes,
        world_model_record=context.world_model_record,
        intervention_substrate=context.intervention_substrate,
        candidate_levers=(),
        transport_context=context.transport_context,
        source_pack_content_hash=context.source_pack_content_hash,
        substrate_input_content_hash=context.substrate_input_content_hash,
        source_profile=context.source_profile,
    )
    artifact_store = FileSystemCAS(
        tmp_path / "cycle-context-foreign-job-cas",
        ownership_enforced=True,
        ownership_requires_scope=True,
    )

    class ChangingCurrentJobOwner:
        def __init__(self) -> None:
            self.calls = 0

        def current_execution_job_record(self) -> SimpleNamespace:
            self.calls += 1
            job_id = "job-cycle-context-owner" if self.calls == 1 else "job-foreign"
            run_id = "run-cycle-context-owner" if self.calls == 1 else "run-foreign"
            return SimpleNamespace(job_id=job_id, run_id=run_id)

    job_owner = ChangingCurrentJobOwner()
    context_owner = CycleSubstrateContextArtifactOwner(
        store=artifact_store,
        control_store=job_owner,
    )
    controller = GenerationCycleController(
        artifact_store=artifact_store,
        cycle_substrate_context=context,
        candidate_cycle_context_artifact_owner=context_owner,
        authority_scope="contract_testing",
    )
    revised = problem.model_copy(
        update={
            "runtime_hints": {
                **problem.runtime_hints,
                "generation_cycle_grammar": ("seed", "owned_axis"),
                "generation_cycle_revision": {"revision_strategy": "counterexample"},
            }
        }
    )
    tenant_id = "tenant-cycle-context-owner"
    cell_id = "cell-cycle-context-owner"
    access_scope = AccessScope.for_service(
        tenant_id=tenant_id,
        cell_id=cell_id,
        spiffe_id="spiffe://tests/policyos/generation-cycle-context-owner",
    )
    token = set_current_access_scope(access_scope)
    try:
        with (
            tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id),
            pytest.raises(
                GenerationCycleError,
                match="generation_cycle_context_rebind_verified_scope_missing",
            ),
        ):
            controller._rebind_cycle_substrate_context_for_revision(problem, revised)
    finally:
        reset_current_access_scope(token)

    assert job_owner.calls == 0
    assert controller._candidate_cycle_context_job_ref is None


def test_cycle_context_job_ref_binds_source_profile_free_n7_context() -> None:
    """N7 owner contexts receive the same per-cycle ref binding as V5 contexts."""

    _problem_value, context, _candidate = _canonical_strict_world_case()
    assert context.source_profile is None
    context_ref = ArtifactRef.model_validate(
        {
            "artifact_id": "sha256:" + "1" * 64,
            "kind": "runtime.quality.cycle_substrate_context_job",
            "media_type": "application/json",
        }
    )
    controller = GenerationCycleController(cycle_substrate_context=context)
    controller._candidate_cycle_context_job_ref = context_ref

    observation = SimulationPortObservation(
        candidate_id="candidate_n7_reentry",
        status="simulation_pending_n5",
    )

    bound = controller._bind_cycle_context_job_ref_to_simulation(observation)

    assert bound.cycle_substrate_context_job_ref == context_ref
    history_payload = {
        "cycles": [
            {"simulation": {"cycle_substrate_context_job_ref": context_ref.model_dump(mode="json")}}
        ]
    }
    assert (
        "cycle_substrate_context_job_ref"
        not in (
            generation_cycle_module._generation_cycle_v5_wire_projection(history_payload)["cycles"][
                0
            ]["simulation"]
        )
    )
    assert (
        "cycle_substrate_context_job_ref"
        not in (
            generation_cycle_module._generation_cycle_v6_wire_projection(history_payload)["cycles"][
                0
            ]["simulation"]
        )
    )
    with pytest.raises(ValueError, match="generation_cycle_context_job_ref_handoff_mismatch"):
        SimulationPortObservation.model_validate(
            {
                **observation.model_dump(mode="python"),
                "cycle_substrate_context_job_ref": context_ref,
                "generic_context_job_ref": ArtifactRef.model_validate(
                    {
                        "artifact_id": "sha256:" + "2" * 64,
                        "kind": "runtime.quality.cycle_substrate_context_job",
                        "media_type": "application/json",
                    }
                ),
            }
        )


def test_no_retry_without_new_grammar_blocks_same_candidate_retry() -> None:
    with pytest.raises(GenerationCycleError, match="no_retry_without_new_grammar"):
        enforce_no_retry_without_new_grammar(
            previous_candidate_ref="candidate_cycle_1",
            next_candidate_ref="candidate_cycle_1",
            previous_grammar_elements=("seed",),
            next_grammar_elements=("seed",),
            introduced_grammar_elements=(),
            design_problem=_problem(),
        )


def test_no_retry_without_new_grammar_rejects_laundered_revision_claim() -> None:
    with pytest.raises(GenerationCycleError, match="new_grammar_elements_not_introduced"):
        enforce_no_retry_without_new_grammar(
            previous_candidate_ref="candidate_cycle_1",
            next_candidate_ref="candidate_cycle_2",
            previous_grammar_elements=("seed",),
            next_grammar_elements=("seed",),
            introduced_grammar_elements=("fabricated_new_axis",),
            design_problem=_problem(),
        )


def test_no_retry_without_new_grammar_rejects_fabricated_owned_by_caller_only() -> None:
    with pytest.raises(GenerationCycleError, match="new_grammar_element_not_owned"):
        enforce_no_retry_without_new_grammar(
            previous_candidate_ref="candidate_a",
            next_candidate_ref="candidate_b",
            previous_grammar_elements=("seed",),
            next_grammar_elements=("seed", "fabricated:not_from_s2_owner"),
            introduced_grammar_elements=("fabricated:not_from_s2_owner",),
            design_problem=_problem(),
        )

    with pytest.raises(GenerationCycleError, match="new_grammar_owner_missing"):
        enforce_no_retry_without_new_grammar(
            previous_candidate_ref="candidate_a",
            next_candidate_ref="candidate_b",
            previous_grammar_elements=("seed",),
            next_grammar_elements=("seed", "fabricated:not_from_s2_owner"),
            introduced_grammar_elements=("fabricated:not_from_s2_owner",),
        )


@pytest.mark.asyncio
async def test_controller_refuses_live_retry_without_new_grammar() -> None:
    controller = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_AlwaysLowGrounding(),
        value_port=PendingN8ValuePort(),
        revision_policy=_NoNewGrammarRevision(),
    )

    run = await controller.run(
        _problem(),
        budget_state=_budget(),
        min_cycles=2,
        max_cycles=3,
    )

    assert run.terminal_status == "blocked"
    assert run.blocked_reason == "no_retry_without_new_grammar"
    assert run.cycles[0].voi_decision.next_action == "advance"
    assert run.cycles[0].voi_decision.reason == "voi_scheduler_advanced"
    assert run.cycles[0].refinement_decision.decision == "block_candidate"
    assert run.cycles[0].refinement_decision.reason == "no_retry_without_new_grammar"
    assert run.cycles[0].search_iteration.status == "blocked_no_retry"
    guard_issues = generation_cycle_module._validate_generation_cycle_run(
        run, require_currentness=False
    )
    assert "generation_cycle_block_cause_not_reconciled" not in {
        issue.get("code") for issue in guard_issues
    }
    terminal = generation_cycle_terminal_state(run)
    assert terminal.kind.value == "recursive_blocked"
    assert terminal.blocking_obligations == ["no_retry_without_new_grammar"]


@pytest.mark.parametrize(
    ("block_path", "expected_reason", "max_cycles"),
    [
        ("retry_guard", "no_retry_without_new_grammar", 3),
        (
            "cycle_safety_cap",
            "voi_safety_cap_reached_without_scheduler_stop",
            1,
        ),
    ],
)
@pytest.mark.asyncio
async def test_guard_or_safety_cap_block_skips_n9_for_current_valid_candidate(
    block_path: str,
    expected_reason: str,
    max_cycles: int,
) -> None:
    class _PromotionSpyController(GenerationCycleController):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.promotion_calls = 0

        def decide_next_action(self, **kwargs: Any) -> Any:
            decision = super().decide_next_action(**kwargs)
            # Isolate the guard/cap boundary with the same candidate-bearing action.
            return decision.model_copy(
                update={"next_action": "advance", "reason": "voi_scheduler_advanced"}
            )

        def _promote_completed_generation(self, **kwargs: Any) -> Any:
            self.promotion_calls += 1
            return generation_cycle_module.PromotionPortObservation(
                status="not_promoted", reason="scratch_promotion_spy"
            )

    controller = _PromotionSpyController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_CurrentValidRepairGrounding(),
        value_port=PendingN8ValuePort(),
        revision_policy=(_NoNewGrammarRevision() if block_path == "retry_guard" else None),
    )
    run = await controller.run(
        _problem(f"blocked_valid_candidate_{block_path}"),
        budget_state=_budget(),
        max_cycles=max_cycles,
    )

    assert run.terminal_status == "blocked"
    assert run.blocked_reason == expected_reason
    assert len(run.cycles) == 1
    assert run.cycles[0].grounding.current_valid is True
    assert run.cycles[0].voi_decision.next_action == "advance"
    assert run.cycles[0].voi_decision.reason == "voi_scheduler_advanced"
    assert controller.promotion_calls == 0
    assert run.promotion_port.status == "not_promoted"
    assert run.promotion_port.reason == (f"generation_cycle_blocked_before_n9:{expected_reason}")
    issues = generation_cycle_module._validate_generation_cycle_run(run, require_currentness=False)
    assert "blocked_generation_cycle_n9_admission_mismatch" not in {
        issue.get("code") for issue in issues
    }

    forged_promotion = run.model_copy(
        update={
            "promotion_port": generation_cycle_module.PromotionPortObservation(
                status="certified_current_valid",
                certified_candidate_ids=(run.cycles[0].selected_candidate_ref,),
                receipts=({"marker": "retained_without_n9_owner"},),
            )
        }
    )
    forged_issues = generation_cycle_module._validate_generation_cycle_run(
        forged_promotion, require_currentness=False
    )
    assert "blocked_generation_cycle_n9_admission_mismatch" in {
        issue.get("code") for issue in forged_issues
    }


@pytest.mark.asyncio
async def test_uuid_and_timestamp_only_revision_is_blocked_as_no_progress() -> None:
    """Fresh technical identifiers do not launder an unchanged research basis."""

    class _IdentifierOnlyRevision:
        def __call__(self, **kwargs: Any) -> Any:
            prior_cycle = kwargs["prior_cycle"]
            problem = kwargs["problem"]
            default = kwargs["default_revision"]
            revised_problem = problem.model_copy(
                update={
                    "runtime_hints": {
                        **problem.runtime_hints,
                        "research_attempt_uuid": uuid4().hex,
                        "research_attempt_at": "2026-09-21T00:00:00Z",
                    }
                }
            )
            return default.model_copy(
                update={
                    "next_candidate_ref": f"candidate://technical-retry/{uuid4().hex}",
                    "new_grammar_elements": (),
                    "next_grammar_elements": prior_cycle.revision_request.previous_grammar_elements,
                    "revised_problem": revised_problem,
                }
            )

    run = await GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_AlwaysLowGrounding(),
        value_port=PendingN8ValuePort(),
        revision_policy=_IdentifierOnlyRevision(),
    ).run(
        _problem("technical_identifier_retry"),
        budget_state=_budget(),
        min_cycles=2,
        max_cycles=3,
    )

    assert run.terminal_status == "blocked"
    assert run.blocked_reason == "no_retry_without_new_grammar"
    assert len(run.cycles) == 1


@pytest.mark.asyncio
async def test_revision_changes_when_prior_terminal_changes() -> None:
    search_controller = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_AlwaysLowGrounding(),
        value_port=PendingN8ValuePort(),
    )
    acquisition_controller = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_AcquisitionGrounding(),
        value_port=PendingN8ValuePort(),
    )

    search_run = await search_controller.run(_problem(), budget_state=_budget(), max_cycles=1)
    acquisition_run = await acquisition_controller.run(
        _problem(), budget_state=_budget(), max_cycles=1
    )

    assert search_run.cycles[0].terminal_kind == "search_ceiling_repair_required"
    assert acquisition_run.cycles[0].terminal_kind == "acquisition_required"
    assert search_run.cycles[0].revision_request.revision_strategy == "adversarial_validate"
    assert acquisition_run.cycles[0].revision_request.revision_strategy == "acquire_or_elicit"
    assert (
        search_run.cycles[0].revision_request.revision_strategy
        != acquisition_run.cycles[0].revision_request.revision_strategy
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route_marker", [None, "route-marker", ["not", "a", "route"]])
async def test_production_n7_route_less_claim_cannot_reenter_n5(
    route_marker, monkeypatch, tmp_path: Path
) -> None:
    """Route-less growth markers cannot replace native admission evidence."""

    data_spec = _n7_data_requirement_spec()
    problem = _problem().model_copy(
        update={
            "runtime_hints": {
                "n7_data_requirement_specs": (data_spec,),
                "n7_world_snapshot": AcquisitionWorldSnapshot(
                    world_ref="world://before/n6-n7-nonroute",
                    known_slots=("owner_panel_missing",),
                    dependency_index={"owner_panel_missing": ("candidate_cycle_1",)},
                    design_revalidation_stages={
                        "candidate_cycle_1": (
                            "identification",
                            "calibration",
                            "value_set",
                            "grounding",
                        )
                    },
                    substrate_registry=_n7_substrate_registry().model_dump(mode="json"),
                ),
                "n7_useful_design_rate_before": 0.0,
            }
        }
    )
    atom = _canonical_n7_test_atom(
        problem,
        candidate_id="candidate_cycle_1",
        target_world_slot="owner_panel_missing",
    )
    payload = _n7_owner_payload(
        acquired_family="owner_panel_missing",
        source_id="fabric.owner_panel_missing",
        candidate_id="candidate_cycle_1",
        candidate_content_hash=atom.content_hash,
        target_world_slots=atom.target_world_slots,
    )
    payload["acq01_route"] = route_marker
    artifact = AcquisitionOwnerArtifact.from_payload(
        owner_component="fabric.ingestion",
        requirement_ref=data_spec.requirement_id,
        artifact_ref="fabric://recorded/owner-panel-missing/nonroute",
        payload=payload,
        cost_usd=2.0,
        quality={"capture": "real_owner_recording"},
        rights={"license": "recorded-open"},
        binding_refs=("candidate_cycle_1",),
        journal_ref="journal://n7/owner-panel-missing/nonroute",
        capture_provenance=AcquisitionCaptureProvenance.from_owner_response(
            owner_component="fabric.ingestion",
            owner_endpoint="fabric.ingestion.acquire",
            owner_request={"requirement_ref": data_spec.requirement_id},
            owner_response=payload,
            captured_at=datetime(2026, 7, 5, tzinfo=UTC),
            capture_mode="local_substrate_owner",
        ),
    )
    assert artifact.payload["acq01_route"] == route_marker
    assert artifact.payload["acquired_substrate_registrations"]

    emitted_local_receipts = []
    original_acquisition = generation_cycle_module.run_acquisition_closed_loop

    def capture_local_receipt(*args, **kwargs):
        receipt = original_acquisition(*args, **kwargs)
        emitted_local_receipts.append(receipt)
        return receipt

    n5_calls = 0
    original_joint_value_node = GenerationCycleController._joint_value_node

    def count_joint_value_node(self, state):
        nonlocal n5_calls
        if self._authority_scope == "production":
            n5_calls += 1
        return original_joint_value_node(self, state)

    monkeypatch.setattr(
        generation_cycle_module, "run_acquisition_closed_loop", capture_local_receipt
    )
    monkeypatch.setattr(GenerationCycleController, "_joint_value_node", count_joint_value_node)
    controller = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(first_atom=atom),
        grounding_port=_AcquisitionGrounding(),
        value_port=PendingN8ValuePort(),
        acquisition_owner_gateway=RecordedAcquisitionOwnerGateway(
            artifacts_by_requirement={data_spec.requirement_id: artifact}
        ),
        repo_root=Path(__file__).resolve().parents[4],
        authority_scope="production",
        measurement_root_execution_binding=measurement_execution_binding(tmp_path),
    )

    run = await controller.run(problem, budget_state=_budget(), max_cycles=1)

    cycle = run.cycles[0]
    assert emitted_local_receipts == []
    assert n5_calls == 1  # initial N5 only; the unadmitted local WMR is never consumed
    assert cycle.acquisition_receipt is None
    assert cycle.acquisition_routing_report is None
    assert cycle.acquisition_cost_basis_record is None
    assert cycle.terminal_kind == "acquisition_required"
    assert cycle.voi_decision.next_action == "escalate"
    assert cycle.search_iteration.status == "acquisition_required"
    assert cycle.counterexample.diagnostic.code == (
        "n6.acquisition.n7_compiler_report_persistence_unavailable"
    )


@pytest.mark.asyncio
async def test_default_production_n7_without_runtime_store_keeps_typed_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing owner storage limits N7 while preserving the candidate."""

    data_spec = _n7_data_requirement_spec()
    problem = _problem("production_n7_without_runtime_store").model_copy(
        update={
            "runtime_hints": {
                "n7_data_requirement_specs": (data_spec,),
                "n7_world_snapshot": AcquisitionWorldSnapshot(
                    world_ref="world://production-n7-without-runtime-store",
                    known_slots=("owner_panel_missing",),
                    dependency_index={"owner_panel_missing": ("candidate_cycle_1",)},
                    design_revalidation_stages={
                        "candidate_cycle_1": (
                            "identification",
                            "calibration",
                            "value_set",
                            "grounding",
                        )
                    },
                    substrate_registry=_n7_substrate_registry().model_dump(mode="json"),
                ),
                "n7_useful_design_rate_before": 0.0,
            }
        }
    )
    atom = _canonical_n7_test_atom(
        problem,
        candidate_id="candidate_cycle_1",
        target_world_slot="owner_panel_missing",
    )
    acquisition_calls = 0
    original_acquisition = generation_cycle_module.run_acquisition_closed_loop

    def count_acquisition(*args, **kwargs):
        nonlocal acquisition_calls
        acquisition_calls += 1
        return original_acquisition(*args, **kwargs)

    monkeypatch.setattr(
        generation_cycle_module,
        "run_acquisition_closed_loop",
        count_acquisition,
    )
    controller = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(first_atom=atom),
        grounding_port=_AcquisitionGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=tmp_path,
        authority_scope="production",
        measurement_root_execution_binding=measurement_execution_binding(tmp_path),
    )

    assert controller._n7_owner_gateway(problem) is None
    run = await controller.run(problem, budget_state=_budget(), max_cycles=1)

    cycle = run.cycles[0]
    assert acquisition_calls == 0
    assert cycle.terminal_kind == "acquisition_required"
    assert cycle.candidate_ids
    # Compilation must be preserved before the gateway may run.
    assert controller._n7_runtime_artifact_store() is None
    assert cycle.acquisition_routing_report is None
    assert cycle.acquisition_receipt is None
    assert cycle.counterexample.diagnostic.code == (
        "n6.acquisition.n7_compiler_report_persistence_unavailable"
    )
    assert run.candidate_summaries
    assert run.schema_version == generation_cycle_module.GENERATION_CYCLE_SCHEMA_VERSION
    assert run.source_custody_limitation is not None
    assert run.source_custody_limitation.status == "not_established"
    assert run.source_custody_limitation.reason_code == "source_store_unavailable"
    assert run.source_handoff_refs == ()
    assert run.source_preservation_receipt is None
    serialized = run.model_dump(mode="json")
    assert serialized["schema_version"] == run.schema_version
    assert serialized["source_custody_limitation"] == {
        "schema_version": "policyos.runtime.generation_source_custody_limitation.v1",
        "status": "not_established",
        "reason_code": "source_store_unavailable",
    }
    replayed = GenerationCycleRun.model_validate(serialized)
    assert replayed.model_dump(mode="json") == serialized
    assert validate_generation_cycle_run_history(serialized) == ()
    original_currentness = generation_cycle_module.observe_n6_deployment_currentness(
        recorded_identity_status=None, recorded_deployment_identity=None
    )
    assert original_currentness.status == "not_established"
    assert original_currentness.loaded_identity_status == run.deployment_identity_status
    assert original_currentness.loaded_deployment_identity == run.deployment_identity
    if run.deployment_identity_status != "established":
        assert generation_cycle_module.currentness_for_generation_cycle_run(run).reason_code == (
            "historical_deployment_identity_not_recorded"
        )
    assert original_currentness.reason_code == (
        "n6_census_issuer_not_appointed"
        if run.deployment_identity_status == "established"
        else "loaded_deployment_identity_not_established"
    )
    passing_source_root = tmp_path / "passing-source-census"
    passing_source = passing_source_root / "src/polisyos/minimal.py"
    passing_source.parent.mkdir(parents=True)
    passing_source.write_text("def candidate_source():\n    return None\n", encoding="utf-8")
    passing_strangle = StrangleReceipt.recompute(passing_source_root)
    assert passing_strangle.status == "strangled"
    matching_identity = "policy-engine-deployment:sha256:" + "a" * 64
    current_observation = generation_cycle_module.N6DeploymentCurrentnessObservation(
        status="current",
        census_verdict="PASS",
        recorded_identity_status="established",
        recorded_deployment_identity=matching_identity,
        loaded_identity_status="established",
        loaded_deployment_identity=matching_identity,
        reason_code="n6_currentness_established",
        unresolved_by_construction=(),
    )
    monkeypatch.setattr(
        generation_cycle_module,
        "observe_n6_deployment_currentness",
        lambda **_kwargs: current_observation,
    )
    identity_current_limited = run.model_copy(
        update={
            "strangle_receipt": passing_strangle,
            "deployment_identity_status": "established",
            "deployment_identity": matching_identity,
            "deployment_identity_reason": None,
        }
    )
    assert (
        generation_cycle_module.currentness_for_generation_cycle_run(
            identity_current_limited
        ).status
        == "current"
    )
    strict_issue_codes = {
        issue["code"]
        for issue in generation_cycle_module.validate_generation_cycle_run(identity_current_limited)
    }
    assert "generation_cycle_source_custody_not_established" in strict_issue_codes
    if run.terminal_status == "blocked":
        assert generation_cycle_module.eligible_n9_source_for_run(identity_current_limited) is None
    else:
        candidate_source = generation_cycle_module.eligible_n9_source_for_run(
            identity_current_limited
        )
        assert candidate_source is not None
        assert candidate_source.run is identity_current_limited
        assert candidate_source.promotion_port.receipts == ()
    blocked_limited = identity_current_limited.model_copy(update={"terminal_status": "blocked"})
    assert generation_cycle_module.eligible_n9_source_for_run(blocked_limited) is None
    assert controller._source_repository is None
    assert controller._source_issues == ["source_store_unavailable"]
    assert run.strangle_receipt.status == "not_established"
    assert run.promotion_port.status == "not_promoted"
    assert run.promotion_port.reason == (
        f"generation_cycle_n6_census_not_established:{original_currentness.reason_code}"
    )
    assert not (tmp_path / ".n7-live-cas").exists()
    assert not (tmp_path / ".polisyos" / "runtime" / "generation_source").exists()


@pytest.mark.asyncio
async def test_production_candidate_without_n7_receipt_is_not_refused() -> None:
    """The admission boundary limits world growth, not ordinary candidate work."""

    controller = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_StableShadowGrounding(),
        value_port=_ReadyValuePort(),
        authority_scope="production",
    )

    run = await controller.run(
        _problem("production_candidate_control"),
        budget_state=_budget(),
        max_cycles=1,
    )

    assert run.cycles
    assert run.cycles[0].candidate_ids
    assert run.terminal_status != "blocked"
    assert run.cycles[0].terminal_kind == "frontier_stable"
    assert run.cycles[0].counterexample.diagnostic.code != (
        "n6.acquisition.n7_native_admission_not_established"
    )
    assert run.source_custody_limitation is not None
    assert run.source_custody_limitation.reason_code == "source_store_unavailable"
    assert "generation_cycle_source_custody_not_established" in {
        issue["code"] for issue in validate_generation_cycle_run(run)
    }
    candidate_source = generation_cycle_module.eligible_n9_source_for_run(run)
    assert candidate_source is not None
    assert candidate_source.run is run
    assert candidate_source.promotion_port.status == "not_promoted"
    assert candidate_source.promotion_port.receipts == ()

    forged_port = run.promotion_port.model_copy(
        update={"receipts": ({"candidate_id": "forged_n9"},)}
    )
    forged_run = run.model_copy(update={"promotion_port": forged_port})
    with pytest.raises(GenerationCycleError) as refused:
        generation_cycle_module.eligible_n9_source_for_run(forged_run)
    assert refused.value.code == "generation_cycle_n9_promotion_receipt_invalid"

    # The semantic validator also refuses a receipt, independently of parsing.
    issue_code = "source_limited_generation_cycle_claims_n9_authority"
    assert issue_code in {
        issue["code"]
        for issue in generation_cycle_module.validate_generation_cycle_candidate_run(forged_run)
    }

    # A fully typed claim about this exact candidate reaches semantic validation.
    claimed_port = PromotionPortObservation(
        status="certified_current_valid",
        certified_candidate_ids=(run.cycles[0].candidate_ids[0],),
    )
    claimed_run = run.model_copy(update={"promotion_port": claimed_port})
    with pytest.raises(GenerationCycleError, match=issue_code) as mismatch:
        generation_cycle_module.eligible_n9_source_for_run(claimed_run)
    assert mismatch.value.code == "generation_cycle_run_invalid_before_n9"


def _assert_n7_reentered_in_candidate_band(
    *,
    run: GenerationCycleRun,
    controller: GenerationCycleController,
    original_atom: InterventionAtomBinding,
    simulation_calls: list[dict[str, Any]],
    value_port: _N7ReentryPendingValuePort,
    require_disjoint_source_and_target: bool = False,
) -> None:
    """Prove same-cycle dependent work runs while N7 supplies no CGF authority."""

    assert len(run.cycles) == 1
    cycle = run.cycles[0]
    assert cycle.acquisition_receipt is not None
    receipt = cycle.acquisition_receipt
    assert receipt["source_cycle_index"] == cycle.cycle_index
    assert receipt["reentry_cycle_index"] == cycle.cycle_index
    assert receipt["status"] == "completed_no_results"
    assert receipt["real_grounding_result_count"] == 0
    assert receipt["no_result_costed_gap"] is True
    assert receipt["useful_design_rate_after"] == receipt["useful_design_rate_before"]
    write_outcomes = receipt["world_write_outcomes"]
    assert len(write_outcomes) == 1
    assert write_outcomes[0]["status"] == "written"
    assert write_outcomes[0]["world_ref_after"] == receipt["grown_world_after_ref"]

    # These behavioral signals must turn red if code keeps the receipt's
    # same-cycle re-entry markers but skips the dependent N5 callback.
    assert len(simulation_calls) == 2, {
        "terminal_status": run.terminal_status,
        "blocked_reason": run.blocked_reason,
        "cycle_terminal_kind": cycle.terminal_kind,
        "diagnostic": cycle.counterexample.diagnostic.model_dump(mode="json"),
        "grounding_rederivations": receipt.get("grounding_rederivations"),
        "affected_region": receipt.get("affected_region"),
    }
    initial, reentered = simulation_calls
    assert initial["candidate_id"] == reentered["candidate_id"] == cycle.selected_candidate_ref
    assert initial["cycle_index"] == reentered["cycle_index"] == cycle.cycle_index
    assert initial["candidate_content_hash"] == original_atom.content_hash
    assert initial["world_model_record_ref"] == original_atom.world_model_record_ref
    assert reentered["target_world_slots"] == tuple(original_atom.target_world_slots)
    context = controller._cycle_substrate_context
    assert context is not None
    assert reentered["world_model_record_ref"] == context.world_model_record.world_model_record_id
    # The grown-world receipt names the registry; the N5 candidate binds the
    # separately built owner WMR, not the registry's s0 identifier.
    assert reentered["world_model_record_ref"] != receipt["grown_world_after_ref"]
    assert reentered["candidate_content_hash"] != initial["candidate_content_hash"]
    assert cycle.selected_candidate_content_hash == reentered["candidate_content_hash"]
    assert cycle.simulation.status == "simulation_pending_n5"

    rows = [
        row
        for row in receipt["grounding_rederivations"]
        if row["design_id"] == cycle.selected_candidate_ref
    ]
    assert len(rows) == 1
    assert rows[0]["status"] == "grounding_unavailable"
    assert rows[0]["issue_codes"] == ["generation_result_problem_scope_unestablished"]
    assert cycle.grounding.status == "grounding_unavailable"
    assert cycle.grounding.grounding_source == "grounding_unavailable"
    assert cycle.grounding.grounding_disposition is None
    assert cycle.grounding.cgf_certificate_refs == ()
    assert cycle.grounding.evidence_refs == ()
    assert cycle.terminal_kind == "a_spec_gap"
    assert run.terminal_status == "completed"
    assert run.blocked_reason is None

    if require_disjoint_source_and_target:
        source_slots = set(receipt["affected_region"]["source_slots"])
        target_slots = set(reentered["target_world_slots"])
        assert source_slots
        assert target_slots
        assert source_slots.isdisjoint(target_slots)

    # N8 was called for the same same-cycle re-entry and kept pending. Neither
    # pending result is an N5 simulation or N8 value authority receipt.
    assert len(value_port.calls) == 2
    assert value_port.calls[-1] == {
        "candidate_id": cycle.selected_candidate_ref,
        "simulation_status": "simulation_pending_n5",
        "cycle_index": cycle.cycle_index,
    }
    assert cycle.value_port.status == "value_pending_n8"
    assert run.promotion_port.status != "certified_current_valid"
    assert run.promotion_port.receipts == ()


async def _exercise_n7_selected_source_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_semantic_enabled: bool,
    request: pytest.FixtureRequest,
) -> None:
    from polisyos.core.artifacts.store import FileSystemCAS
    from tests._helpers.world_model_record import _substrate_registry

    del request

    monkeypatch.setattr(
        generation_cycle_module, "_N7_SOURCE_SEMANTIC_EMISSION_ENABLED", source_semantic_enabled
    )
    if source_semantic_enabled:
        monkeypatch.setitem(
            acquisition_planner_module._ACQUISITION_GAP_BASIS,
            "metric.test",
            {
                "basis_ref": "fixture-only:n7-inline-metric-test-cost:v1",
                "collection_mode": "Fixture-only acquisition costing input",
                "expert_hours": 1,
                "calendar_days": 1,
            },
        )

    class _ObserveActionsController(GenerationCycleController):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.action_decisions: list[Any] = []

        def decide_next_action(self, **kwargs: Any) -> Any:
            decision = super().decide_next_action(**kwargs)
            self.action_decisions.append(decision)
            return decision

    problem = _problem().model_copy(
        update={
            "runtime_hints": {
                "n7_world_snapshot": AcquisitionWorldSnapshot(
                    world_ref="world://before/n6-n7",
                    known_slots=("metric.test",),
                    dependency_index={"metric.test": ("candidate_cycle_1",)},
                    design_revalidation_stages={
                        "candidate_cycle_1": (
                            "identification",
                            "calibration",
                            "value_set",
                            "grounding",
                        )
                    },
                    substrate_registry=_substrate_registry().model_dump(mode="json"),
                ),
                "n7_useful_design_rate_before": 0.0,
            }
        }
    )
    atom = _canonical_n7_test_atom(
        problem,
        candidate_id="candidate_cycle_1",
        target_world_slot="policy_outcome_slot",
    )
    requirement_gap = l1_variable_availability_requirement_gap(
        candidate_id="candidate_cycle_1",
        candidate_content_hash=atom.content_hash,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        availability=L1VariableAvailability(
            variable_id="metric.test",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref=("repo://production_data/dataset_catalog.duckdb#variable/metric.test"),
        ),
        authority_level=problem.authority_profile.requested_authority_level,
    )
    compiler_basis = GenerationCycleController()._n7_data_requirement_basis_with_report(
        problem,
        acquisition_request={"required_data_families": ("metric.test",)},
    )
    from polisyos.runtime.quality.acquisition_planner import requirement_gaps_from_compiled_specs

    compiled_gaps = requirement_gaps_from_compiled_specs(
        data_requirement_specs=compiler_basis.specs,
        capability_requirement_resolutions=compiler_basis.capability_resolutions,
    )
    matching_specs = tuple(
        spec for spec in compiler_basis.specs if spec.required_data_families == ("metric.test",)
    )
    assert len(matching_specs) == 1
    selected_spec = matching_specs[0]
    matching_compiler_gaps = tuple(
        gap for gap in compiled_gaps if gap.compiled_requirement_ref == selected_spec.requirement_id
    )
    assert len(matching_compiler_gaps) == 1
    compiled_gap = matching_compiler_gaps[0]
    assert compiled_gap.missing_requirement_fields == (
        "required_data_family:metric.test",
        *(f"mandatory_facet:{facet}" for facet in selected_spec.mandatory_facets),
    )
    # This recorded registry-only fixture has no measurement-root or WMR
    # route; the later reentry refusal remains an explicit separate outcome.
    store = FileSystemCAS(tmp_path / ".tmp/n6-generation-source-cas")
    payload = _n7_owner_payload(
        acquired_family="metric.test",
        source_id="fixture.metric.test",
        candidate_id="candidate_cycle_1",
        candidate_content_hash=atom.content_hash,
        target_world_slots=atom.target_world_slots,
    )
    artifact = AcquisitionOwnerArtifact.from_payload(
        owner_component="fabric.ingestion",
        requirement_ref=compiled_gap.compiled_requirement_ref,
        artifact_ref="fabric://recorded/fixture-metric",
        payload=payload,
        cost_usd=2.0,
        quality={"capture": "recorded_fixture"},
        rights={"license": "fixture-only"},
        binding_refs=("candidate_cycle_1",),
        journal_ref="journal://n7/fixture-metric",
        capture_provenance=AcquisitionCaptureProvenance.from_owner_response(
            owner_component="fabric.ingestion",
            owner_endpoint="fabric.ingestion.acquire",
            owner_request={"requirement_ref": compiled_gap.compiled_requirement_ref},
            owner_response=payload,
            captured_at=datetime(2026, 7, 5, tzinfo=UTC),
            capture_mode="local_substrate_owner",
        ),
    )
    route = SimpleNamespace(
        store=store,
        execution_scope_binding=measurement_execution_binding(tmp_path),
    )
    assert artifact.requirement_ref == compiled_gap.compiled_requirement_ref
    assert route.store is store
    simulation_probe = _N7ReentrySimulationPort()

    class _TypedGapThenPendingValuePort(_N7ReentryPendingValuePort):
        def __call__(self, **kwargs: Any) -> ValuePortObservation:
            if self.calls:
                return super().__call__(**kwargs)
            candidate = kwargs["candidate"]
            call = {
                "candidate_id": str(candidate.candidate_id),
                "simulation_status": kwargs["simulation"].status,
                "cycle_index": kwargs["cycle_index"],
            }
            self.calls.append(call)
            return ValuePortObservation(
                status="value_blocked",
                candidate_id=call["candidate_id"],
                authority_blockers=("acquire_data:value_panel_data_missing",),
                reason="Current owner tax-receipt observations are missing.",
                decision_grade="blocked",
                acquisition_requirement=requirement_gap,
            )

    persistence_order: list[str] = []
    persist_report = acquisition_planner_module.persist_acquisition_planner_report
    load_report = acquisition_planner_module.load_acquisition_planner_report

    def persist_and_record(*args: Any, **kwargs: Any) -> Any:
        ref = persist_report(*args, **kwargs)
        persistence_order.append("persist")
        return ref

    def load_and_record(*args: Any, **kwargs: Any) -> Any:
        report = load_report(*args, **kwargs)
        persistence_order.append("readback")
        return report

    monkeypatch.setattr(
        acquisition_planner_module,
        "persist_acquisition_planner_report",
        persist_and_record,
    )
    monkeypatch.setattr(
        acquisition_planner_module,
        "load_acquisition_planner_report",
        load_and_record,
    )

    recorded_acquire = RecordedAcquisitionOwnerGateway.acquire

    def acquire_and_record(self: RecordedAcquisitionOwnerGateway, **kwargs: Any):
        persistence_order.append("owner")
        return recorded_acquire(self, **kwargs)

    monkeypatch.setattr(RecordedAcquisitionOwnerGateway, "acquire", acquire_and_record)
    value_probe = _TypedGapThenPendingValuePort()
    owner_gateway = RecordedAcquisitionOwnerGateway(
        artifacts_by_requirement={compiled_gap.compiled_requirement_ref: artifact}
    )
    controller = _ObserveActionsController(
        generation_port=_CounterexampleAwareGenerator(first_atom=atom),
        grounding_port=_AcquisitionGrounding(),
        simulation_port=simulation_probe,
        value_port=value_probe,
        acquisition_owner_gateway=owner_gateway,
        authority_scope="contract_testing",
        measurement_root_execution_binding=route.execution_scope_binding,
        artifact_store=route.store,
        repo_root=tmp_path,
    )

    run = await controller.run(problem, budget_state=_budget(), max_cycles=1)

    assert run.cycles[0].acquisition_receipt is not None, (
        run.cycles[0].counterexample.diagnostic.model_dump(mode="json"),
        persistence_order,
    )
    receipt = run.cycles[0].acquisition_receipt
    assert "requirement_gap" in receipt["acquisition_request"]
    assert receipt["planner_report_ref"]
    assert persistence_order[0:3] == ["persist", "readback", "readback"]
    assert persistence_order.index("persist") < persistence_order.index("owner")
    assert persistence_order.index("owner") > persistence_order.index("readback")
    if not source_semantic_enabled:
        assert "n7_source_join_rule" not in receipt["acquisition_request"]
        assert receipt["owner_artifacts"]
        assert run.cycles[0].acquisition_cost_basis_record is None
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionReceipt,
        load_acquisition_planner_report,
        validate_acquisition_receipt,
    )

    receipt_model = AcquisitionReceipt.model_validate(receipt)
    assert receipt_model.planner_report_ref is not None
    assert controller._source_repository is not None
    persisted_report = load_acquisition_planner_report(
        controller._source_repository.store,
        receipt_model.planner_report_ref,
    )
    assert persisted_report == receipt_model.planner_report
    receipt_issues = validate_acquisition_receipt(
        receipt_model,
        artifact_store=controller._source_repository.store,
        require_persisted_planner_report=True,
    )
    assert not any(
        issue["code"].startswith("acquisition_planner_report") for issue in receipt_issues
    )
    if source_semantic_enabled:
        from polisyos.core.artifacts import ArtifactRef
        from polisyos.core.artifacts.store import FileSystemCAS
        from polisyos.runtime.quality.acquisition_planner import (
            AcquisitionPlannerBindingError,
            _n7_candidate_source_selection,
            _n7_exact_wire,
            _n7_load_candidate_source,
            _n7_put_candidate_source,
            _N7CandidateCurrentSelection,
            _N7CandidateCycleCheckpoint,
            _N7CandidatePortSource,
            bind_acquisition_planner_report,
            n7_planner_input_content_hash,
            persist_and_verify_acquisition_planner_report,
            plan_requirement_gap_acquisition,
            run_acquisition_closed_loop,
        )

        raw_source_ref = receipt_model.acquisition_request["n7_candidate_source_ref"]
        checkpoint_ref = ArtifactRef.model_validate(raw_source_ref)
        fresh = FileSystemCAS(tmp_path / ".tmp/n6-generation-source-cas")
        checkpoint = _n7_load_candidate_source(
            fresh,
            checkpoint_ref,
            source_type=_N7CandidateCycleCheckpoint,
        )
        assert type(checkpoint) is _N7CandidateCycleCheckpoint
        source = _n7_load_candidate_source(
            fresh,
            checkpoint.source_ref,
            source_type=_N7CandidatePortSource,
        )
        assert type(source) is _N7CandidatePortSource
        assert source.candidate_id == "candidate_cycle_1"
        assert source.source_gap.requirement_gap_id == requirement_gap.requirement_gap_id
        assert (
            source.value_observation["reason"]
            == "Current owner tax-receipt observations are missing."
        )

        # Change a real selected port field while keeping candidate/gap IDs and
        # the final cycle bytes fixed; persist both changed source and checkpoint.
        altered_value = {**source.value_observation, "reason": "different actual source output"}
        altered_source = source.model_copy(update={"value_observation": altered_value})
        altered_port_ref = _n7_put_candidate_source(
            controller._source_repository.store, altered_source
        )
        altered_checkpoint = checkpoint.model_copy(update={"source_ref": altered_port_ref})
        altered_ref = _n7_put_candidate_source(
            controller._source_repository.store, altered_checkpoint
        )
        altered_request = {
            **receipt_model.acquisition_request,
            "n7_candidate_source_ref": altered_ref.model_dump(mode="json"),
        }
        typed_specs = tuple(
            DataRequirementSpec.model_validate(row)
            for row in receipt_model.compiled_requirement_specs
        )
        world = controller._n7_world_snapshot(
            problem,
            cycle=run.cycles[0],
            acquisition_request=altered_request,
            specs=typed_specs,
        )
        from polisyos.runtime.quality.acquisition_planner import RealAcquisitionOwnerGateway

        live_gateway = RealAcquisitionOwnerGateway(
            repo_root=tmp_path,
            artifact_store=controller._source_repository.store,
        )
        live_calls = []
        monkeypatch.setattr(live_gateway, "acquire", lambda **kwargs: live_calls.append(kwargs))
        with pytest.raises(
            AcquisitionPlannerBindingError, match="n7_candidate_recorded_gateway_required"
        ):
            run_acquisition_closed_loop(
                run_id=receipt_model.run_id,
                acquisition_request=receipt_model.acquisition_request,
                data_requirement_specs=typed_specs,
                world_snapshot=world,
                capability_requirement_resolutions=receipt_model.capability_requirement_resolutions,
                design_problem=problem,
                owner_gateway=live_gateway,
                generated_at=receipt_model.generated_at,
                planner_report=receipt_model.planner_report,
                planner_report_ref=receipt_model.planner_report_ref,
                requirement_basis_binding=receipt_model.requirement_basis_binding,
                artifact_store=controller._source_repository.store,
                require_persisted_planner_report=True,
            )
        assert live_calls == []
        assert live_gateway.network_counter.network_calls == 0
        context_hash = n7_planner_input_content_hash(
            run_id=receipt_model.run_id,
            acquisition_request=altered_request,
            compiled_requirement_specs=typed_specs,
            world_snapshot=world,
            capability_requirement_resolutions=receipt_model.capability_requirement_resolutions,
            requirement_basis_binding=receipt_model.requirement_basis_binding,
            design_problem=problem,
            generated_at=receipt_model.generated_at,
        )
        altered_report = bind_acquisition_planner_report(
            receipt_model.planner_report,
            planning_context_hash=context_hash,
        )
        altered_report_ref = persist_and_verify_acquisition_planner_report(
            controller._source_repository.store,
            altered_report,
        )
        dispatch_inputs = {
            "run_id": receipt_model.run_id,
            "acquisition_request": altered_request,
            "data_requirement_specs": typed_specs,
            "world_snapshot": world,
            "capability_requirement_resolutions": receipt_model.capability_requirement_resolutions,
            "design_problem": problem,
            "owner_gateway": owner_gateway,
            "generated_at": receipt_model.generated_at,
            "planner_report": altered_report,
            "planner_report_ref": altered_report_ref,
            "requirement_basis_binding": receipt_model.requirement_basis_binding,
            "artifact_store": controller._source_repository.store,
            "require_persisted_planner_report": True,
        }
        selection = controller._n7_candidate_selections[0]

        # Keep the actual versioned input and candidate selection but replace
        # its planner output with the fully recomputed old compiler-family law.
        # The version selects the joined law even when the old row is otherwise
        # internally valid and its report is genuinely persisted and rebound.
        before_cycle = generation_cycle_module.GenerationCycleRecord.model_validate(
            checkpoint.cycle
        )
        legacy_basis = controller._n7_data_requirement_basis_with_report(
            problem,
            acquisition_request=receipt_model.acquisition_request,
            cycle=before_cycle,
        )
        legacy_report = plan_requirement_gap_acquisition(
            run_id=receipt_model.run_id,
            requirement_gaps=legacy_basis.routed_compiler_gaps,
            generated_at=receipt_model.generated_at,
            requirement_basis_binding=receipt_model.requirement_basis_binding,
        )
        assert receipt_model.planner_report.planning_context_hash is not None
        legacy_report = bind_acquisition_planner_report(
            legacy_report,
            planning_context_hash=receipt_model.planner_report.planning_context_hash,
        )
        legacy_ref = persist_and_verify_acquisition_planner_report(
            controller._source_repository.store,
            legacy_report,
        )
        rejected_cycle = {
            **checkpoint.cycle,
            "acquisition_routing_report": legacy_report.model_dump(mode="json"),
            "acquisition_routing_report_ref": legacy_ref.model_dump(mode="json"),
        }
        with pytest.raises(ValueError, match="acquisition_route_requirement_mismatch"):
            generation_cycle_module.GenerationCycleRecord.model_validate(rejected_cycle)
        original_world = controller._n7_world_snapshot(
            problem,
            cycle=before_cycle,
            acquisition_request=receipt_model.acquisition_request,
            specs=typed_specs,
        )
        legacy_inputs = {
            **dispatch_inputs,
            "acquisition_request": receipt_model.acquisition_request,
            "world_snapshot": original_world,
            "planner_report": legacy_report,
            "planner_report_ref": legacy_ref,
        }
        legacy_owner_calls = persistence_order.count("owner")
        unplanned_inputs = {
            **legacy_inputs,
            "planner_report": None,
            "planner_report_ref": None,
            "require_persisted_planner_report": False,
        }
        with pytest.raises(
            AcquisitionPlannerBindingError, match="n7_candidate_source_not_established"
        ):
            run_acquisition_closed_loop(**unplanned_inputs)
        assert persistence_order.count("owner") == legacy_owner_calls
        with (
            _n7_candidate_source_selection(selection),
            pytest.raises(
                AcquisitionPlannerBindingError, match="n7_candidate_source_not_established"
            ),
        ):
            run_acquisition_closed_loop(**legacy_inputs)
        assert persistence_order.count("owner") == legacy_owner_calls
        real_validate = acquisition_planner_module._n7_validate_candidate_checkpoint
        monkeypatch.setattr(
            acquisition_planner_module,
            "_n7_validate_candidate_checkpoint",
            lambda **_: source.source_gap,
        )
        with _n7_candidate_source_selection(selection):
            assert run_acquisition_closed_loop(**legacy_inputs).owner_artifacts
        assert persistence_order.count("owner") == legacy_owner_calls + 1
        monkeypatch.setattr(
            acquisition_planner_module, "_n7_validate_candidate_checkpoint", real_validate
        )
        with (
            _n7_candidate_source_selection(selection),
            pytest.raises(
                AcquisitionPlannerBindingError, match="n7_candidate_source_not_established"
            ),
        ):
            run_acquisition_closed_loop(**legacy_inputs)
        assert persistence_order.count("owner") == legacy_owner_calls + 1

        def dispatch_with_actual_selection():
            with _n7_candidate_source_selection(selection):
                return run_acquisition_closed_loop(**dispatch_inputs)

        before_owner = persistence_order.count("owner")
        with pytest.raises(
            AcquisitionPlannerBindingError, match="n7_candidate_source_not_established"
        ):
            dispatch_with_actual_selection()
        assert persistence_order.count("owner") == before_owner
        real_validate = acquisition_planner_module._n7_validate_candidate_checkpoint
        monkeypatch.setattr(
            acquisition_planner_module,
            "_n7_validate_candidate_checkpoint",
            lambda **_: source.source_gap,
        )
        false_green = dispatch_with_actual_selection()
        assert false_green.owner_artifacts
        assert persistence_order.count("owner") == before_owner + 1
        monkeypatch.setattr(
            acquisition_planner_module, "_n7_validate_candidate_checkpoint", real_validate
        )
        with pytest.raises(
            AcquisitionPlannerBindingError, match="n7_candidate_source_not_established"
        ):
            dispatch_with_actual_selection()
        assert persistence_order.count("owner") == before_owner + 1
        # Change the persisted port output at the real engine boundary while
        # leaving its actual in-memory output and the resulting cycle intact.
        # The consumer is reached under the actual current selection context.
        real_put = generation_cycle_module._n7_put_candidate_source

        def persist_changed_port(store, emitted):
            if type(emitted) is _N7CandidatePortSource:
                changed_value = {
                    **emitted.value_observation,
                    "reason": "changed selected port bytes with the same IDs",
                }
                emitted = emitted.model_copy(update={"value_observation": changed_value})
            return real_put(store, emitted)

        def new_controller(label: str):
            root = tmp_path / label
            root.mkdir(parents=True, exist_ok=True)
            return _ObserveActionsController(
                generation_port=_CounterexampleAwareGenerator(first_atom=atom),
                grounding_port=_AcquisitionGrounding(),
                simulation_port=_N7ReentrySimulationPort(),
                value_port=_TypedGapThenPendingValuePort(),
                acquisition_owner_gateway=owner_gateway,
                authority_scope="contract_testing",
                measurement_root_execution_binding=route.execution_scope_binding,
                artifact_store=route.store,
                repo_root=root,
            )

        monkeypatch.setattr(
            generation_cycle_module, "_n7_put_candidate_source", persist_changed_port
        )
        before_actual = persistence_order.count("owner")
        refused = await new_controller("source-refuse").run(
            problem, budget_state=_budget(), max_cycles=1
        )
        assert refused.cycles[0].acquisition_receipt is None
        assert refused.cycles[0].counterexample.diagnostic.code == (
            "n6.acquisition.n7_candidate_source_not_established"
        )
        assert persistence_order.count("owner") == before_actual
        monkeypatch.setattr(
            acquisition_planner_module,
            "_n7_validate_candidate_checkpoint",
            lambda **_: requirement_gap,
        )
        bypassed = await new_controller("source-removed").run(
            problem, budget_state=_budget(), max_cycles=1
        )
        assert bypassed.cycles[0].acquisition_receipt is not None
        assert persistence_order.count("owner") == before_actual + 1
        monkeypatch.setattr(
            acquisition_planner_module, "_n7_validate_candidate_checkpoint", real_validate
        )
        restored = await new_controller("source-restored").run(
            problem, budget_state=_budget(), max_cycles=1
        )
        assert restored.cycles[0].acquisition_receipt is None
        assert restored.cycles[0].counterexample.diagnostic.code == (
            "n6.acquisition.n7_candidate_source_not_established"
        )
        assert persistence_order.count("owner") == before_actual + 1
        monkeypatch.setattr(generation_cycle_module, "_n7_put_candidate_source", real_put)

        # P40 boundary: the private in-process selection is a trusted-controller
        # comparison, not provenance against a caller able to write CAS and
        # construct private objects. This forged candidate-only direct call is
        # intentionally observed; it supplies no live WDI permission.
        fake_cycle = {**checkpoint.cycle, "value_port": altered_value}
        fake_checkpoint = checkpoint.model_copy(
            update={"source_ref": altered_port_ref, "cycle": fake_cycle}
        )
        fake_ref = _n7_put_candidate_source(controller._source_repository.store, fake_checkpoint)
        fake_request = {
            **receipt_model.acquisition_request,
            "n7_candidate_source_ref": fake_ref.model_dump(mode="json"),
        }
        fake_context_hash = n7_planner_input_content_hash(
            run_id=receipt_model.run_id,
            acquisition_request=fake_request,
            compiled_requirement_specs=typed_specs,
            world_snapshot=world,
            capability_requirement_resolutions=receipt_model.capability_requirement_resolutions,
            requirement_basis_binding=receipt_model.requirement_basis_binding,
            design_problem=problem,
            generated_at=receipt_model.generated_at,
        )
        fake_report = bind_acquisition_planner_report(
            receipt_model.planner_report,
            planning_context_hash=fake_context_hash,
        )
        fake_report_ref = persist_and_verify_acquisition_planner_report(
            controller._source_repository.store,
            fake_report,
        )
        fake_selection = _N7CandidateCurrentSelection(
            checkpoint_ref=fake_ref,
            source_ref=altered_port_ref,
            source_wire=_n7_exact_wire(altered_source.model_dump(mode="json")),
            cycle_wire=_n7_exact_wire(fake_cycle),
        )
        fake_inputs = {
            **dispatch_inputs,
            "acquisition_request": fake_request,
            "planner_report": fake_report,
            "planner_report_ref": fake_report_ref,
        }
        with _n7_candidate_source_selection(fake_selection):
            fake_candidate_receipt = run_acquisition_closed_loop(**fake_inputs)
        assert fake_candidate_receipt.owner_artifacts
        assert fake_selection.source_wire != selection.source_wire

    assert run.blocked_reason == "n7_reentry_current_world_context_unavailable"
    assert len(simulation_probe.calls) == 1


@pytest.mark.parametrize("historical_unranked", [False, True], ids=["ranked", "unranked-history"])
def test_acquisition_required_invokes_n7_and_records_same_cycle_reentry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    historical_unranked: bool,
) -> None:
    _exercise_acq01_same_cycle_reentry(
        tmp_path,
        monkeypatch,
        historical_unranked=historical_unranked,
    )


def test_acquisition_without_usable_owner_artifact_preserves_downstream_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing owner result cannot rebind or advance the candidate consumer."""
    _exercise_acq01_same_cycle_reentry(
        tmp_path,
        monkeypatch,
        no_usable_resource=True,
    )


def _exercise_acq01_same_cycle_reentry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    historical_unranked: bool = False,
    block_after_reentry: bool = False,
    scope_in_request: bool = False,
    no_usable_resource: bool = False,
) -> None:
    """Exercise the real compiler, publisher, measurement and world-context chain."""
    import asyncio

    from polisyos.core.artifacts import (
        artifact_ref_identity_key,
        load_core_json_artifact,
        profile_bound_ref,
    )
    from polisyos.data_requirement import DataRequirementSpec
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionReceipt,
        load_acquisition_planner_report,
        run_acquisition_closed_loop,
        validate_acquisition_receipt,
    )
    from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope
    from tests.unit.remediation.test_acq_01 import (
        _Acq01MacroContextGrounding,
        _assert_n7_world_model_record_semantics,
        _build_acq01_real_route_controller,
        _published_macro_context_case,
        _WorldBoundSimulation,
    )

    class _RecordingMacroContextGrounding(_Acq01MacroContextGrounding):
        def __init__(self, *, case: Any, route: Any) -> None:
            super().__init__(case=case, route=route)
            self.observations: list[CandidateGroundingObservation] = []
            self.report_refs: list[Any] = []

        def __call__(self, **kwargs: Any) -> CandidateGroundingObservation:
            observation = super().__call__(**kwargs)
            self.observations.append(observation)
            self.report_refs.append(self.report_ref)
            return observation

    class _ContextRecordingPendingN5Simulation(_WorldBoundSimulation):
        def __init__(self) -> None:
            super().__init__(pending_n5=True)
            self.controller: GenerationCycleController | None = None
            self.contexts: list[Any] = []
            self.calls: list[dict[str, Any]] = []

        def __call__(self, **kwargs: Any) -> SimulationPortObservation:
            assert self.controller is not None
            self.contexts.append(self.controller._cycle_substrate_context)
            candidate = kwargs["candidate"]
            atom = candidate.atom
            self.calls.append(
                {
                    "candidate_id": str(candidate.candidate_id),
                    "candidate_content_hash": atom.content_hash,
                    "cycle_index": kwargs["cycle_index"],
                    "world_model_record_ref": atom.world_model_record_ref,
                    "target_world_slots": tuple(atom.target_world_slots),
                }
            )
            return super().__call__(**kwargs)

    with _published_macro_context_case(
        tmp_path,
        monkeypatch,
        scope_in_request=scope_in_request,
        historical_unranked=historical_unranked,
    ) as (case, route, job):
        source = route.catalog_source
        with catalog_serving_source_scope(source):
            grounding = _RecordingMacroContextGrounding(case=case, route=route)
            simulation = _ContextRecordingPendingN5Simulation()
            value_probe = _N7ReentryPendingValuePort()

            def include_observation_scope(
                **kwargs: Any,
            ) -> generation_cycle_module.DesignRevisionRequest:
                default = kwargs["default_revision"]
                payload = dict(default.strategy_payload)
                if "acquisition_request" in payload:
                    request = dict(payload["acquisition_request"])
                    assert "scope_profile" not in request
                    request["scope_profile"] = case.request_scope
                    payload["acquisition_request"] = request
                return default.model_copy(update={"strategy_payload": payload})

            controller = _build_acq01_real_route_controller(
                case=case,
                route=route,
                simulation=simulation,
                repo_root=source.repo_root,
                grounding_port=grounding,
                capability_resolver=case.capability_resolver,
                context_owner=job.context_owner,
                verified_scope=job.verified_scope,
                value_port=value_probe,
                revision_policy=include_observation_scope if scope_in_request else None,
                # Preserve the original high-proxy control on the no-hints path.
                proxy_score=0.93 if scope_in_request else 0.2,
            )
            simulation.controller = controller
            if no_usable_resource:
                gateway = controller._acquisition_owner_gateway
                assert isinstance(gateway, RecordedAcquisitionOwnerGateway)
                gateway._artifacts.clear()

            context_job_ref = controller._persist_resolve_and_bind_cycle_substrate_context(
                case.before_context,
                previous_problem=case.problem,
                problem=case.problem,
            )
            assert controller._candidate_cycle_context_job_ref == context_job_ref
            prior_context = job.context_owner.resolve_for_current_job(
                context_job_ref,
                problem=case.problem,
                repo_root=source.repo_root,
                verified_nl_job_scope=job.verified_scope,
            )
            assert prior_context.context.model_dump(mode="json") == (
                case.before_context.model_dump(mode="json")
            )

            persistence_order: list[str] = []
            planned_routes: list[Any] = []
            source_cycles: list[Any] = []
            owner_records: list[Any] = []
            persist_report = acquisition_planner_module.persist_acquisition_planner_report
            load_report = acquisition_planner_module.load_acquisition_planner_report

            def persist_and_record(*args: Any, **kwargs: Any) -> Any:
                ref = persist_report(*args, **kwargs)
                persistence_order.append("persist")
                return ref

            def load_and_record(*args: Any, **kwargs: Any) -> Any:
                report = load_report(*args, **kwargs)
                persistence_order.append("readback")
                return report

            monkeypatch.setattr(
                acquisition_planner_module,
                "persist_acquisition_planner_report",
                persist_and_record,
            )
            monkeypatch.setattr(
                acquisition_planner_module,
                "load_acquisition_planner_report",
                load_and_record,
            )

            owner_gateway = controller._acquisition_owner_gateway
            assert isinstance(owner_gateway, RecordedAcquisitionOwnerGateway)
            acquire_owner = owner_gateway.acquire

            def acquire_and_record(*args: Any, **kwargs: Any) -> Any:
                persistence_order.append("owner")
                owner_records.append(kwargs["record"])
                return acquire_owner(*args, **kwargs)

            monkeypatch.setattr(owner_gateway, "acquire", acquire_and_record)

            plan_route = controller._plan_n7_requirement_gap_if_requested

            def plan_and_record(*args: Any, **kwargs: Any) -> Any:
                planned = plan_route(*args, **kwargs)
                if planned is not None:
                    planned_routes.append(planned)
                return planned

            monkeypatch.setattr(
                controller, "_plan_n7_requirement_gap_if_requested", plan_and_record
            )

            run_n7 = controller._run_n7_acquisition_if_requested

            def run_n7_and_record(*args: Any, **kwargs: Any) -> Any:
                source_cycles.append(kwargs["cycle"])
                return run_n7(*args, **kwargs)

            monkeypatch.setattr(controller, "_run_n7_acquisition_if_requested", run_n7_and_record)

            controller.action_decisions = []
            decide_next_action = controller.decide_next_action

            def record_action_decision(**kwargs: Any) -> Any:
                decision = decide_next_action(**kwargs)
                if block_after_reentry:
                    step = (
                        {"next_action": "blocked", "reason": "post_n7_blocked"}
                        if controller.action_decisions
                        else {"next_action": "advance", "reason": "test_initial_advance"}
                    )
                    decision = decision.model_copy(update=step)
                controller.action_decisions.append(decision)
                return decision

            monkeypatch.setattr(controller, "decide_next_action", record_action_decision)
            reentry_schedules = []
            if historical_unranked:
                from polisyos.runtime.quality.design_generation import (
                    N4CandidateScenarioProposalCandidate,
                )

                reenter = controller._reenter_cycle_after_n7_acquisition
                dispatch = controller._joint_value_node

                def reenter_unranked(problem, *, cycle, cycle_summaries, **kwargs):
                    key = (cycle.selected_candidate_ref, cycle.selected_candidate_content_hash)
                    prior = controller._n7_candidate_bindings[key]
                    controller._n7_candidate_bindings[key] = N4CandidateScenarioProposalCandidate(
                        candidate_id=prior.candidate_id,
                        intervention_id=prior.atom.intervention_id,
                        atom=prior.atom,
                    )
                    historical = tuple(
                        summary.model_copy(update={"proxy_score": 0.0, "voi_estimate": 0.0})
                        for summary in cycle_summaries
                    )
                    return reenter(problem, cycle=cycle, cycle_summaries=historical, **kwargs)

                def record_reentry_schedule(state):
                    output = dispatch(state)
                    if "candidates" not in state:
                        reentry_schedules.append(output["execution_schedule"])
                    return output

                monkeypatch.setattr(
                    controller, "_reenter_cycle_after_n7_acquisition", reenter_unranked
                )
                monkeypatch.setattr(controller, "_joint_value_node", record_reentry_schedule)

            run = asyncio.run(controller.run(case.problem, budget_state=_budget(), max_cycles=1))
            if no_usable_resource:
                receipt = run.cycles[0].acquisition_receipt
                assert receipt is not None
                receipt_model = AcquisitionReceipt.model_validate(receipt)
                assert receipt_model.status == "blocked"
                assert receipt_model.owner_artifacts == ()
                assert receipt_model.world_write_outcomes == ()
                assert receipt_model.grown_world_before_ref == receipt_model.grown_world_after_ref
                assert receipt_model.grown_world_added_slots == ()
                assert any(
                    reason == f"owner_artifact_missing:{case.data_spec.requirement_id}"
                    for reason in receipt_model.fail_closed_reasons
                )
                assert run.acquisition_receipts == (receipt,)
                assert len(simulation.calls) == len(simulation.contexts) == 1
                (consumer_call,) = simulation.calls
                assert consumer_call["candidate_id"] == case.candidate.candidate_id
                assert consumer_call["candidate_content_hash"] == case.candidate.atom.content_hash
                assert consumer_call["world_model_record_ref"] == (
                    case.candidate.atom.world_model_record_ref
                )
                assert run.cycles[0].selected_candidate_content_hash == (
                    case.candidate.atom.content_hash
                )
                assert run.cycles[0].simulation.status == "simulation_pending_n5"
                return
            if historical_unranked:
                (schedule,) = reentry_schedules
                assert schedule.candidate_id == case.candidate.candidate_id
                assert schedule.economics.expected_improvement_per_usd is None
                assert schedule.economics.value_proxy_basis == "not_established"
                assert schedule.reason == "roi_below_threshold"
                assert run.cycles[0].acquisition_receipt is not None
                assert len(simulation.calls) == 1
                return

            assert len(planned_routes) == 1, run.cycles[0].counterexample.diagnostic
            planned = planned_routes[0]
            assert planned.basis.unbound_input_fields == ()
            assert planned.basis.routing_limitation_code is None
            assert planned.basis.compilation_report.input_content_hash == (
                case.compiler_report.input_content_hash
            )
            assert planned.basis.compilation_report.requirement_basis.basis_grade == "recomputed"
            assert planned.basis.specs == (case.data_spec,)
            assert planned.basis.capability_resolutions == (
                case.compiler_report.capability_requirement_resolutions
            )
            assert len(source_cycles) == 1
            source_cycle = source_cycles[0]
            assert source_cycle.cycle_index == 0
            assert source_cycle.selected_candidate_ref == case.candidate.candidate_id
            assert source_cycle.selected_candidate_content_hash == case.candidate.atom.content_hash
            source_gap = source_cycle.grounding.acquisition_requirement
            assert source_gap is not None
            assert planned.basis.routed_source_gap == source_gap
            assert source_gap.metadata["candidate_binding"]["candidate_id"] == (
                case.candidate.candidate_id
            )
            assert source_gap.metadata["candidate_binding"]["candidate_content_hash"] == (
                case.candidate.atom.content_hash
            )
            assert case.candidate.atom.target_world_slots == ("global.tax_rate",)
            assert len(owner_records) == 1
            owner_record = owner_records[0]
            assert owner_record.compiled_requirement_ref == case.data_spec.requirement_id
            assert source_gap.requirement_gap_id in owner_record.scenario_requirement_refs
            assert owner_record in planned.report.acquisition_records
            persist_index = persistence_order.index("persist")
            readback_index = persistence_order.index("readback", persist_index + 1)
            owner_index = persistence_order.index("owner")
            assert persist_index < readback_index < owner_index

            receipt = run.cycles[0].acquisition_receipt
            assert receipt is not None
            receipt_model = AcquisitionReceipt.model_validate(receipt)
            assert len(receipt_model.owner_artifacts) == 1
            owner_artifact = receipt_model.owner_artifacts[0]
            assert owner_artifact.requirement_ref == case.data_spec.requirement_id
            assert owner_artifact.artifact_ref == route.owner_artifact.artifact_ref
            assert owner_artifact.content_hash == route.owner_artifact.content_hash
            written = tuple(
                row for row in receipt_model.world_write_outcomes if row.status == "written"
            )
            assert len(written) == 1
            assert written[0].requirement_ref == owner_artifact.requirement_ref
            assert written[0].artifact_ref == owner_artifact.artifact_ref
            assert written[0].family_id in case.data_spec.required_data_families
            assert written[0].world_ref_after is not None
            assert receipt_model.grown_world_before_ref != receipt_model.grown_world_after_ref
            assert receipt_model.planner_report_ref is not None
            assert artifact_ref_identity_key(receipt_model.planner_report_ref) == (
                artifact_ref_identity_key(planned.report_ref)
            )
            # The ordinary V1 wire retains its profileless locator. Resolve the
            # stored view explicitly for the independent CAS read below.
            assert receipt_model.planner_report_ref.manifest_profile_sha256 is None
            selected_report_ref = profile_bound_ref(job.store, receipt_model.planner_report_ref)
            assert selected_report_ref.manifest_profile_sha256 is not None
            assert receipt_model.planner_report == planned.report
            assert "requirement_gap" in receipt_model.acquisition_request
            assert receipt["source_cycle_index"] == 0
            assert receipt["reentry_cycle_index"] == 0
            assert run.acquisition_receipts == (receipt,)
            assert run.synthetic is True
            assert run.cycles[0].cycle_index == source_cycle.cycle_index == 0
            assert run.cycles[0].simulation.status == "simulation_pending_n5"

            persisted_report = load_acquisition_planner_report(
                job.store,
                selected_report_ref,
            )
            assert persisted_report == receipt_model.planner_report
            receipt_issues = validate_acquisition_receipt(
                receipt_model,
                artifact_store=job.store,
                require_persisted_planner_report=True,
            )
            assert not any(
                issue["code"].startswith("acquisition_planner_report") for issue in receipt_issues
            )

            stripped_receipt = receipt_model.model_dump(mode="json")
            stripped_receipt.pop("planner_report_ref")
            stripped_issues = validate_acquisition_receipt(
                stripped_receipt,
                artifact_store=job.store,
                require_persisted_planner_report=True,
            )
            assert any(
                issue["code"] == "acquisition_planner_report_ref_missing"
                for issue in stripped_issues
            )

            mismatched_receipt = receipt_model.model_dump(mode="json")
            mismatched_receipt["planner_report"]["acquisition_records"][0][
                "recommended_strategy"
            ] = "agency_request"
            mismatched_receipt.pop("content_hash")
            mismatched_issues = validate_acquisition_receipt(
                mismatched_receipt,
                artifact_store=job.store,
                require_persisted_planner_report=True,
            )
            assert any(
                issue["code"] == "acquisition_planner_report_readback_mismatch"
                for issue in mismatched_issues
            )

            typed_spec = DataRequirementSpec.model_validate(
                receipt_model.compiled_requirement_specs[0]
            )
            changed_request = {
                **receipt_model.acquisition_request,
                "context": {"same_ids_different_bytes": "changed"},
            }
            # Hold the exact pre-write world fixed. Changing the current
            # context after re-entry would mutate a second input to the gate.
            assert (
                planned.world_snapshot.world_ref
                == case.before_context.world_model_record_content_hash
            )
            binding = planned.report.requirement_basis_binding
            assert binding is not None
            original_digest = acquisition_planner_module.n7_planner_input_content_hash(
                run_id=receipt_model.run_id,
                acquisition_request=receipt_model.acquisition_request,
                compiled_requirement_specs=(typed_spec,),
                world_snapshot=planned.world_snapshot,
                capability_requirement_resolutions=receipt_model.capability_requirement_resolutions
                or (),
                requirement_basis_binding=binding,
                design_problem=case.problem,
                generated_at=planned.report.generated_at,
            )
            assert original_digest == planned.report.planning_context_hash
            owner_calls_before = len(owner_records)
            with pytest.raises(ValueError, match="acquisition_planner_report_binding_mismatch"):
                run_acquisition_closed_loop(
                    run_id=receipt_model.run_id,
                    acquisition_request=changed_request,
                    data_requirement_specs=(typed_spec,),
                    world_snapshot=planned.world_snapshot,
                    capability_requirement_resolutions=(
                        receipt_model.capability_requirement_resolutions or ()
                    ),
                    design_problem=case.problem,
                    owner_gateway=owner_gateway,
                    generated_at=planned.report.generated_at,
                    requirement_basis_binding=binding,
                    planner_report=receipt_model.planner_report,
                    planner_report_ref=receipt_model.planner_report_ref,
                    artifact_store=job.store,
                    require_persisted_planner_report=True,
                )
            assert len(owner_records) == owner_calls_before

            # N7 records that its owner write lacks a source-bound N4/CGF
            # result. Re-entry projects that refusal from the verified receipt;
            # it does not call the original grounding port a second time.
            assert len(grounding.observations) == 1
            rederivation_rows = tuple(
                row
                for row in receipt_model.grounding_rederivations
                if row.design_id == case.candidate.candidate_id
            )
            assert len(rederivation_rows) == 1
            rederivation = rederivation_rows[0]
            assert rederivation.source_slots == receipt_model.affected_region.source_slots
            assert rederivation.status == "grounding_unavailable"
            assert rederivation.issue_codes == ("generation_result_problem_scope_unestablished",)
            reentered_grounding = run.cycles[0].grounding
            assert reentered_grounding.status == "grounding_unavailable"
            assert reentered_grounding.issue_codes == rederivation.issue_codes
            assert reentered_grounding.grounding_source == "grounding_unavailable"
            assert reentered_grounding.grounding_disposition is None
            assert reentered_grounding.current_valid is False
            assert reentered_grounding.evidence_refs == ()
            assert reentered_grounding.cgf_certificate_refs == ()
            source_report_ref = grounding.report_refs[0]
            assert source_report_ref is not None
            source_report = load_core_json_artifact(job.store, source_report_ref)
            assert source_report["authority_scope"] == "contract_testing"
            assert source_report["claim_evidence_use_allowed"] is False
            assert source_report["candidate_binding"]["candidate_content_hash"] == (
                case.candidate.atom.content_hash
            )
            assert source_report["causal_scope"] == {
                "macro_context_is_employment_outcome": False,
                "gdp_to_employment_causal_effect_claimed": False,
            }
            assert source_report["source_authority_status"] == "not_established"
            assert source_report["source_currentness_status"] == "not_established"
            assert source_report["required_macro_context"]["compiled_requirement_ref"] == (
                case.data_spec.requirement_id
            )
            assert source_report["required_macro_context"]["compiled_requirement_family"] == (
                "wdi_nominal_gdp_annual"
            )
            assert source_report["observed_source_context"]["source_requirement_ref"] == (
                route.source_requirement.requirement_id
            )
            assert source_report["observed_source_context"]["dataset_id"] == (route.plan.dataset_id)

            assert len(simulation.calls) == len(simulation.contexts) == 2
            initial_call, reentry_call = simulation.calls
            assert (
                initial_call["candidate_id"]
                == reentry_call["candidate_id"]
                == (case.candidate.candidate_id)
            )
            assert initial_call["cycle_index"] == reentry_call["cycle_index"] == 0
            assert initial_call["candidate_content_hash"] == case.candidate.atom.content_hash
            assert initial_call["world_model_record_ref"] == (
                case.candidate.atom.world_model_record_ref
            )
            assert reentry_call["candidate_content_hash"] != initial_call["candidate_content_hash"]
            assert reentry_call["target_world_slots"] == tuple(
                case.candidate.atom.target_world_slots
            )
            assert reentry_call["candidate_id"] == case.candidate.candidate_id
            assert reentry_call["candidate_content_hash"] == (
                run.cycles[0].selected_candidate_content_hash
            )
            before_context, after_context = simulation.contexts
            assert before_context is not None and after_context is not None
            assert before_context.model_dump(mode="json") == case.before_context.model_dump(
                mode="json"
            )
            _assert_n7_world_model_record_semantics(
                after_context.world_model_record,
                route.world_build.record,
            )
            assert after_context.content_hash != before_context.content_hash
            assert {
                "grounding_authority",
                "transport_authority",
                "promotion_authority",
            }.issubset(after_context.may_not_use_for)
            assert simulation.world_refs == [
                str(case.candidate.atom.world_model_record_ref),
                str(route.world_build.record.world_model_record_id),
            ]
            assert reentry_call["world_model_record_ref"] == (
                route.world_build.record.world_model_record_id
            )
            assert (
                run.cycles[0].selected_candidate_content_hash
                == (reentry_call["candidate_content_hash"])
            )
            assert run.cycles[0].value_port.status == "value_pending_n8"
            assert run.promotion_port.status != "certified_current_valid"
            assert run.promotion_port.receipts == ()
            assert run.fronts.decision.candidate_ids == ()
            receipt_source_slots = set(receipt_model.affected_region.source_slots)
            receipt_target_slots = set(reentry_call["target_world_slots"])
            assert receipt_source_slots
            assert receipt_target_slots
            assert receipt_source_slots.isdisjoint(receipt_target_slots)

            if block_after_reentry:
                assert len(controller.action_decisions) == 2
                assert run.cycles[0].voi_decision.next_action == "blocked"
                assert run.cycles[0].voi_decision.reason == "post_n7_blocked"
                assert run.terminal_status == "blocked"
                assert run.blocked_reason == "post_n7_blocked"
                assert run.cycles[0].refinement_decision.decision == "block_candidate"
                assert run.cycles[0].search_iteration.status == "blocked_no_retry"
                assert any(
                    summary.candidate_id == case.candidate.candidate_id
                    for summary in run.candidate_summaries
                )
                assert (
                    run.promotion_port.reason
                    == "generation_cycle_blocked_before_n9:post_n7_blocked"
                )
                assert generation_cycle_module.eligible_n9_source_for_run(run) is None
                assert generation_cycle_terminal_state(run).kind.value == "recursive_blocked"
            if scope_in_request:
                assert receipt_model.acquisition_request["scope_profile"] == case.request_scope
                _assert_n7_reentered_in_candidate_band(
                    run=run,
                    controller=controller,
                    original_atom=case.candidate.atom,
                    simulation_calls=simulation.calls,
                    value_port=value_probe,
                    require_disjoint_source_and_target=True,
                )
                summary = run.candidate_summaries[0]
                assert summary.high_proxy and summary.low_grounding
                assert summary.front == "quarantine"
                assert run.fronts.quarantine.candidate_ids == (summary.candidate_id,)
            elif not block_after_reentry:
                summary = run.candidate_summaries[0]
                assert not summary.high_proxy and summary.low_grounding
                assert summary.front == "research"
                assert run.fronts.research.candidate_ids == (summary.candidate_id,)

            # This is a bounded N7 route/reentry proof. The current planner
            # schedule has no exact wdi_nominal_gdp_annual cost row, so this
            # scenario does not claim a cost estimate or a VOI qualification.
            assert run.cycles[0].acquisition_cost_basis_record is None
            assert run.cycles[0].acquisition_cost_basis_hash is None

            report_blob, _ = job.store._paths(receipt_model.planner_report_ref.artifact_id)
            assert not report_blob.is_symlink() and report_blob.stat().st_nlink == 1
            original_report_bytes = report_blob.read_bytes()
            try:
                report_blob.write_bytes(original_report_bytes + b"\x00")
                corrupted_issues = validate_acquisition_receipt(
                    receipt_model,
                    artifact_store=job.store,
                    require_persisted_planner_report=True,
                )
                assert any(
                    issue["code"] == "acquisition_planner_report_readback_failed"
                    for issue in corrupted_issues
                )
            finally:
                report_blob.write_bytes(original_report_bytes)


@pytest.mark.asyncio
async def test_n7_source_checkpoint_candidate_dispatch_before_unavailable_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    await _exercise_n7_selected_source_candidate(
        tmp_path,
        monkeypatch,
        True,
        request,
    )


@pytest.mark.asyncio
async def test_n7_unmarked_candidate_dispatch_before_unavailable_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    await _exercise_n7_selected_source_candidate(
        tmp_path,
        monkeypatch,
        False,
        request,
    )


def test_blocked_action_after_n7_reentry_is_terminal_before_n9(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _exercise_acq01_same_cycle_reentry(tmp_path, monkeypatch, block_after_reentry=True)


@_requires_owner_catalog
def test_acquisition_required_derives_n7_inputs_without_test_hints_and_reenters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _exercise_acq01_same_cycle_reentry(tmp_path, monkeypatch, scope_in_request=True)


@pytest.mark.parametrize("spec_hint", [False, True])
@pytest.mark.asyncio
async def test_n7_issue_without_observed_gap_cannot_attach_report_or_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spec_hint: bool,
) -> None:
    """An available owner and optional spec cannot stand in for a candidate's gap."""

    def unexpected_dispatch(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("an unbound cycle cannot dispatch an acquisition")

    monkeypatch.setattr(RecordedAcquisitionOwnerGateway, "acquire", unexpected_dispatch)
    data_spec = _n7_data_requirement_spec()
    problem = (
        _problem().model_copy(
            update={
                "runtime_hints": {
                    "n7_data_requirement_specs": (data_spec,),
                    "n7_world_snapshot": AcquisitionWorldSnapshot(
                        world_ref="world://before/n6-n7",
                        known_slots=("owner_panel_missing",),
                        dependency_index={"owner_panel_missing": ("candidate_cycle_1",)},
                        design_revalidation_stages={
                            "candidate_cycle_1": (
                                "identification",
                                "calibration",
                                "value_set",
                                "grounding",
                            )
                        },
                        substrate_registry=_n7_substrate_registry().model_dump(mode="json"),
                    ),
                    "n7_useful_design_rate_before": 0.0,
                }
            }
        )
        if spec_hint
        else _problem()
    )
    assert any(key.startswith("n7_") for key in problem.runtime_hints) is spec_hint
    atom = _canonical_n7_test_atom(
        problem,
        candidate_id="candidate_cycle_1",
        target_world_slot="policy_outcome_slot" if spec_hint else "owner_panel_missing",
    )
    payload = _n7_owner_payload(
        acquired_family="owner_panel_missing",
        source_id="fabric.owner_panel_missing",
        candidate_id="candidate_cycle_1",
        candidate_content_hash=atom.content_hash,
        target_world_slots=atom.target_world_slots,
    )
    artifact = AcquisitionOwnerArtifact.from_payload(
        owner_component="fabric.ingestion",
        requirement_ref=data_spec.requirement_id,
        artifact_ref="fabric://recorded/owner-panel-missing",
        payload=payload,
        cost_usd=2.0,
        quality={"capture": "real_owner_recording"},
        rights={"license": "recorded-open"},
        binding_refs=("candidate_cycle_1",),
        journal_ref="journal://n7/owner-panel-missing/001",
        capture_provenance=AcquisitionCaptureProvenance.from_owner_response(
            owner_component="fabric.ingestion",
            owner_endpoint="fabric.ingestion.acquire",
            owner_request={"requirement_ref": data_spec.requirement_id},
            owner_response=payload,
            captured_at=datetime(2026, 7, 5, tzinfo=UTC),
            capture_mode="local_substrate_owner",
        ),
    )
    simulation_probe = _N7ReentrySimulationPort()
    value_probe = _N7ReentryPendingValuePort()
    controller = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(first_atom=atom),
        grounding_port=_AcquisitionGrounding(),
        simulation_port=simulation_probe,
        value_port=value_probe,
        acquisition_owner_gateway=RecordedAcquisitionOwnerGateway(
            artifacts_by_requirement={data_spec.requirement_id: artifact}
        ),
        authority_scope="contract_testing",
        measurement_root_execution_binding=measurement_execution_binding(tmp_path),
    )

    run = await controller.run(problem, budget_state=_budget(), max_cycles=1)

    cycle = run.cycles[0]
    assert cycle.terminal_kind == "acquisition_required"
    assert cycle.grounding.acquisition_requirement is None
    assert cycle.value_port.acquisition_requirement is None
    assert (
        cycle.counterexample.diagnostic.code == "n6.acquisition.n7_planner_report_binding_refused"
    )
    assert cycle.acquisition_routing_report is None
    assert cycle.acquisition_routing_report_ref is None
    assert cycle.acquisition_cost_basis_record is None
    assert cycle.acquisition_receipt is None
    assert len(simulation_probe.calls) == len(value_probe.calls) == 1
    assert run.promotion_port.receipts == ()
    # A completed diagnostic run can supply its candidate, never an N9 approval.
    candidate = generation_cycle_module.eligible_n9_source_for_run(run)
    assert candidate is not None
    assert candidate.run is run
    assert candidate.promotion_port.status == "not_promoted"
    assert candidate.promotion_port.receipts == ()


@pytest.mark.asyncio
async def test_constant_strategy_revision_is_rejected_as_not_terminal_driven() -> None:
    controller = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_AcquisitionGrounding(),
        value_port=PendingN8ValuePort(),
        revision_policy=_ConstantStrategyRevision(),
    )

    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)

    assert any(
        issue["code"] == "revision_not_terminal_driven"
        for issue in validate_generation_cycle_run(run)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("grounding_port", "value_port", "expected_terminal", "expected_decision"),
    [
        (
            _StableShadowGrounding,
            _ReadyValuePort,
            "frontier_stable",
            "stop",
        ),
        (
            _CurrentValidGrounding,
            _ReadyValuePort,
            "grounded_admissible",
            "stop",
        ),
        (
            _StableShadowGrounding,
            _BudgetExhaustedValuePort,
            "budget_exhausted",
            "stop",
        ),
        (
            _StableShadowGrounding,
            PendingN8ValuePort,
            "grounded_abstention",
            "abstain",
        ),
    ],
    ids=("frontier-stable", "grounded-admissible", "budget-stop", "abstention"),
)
async def test_terminal_projection_preserves_stop_budget_and_abstention(
    grounding_port: type[Any],
    value_port: type[Any],
    expected_terminal: str,
    expected_decision: str,
) -> None:
    """N6 records keep controller stop distinct from epistemic abstention."""

    run = await GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=grounding_port(),
        value_port=value_port(),
    ).run(
        _problem(f"b29_{expected_terminal}"),
        budget_state=_budget(),
        max_cycles=1,
    )

    cycle = run.cycles[0]
    assert cycle.terminal_kind == expected_terminal
    assert cycle.voi_decision.next_action == "stop"
    assert cycle.refinement_decision.decision == expected_decision
    assert cycle.search_iteration.status == (
        "abstained" if expected_decision == "abstain" else "stopped"
    )


def test_value_gate_receipt_replays_persisted_outer_set_width_checksum() -> None:
    """Persisted checksums, typed values, and live mappings retain distinct input paths."""

    receipt = _ready_value_observation("candidate_value_outer_set_replay").value_receipt
    assert receipt is not None
    persisted = receipt.model_dump(mode="json")
    assert persisted["value_outer_set"]["width"] == [0.0]

    reopened = ValueGateReceipt.model_validate(persisted)
    assert reopened == receipt

    typed_outer_set = {
        **persisted,
        "value_outer_set": receipt.value_outer_set,
    }
    assert ValueGateReceipt.model_validate(typed_outer_set) == receipt

    missing_width = copy.deepcopy(persisted)
    missing_width["value_outer_set"].pop("width")
    with pytest.raises(ValueError, match="value_outer_set_persisted_width_missing"):
        ValueGateReceipt.model_validate(missing_width)

    historical = copy.deepcopy(missing_width)
    historical["value_outer_set"].pop("numerical_profile")
    reopened_history = ValueGateReceipt.model_validate(historical)
    assert reopened_history.value_outer_set.numerical_profile is None
    assert reopened_history.value_outer_set.width == receipt.value_outer_set.width

    wrong_width = copy.deepcopy(persisted)
    wrong_width["value_outer_set"]["width"] = [0.1]
    with pytest.raises(ValueError, match="value_outer_set_width_tampered"):
        ValueGateReceipt.model_validate(wrong_width)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("grounding_port", "value_port", "expected_terminal"),
    [
        (_StableShadowGrounding, _ReadyValuePort, "frontier_stable"),
        (_StableShadowGrounding, _BudgetExhaustedValuePort, "budget_exhausted"),
        (_StableShadowGrounding, PendingN8ValuePort, "grounded_abstention"),
    ],
    ids=("frontier-stable", "budget-exhausted", "grounded-abstention"),
)
async def test_terminal_history_is_persisted_and_visible_without_currentness(
    tmp_path: Path,
    grounding_port: type[Any],
    value_port: type[Any],
    expected_terminal: str,
) -> None:
    """Actual N6 stop rows survive CAS, compiled-run replay, and the route DTO."""

    from polisyos.core.artifacts import read_core_json_artifact
    from polisyos.core.artifacts.manifest import SchemaInfo
    from polisyos.core.contracts.runtime import RunGenericCycleSimulationProjection
    from polisyos.runtime.http.routes.runs import _generic_n6_cycle_history_fields
    from polisyos.runtime.http.services.control.generation_cycle import (
        COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION,
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.design_axes.coupling_composition import (
        derive_recursive_design_graph,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveCycleBudget,
        RecursiveGenerationCycleController,
    )

    problem = _problem(f"b29_terminal_history_{expected_terminal}")
    root_ref = f"design://b29/terminal-history/{expected_terminal}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="repo://policyos/test/cyc05-terminal-history",
    )

    def cycle_controller_factory(
        _node_ref: str,
        _problem_input: DesignProblem,
    ) -> GenerationCycleController:
        return GenerationCycleController(
            generation_port=_CounterexampleAwareGenerator(),
            grounding_port=grounding_port(),
            value_port=value_port(),
        )

    cas_path = tmp_path / f"cyc05-{expected_terminal}-cas"
    writer = FileSystemCAS(cas_path)
    recursive_controller = RecursiveGenerationCycleController.for_contract_testing(
        cycle_controller_factory=cycle_controller_factory,
        repo_root=REPO_ROOT,
        artifact_store=writer,
    )
    recursive_run = await recursive_controller.run(
        graph,
        problems_by_node={root_ref: problem},
        budget_state=_budget(),
        recursive_budget=RecursiveCycleBudget(
            max_depth=0,
            max_nodes=1,
            min_cycles_per_leaf=1,
            max_cycles_per_leaf=1,
        ),
    )
    assert recursive_run.terminal.kind.value == expected_terminal
    assert len(recursive_run.leaf_nodes) == 1
    assert recursive_run.leaf_nodes[0].cycle_run is not None

    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    compiled_payload = {
        "schema_version": COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION,
        "design_problem_ref": problem_ref,
        "design_problem": problem.model_dump(mode="json"),
        "cycle_substrate_context_ref": None,
        "recursive_run": recursive_run.model_dump(mode="json", exclude={"leaf_nodes"}),
    }
    compiled = CompiledRecursiveGenerationCycleRun.model_validate(
        {
            **compiled_payload,
            "recursive_run": recursive_run,
            "content_hash": gy_content_hash(compiled_payload),
        }
    )
    compiled_ref = writer.put_json(
        compiled.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind="runtime.compiled_recursive_generation_cycle",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.runtime.CompiledRecursiveGenerationCycleRun",
                version="1.0",
            ),
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    reader = FileSystemCAS(cas_path)
    assert reader is not writer
    assert reader.verify(compiled_ref).ok
    persisted = read_core_json_artifact(reader, compiled_ref).value
    reopened = CompiledRecursiveGenerationCycleRun.model_validate(persisted)
    history_fields = _generic_n6_cycle_history_fields(reopened.recursive_run)
    projection = RunGenericCycleSimulationProjection.model_validate(
        {
            "schema_version": "policyos.runtime.run_generic_cycle_simulation_projection.v3",
            "run_id": reopened.recursive_run.run_id,
            "artifact_status": "resolved",
            "source_ref": compiled_ref,
            "source_content_hash": reopened.content_hash,
            "child_profile_status": "not_attempted",
            **history_fields,
        }
    )

    assert projection.n6_cycle_history_status == "resolved"
    assert projection.currentness_status == "not_established"
    assert projection.authority_purpose == "cycle_input_candidate_only"
    assert projection.publication_authority is False
    assert len(projection.n6_cycle_history) == 1
    history = projection.n6_cycle_history[0]
    assert history.terminal_kind == expected_terminal
    assert history.refinement_decision == (
        "abstain" if expected_terminal == "grounded_abstention" else "stop"
    )
    assert history.search_iteration_status == (
        "abstained" if expected_terminal == "grounded_abstention" else "stopped"
    )
    if expected_terminal == "budget_exhausted":
        assert history.value_authority_blockers == ("budget_exhausted_for_next_level",)

    history_model = core_contracts.RunGenericCycleSimulationN6CycleHistoryEntry
    decision_mutation = history.model_dump(mode="json")
    decision_mutation["refinement_decision"] = (
        "abstain" if history.refinement_decision == "stop" else "stop"
    )
    with pytest.raises(ValueError, match="run_generic_n6_stop_projection_mismatch"):
        history_model.model_validate(decision_mutation)

    status_mutation = history.model_dump(mode="json")
    status_mutation["search_iteration_status"] = (
        "abstained" if history.search_iteration_status == "stopped" else "stopped"
    )
    with pytest.raises(ValueError, match="run_generic_n6_stop_projection_mismatch"):
        history_model.model_validate(status_mutation)


def test_historical_partial_terminal_row_remains_candidate_only(tmp_path: Path) -> None:
    """The typed history consumer keeps a partial stop distinct without minting authority."""

    from polisyos.core.artifacts import read_core_json_artifact
    from polisyos.core.artifacts.manifest import SchemaInfo
    from polisyos.core.contracts.runtime import RunGenericCycleSimulationProjection
    from polisyos.pdc import SearchTerminalKind, SearchTerminalState

    partial_terminal = SearchTerminalState(
        kind=SearchTerminalKind.GROUNDED_PARTIAL_ADMISSIBLE,
        reason="Historical partial result; current deployment authority is not established.",
    )
    history = core_contracts.RunGenericCycleSimulationN6CycleHistoryEntry.model_validate(
        {
            "node_ref": "design://b29/historical-partial",
            "cycle_index": 0,
            "design_problem_ref": "sha256:" + "1" * 64,
            "selected_candidate_ref": "candidate://historical-partial",
            "selected_candidate_content_hash": "sha256:" + "2" * 64,
            "generation_cycle_run_terminal_status": "completed",
            "terminal_kind": partial_terminal.kind.value,
            "refinement_decision": core_contracts.n6_stop_projection_decision(
                partial_terminal.kind.value
            ),
            "search_iteration_status": "stopped",
            "grounding_status": "grounded_shadow",
            "grounding_current_valid": False,
            "value_status": "value_conditional",
            "value_decision_grade": "low",
            "value_authority_blockers": ("interaction_sampling_not_established",),
            "voi_next_action": "stop",
        }
    )

    cas_path = tmp_path / "cyc05-historical-partial-cas"
    writer = FileSystemCAS(cas_path)
    history_ref = writer.put_json(
        history.model_dump(mode="json"),
        ArtifactWriteOptions(
            kind="test.e02.cyc05.historical_n6_history_row",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.runtime.RunGenericCycleSimulationN6CycleHistoryEntry",
                version="1.0",
            ),
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    reader = FileSystemCAS(cas_path)
    assert reader is not writer
    assert reader.verify(history_ref).ok
    reopened = core_contracts.RunGenericCycleSimulationN6CycleHistoryEntry.model_validate(
        read_core_json_artifact(reader, history_ref).value
    )
    projection = RunGenericCycleSimulationProjection.model_validate(
        {
            "schema_version": "policyos.runtime.run_generic_cycle_simulation_projection.v3",
            "run_id": "historical-partial-candidate-only",
            "artifact_status": "resolved",
            "source_ref": history_ref,
            "source_content_hash": gy_content_hash(history.model_dump(mode="json")),
            "child_profile_status": "not_attempted",
            "n6_cycle_history_status": "resolved",
            "n6_cycle_history": (reopened,),
        }
    )
    reopened_projection = RunGenericCycleSimulationProjection.model_validate(
        projection.model_dump(mode="json")
    )

    assert reopened_projection.currentness_status == "not_established"
    assert reopened_projection.authority_purpose == "cycle_input_candidate_only"
    assert reopened_projection.publication_authority is False
    assert len(reopened_projection.n6_cycle_history) == 1
    projected_partial = reopened_projection.n6_cycle_history[0]
    assert projected_partial.terminal_kind == "grounded_partial_admissible"
    assert projected_partial.refinement_decision == "stop"
    assert projected_partial.search_iteration_status == "stopped"
    assert projected_partial.grounding_current_valid is False
    assert projected_partial.value_status == "value_conditional"
    # This is a typed historical DTO control, not evidence that the present N6
    # controller produced a partial terminal or that it is deployment-current.


@pytest.mark.parametrize(
    ("max_usd", "action", "reason"),
    [
        ("5.0", "reject", "roi_below_threshold"),
        ("0.0", "defer", "budget_exhausted_for_next_level"),
    ],
)
def test_n6_dispatch_preserves_missing_objective_proxy_in_voi_report(
    tmp_path: Path, max_usd: str, action: str, reason: str
) -> None:
    from polisyos.scientist.methods.search.voi_scheduler import (
        SimpleVOIScheduler,
        load_voi_run_report,
        persist_voi_run_report,
    )

    controller = GenerationCycleController(authority_scope="contract_testing")
    scheduler = controller._voi_scheduler
    assert type(scheduler) is SimpleVOIScheduler
    candidate = _Candidate(
        candidate_id="candidate_missing_or_zero_proxy",
        atom=_Atom(intervention_id="candidate_atom", content_hash="sha256:" + "a" * 64),
        diversity_key=("target", "measurement", "method", "profile"),
    )
    budget = _budget(max_usd)
    missing, zero = (
        controller._joint_value_node(
            {
                "selected_candidate": candidate,
                "problem": _problem(),
                "cycle_index": 1,
                "budget_state": budget,
                "rankings": rankings,
            }
        )
        for rankings in ({}, {candidate.candidate_id: (0.0, 0.0)})
    )
    missing_schedule = missing["execution_schedule"]
    zero_schedule = zero["execution_schedule"]
    assert missing_schedule.economics.expected_improvement_per_usd is None
    assert missing_schedule.economics.value_proxy_basis == "not_established"
    assert "objective_value" not in missing_schedule.economics.predicted_metric_vector
    assert zero_schedule.economics.expected_improvement_per_usd == 0.0
    assert zero_schedule.economics.value_proxy_basis == "supplied_numeric_proxy"
    assert zero_schedule.economics.predicted_metric_vector["objective_value"] == 0.0
    assert missing_schedule.priority == zero_schedule.priority
    assert missing_schedule.recommended_action == zero_schedule.recommended_action == action
    assert missing_schedule.reason == zero_schedule.reason == reason
    assert missing["simulation"].status == zero["simulation"].status == "simulation_blocked"
    assert budget.spent == {}

    report = scheduler.report_for_decisions(
        run_id="n6-missing-or-zero-proxy", decisions=[missing_schedule, zero_schedule]
    )
    store = FileSystemCAS(tmp_path / "cas")
    ref = persist_voi_run_report(store, report)
    reopened = load_voi_run_report(FileSystemCAS.open_existing_read_only(store.root), ref)
    assert reopened == report
    missing_record, zero_record = reopened.decisions
    assert missing_record.metadata["value_proxy_basis"] == "not_established"
    assert missing_record.metadata["expected_value_basis"] == "heuristic_available_signals"
    assert zero_record.metadata["value_proxy_basis"] == "supplied_numeric_proxy"


@pytest.mark.parametrize("legacy_basis", [None, "supplied_numeric_proxy"])
def test_retained_unranked_schedule_preserves_exact_old_bytes(legacy_basis: str | None) -> None:
    from polisyos.scientist.methods.search.voi_scheduler import SchedulingDecision

    controller = GenerationCycleController(authority_scope="contract_testing")
    kwargs = {"candidate_id": "candidate_retained", "voi_estimate": 0.0, "budget_state": _budget()}
    current = controller._schedule_candidate_for_execution(proxy_score=None, **kwargs)
    known_zero = controller._schedule_candidate_for_execution(proxy_score=0.0, **kwargs)
    assert current.economics.value_proxy_basis == "not_established"
    wire = known_zero.model_dump(mode="json")
    if legacy_basis is None:
        del wire["economics"]["value_proxy_basis"]
    profile = canon.CanonSpec(forbid_floats=False)
    raw = canon.to_canonical_bytes(wire, profile)
    recorded = SchedulingDecision.model_validate(canon.from_canonical_bytes(raw))
    assert canon.to_canonical_bytes(recorded.model_dump(mode="json"), profile) == raw
    matches = generation_cycle_module._matches_historical_unranked_schedule
    assert matches(current, recorded)
    assert not matches(known_zero, recorded)

    for change in (
        {"priority": 0.25},
        {"next_level": 4},
        {"reason": "budget_exhausted_for_next_level", "recommended_action": "defer"},
    ):
        assert not matches(current, recorded.model_copy(update=change))
    for change in (
        {"expected_improvement_per_usd": 0.1},
        {"expected_falsification_value": 0.1},
        {"predicted_metric_vector": {}},
        {"estimated_cost_usd": 0.7},
        {"scheduler_mode": "predictive"},
    ):
        altered_economics = recorded.economics.model_copy(update=change)
        assert not matches(current, recorded.model_copy(update={"economics": altered_economics}))
    exhausted = controller._schedule_candidate_for_execution(
        proxy_score=None,
        candidate_id=recorded.candidate_id,
        voi_estimate=0.0,
        budget_state=_budget("0"),
    )
    assert not matches(exhausted, recorded)


@pytest.mark.asyncio
async def test_voi_scheduler_changes_next_action_under_varying_budget_and_terminal() -> None:
    controller = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_AlwaysLowGrounding(),
        value_port=PendingN8ValuePort(),
    )

    advance = controller.decide_next_action(
        candidate_id="candidate_advance",
        proxy_score=0.8,
        voi_estimate=0.8,
        prior_terminal_kind="search_ceiling_repair_required",
        budget_state=_budget("5.0"),
    )
    information_advance = controller.decide_next_action(
        candidate_id="candidate_information_advance",
        proxy_score=None,
        voi_estimate=0.8,
        prior_terminal_kind="search_ceiling_repair_required",
        budget_state=_budget("5.0"),
    )
    stop = controller.decide_next_action(
        candidate_id="candidate_stop",
        proxy_score=0.2,
        voi_estimate=0.0,
        prior_terminal_kind="frontier_stable",
        budget_state=_budget("5.0"),
    )
    escalate = controller.decide_next_action(
        candidate_id="candidate_escalate",
        proxy_score=0.8,
        voi_estimate=0.8,
        prior_terminal_kind="acquisition_required",
        budget_state=_budget("5.0"),
    )

    assert advance.next_action == "advance"
    assert information_advance.next_action == "advance"
    assert information_advance.scheduler_reason == "advance_by_information_value"
    assert stop.next_action == "stop"
    assert escalate.next_action == "escalate"
    assert {advance.scheduler_action, stop.scheduler_action, escalate.terminal_kind} >= {
        "advance",
        "reject",
        "acquisition_required",
    }


@pytest.mark.asyncio
async def test_empty_llm_generation_uses_grammar_fallback_without_promotion() -> None:
    controller = GenerationCycleController(
        generation_port=_EmptyGenerationPort(),
        grounding_port=_AlwaysLowGrounding(),
        value_port=PendingN8ValuePort(),
    )

    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)

    assert run.candidate_summaries
    assert {summary.generation_channel for summary in run.candidate_summaries} == {
        "grammar_fallback"
    }
    assert run.fronts.decision.candidate_ids == ()


@pytest.mark.asyncio
async def test_n4_port_without_owner_context_refuses_before_scientist_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A no-pack cycle cannot borrow the fixed Scientist vertical vocabulary."""

    from polisyos.runtime.quality import design_generation

    calls = 0

    async def _forbidden_generation(*args: Any, **kwargs: Any) -> object:
        nonlocal calls
        del args, kwargs
        calls += 1
        raise AssertionError("scientist_generation_reached_without_owner_context")

    monkeypatch.setattr(
        design_generation,
        "generate_design_candidate_bundle_under_a",
        _forbidden_generation,
    )
    port = N4GenerationPort(
        model_id="owner-selected-model",
        repo_root=REPO_ROOT,
        cycle_substrate_context=None,
    )

    result = await port(_problem(), cycle_index=0)

    assert calls == 0
    assert result.status == "cycle_substrate_context_unavailable"
    assert result.candidates == ()


@pytest.mark.asyncio
async def test_default_grounding_port_rejects_legacy_matrix_without_cgf_disposition() -> None:
    controller = GenerationCycleController(
        generation_port=_LegacyOnlyGenerationPort(),
        grounding_port=PolicyGroundingPort(),
        value_port=PendingN8ValuePort(),
    )

    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)

    assert run.cycles[0].grounding.status == "grounding_unavailable"
    assert "cgf_disposition_missing" in run.cycles[0].grounding.issue_codes
    assert run.fronts.decision.candidate_ids == ()


def test_missing_cgf_disposition_emits_the_actual_unsatisfied_subject_requirement() -> None:
    """Absence becomes a routed gap without becoming a grounding pass."""

    result, candidate = _real_n4_generation_result_with_candidate()
    problem = _recorded_problem_for_candidate(candidate)
    positive = PolicyGroundingPort()(
        candidate=candidate, problem=problem, cycle_index=0, generation_result=result
    )
    assert positive.grounding_source == "cgf_firewall"
    missing = {**result, "grounding_dispositions": []}
    observation = PolicyGroundingPort()(
        candidate=candidate, problem=problem, cycle_index=0, generation_result=missing
    )
    assert observation.status == "grounding_unavailable"
    assert observation.current_valid is False
    assert observation.issue_codes == ("cgf_disposition_missing",)
    requirement = observation.acquisition_requirement
    assert requirement is not None
    assert requirement.metadata["authority_purpose"] == "routing_only"
    assert requirement.metadata["satisfaction_status"] == "unsatisfied"
    assert requirement.metadata["candidate_binding"] == {
        "candidate_id": candidate["candidate_id"],
        "candidate_content_hash": candidate["atom"]["content_hash"],
        "design_problem_ref": gy_content_hash(problem.model_dump(mode="json")),
    }
    assert requirement.producer_output_ref == observation.report_ref
    assert candidate["candidate_id"] in requirement.missing_requirement_fields[0]


def test_default_grounding_port_resolves_real_serialized_n4_candidate() -> None:
    result, candidate = _real_n4_generation_result_with_candidate()
    problem = _recorded_problem_for_candidate(candidate)
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    assert result["design_problem_ref"] == problem_ref
    assert candidate["atom"]["problem_frame_ref"] == problem_ref

    grounding = PolicyGroundingPort()(
        candidate=candidate,
        problem=problem,
        cycle_index=0,
        generation_result=result,
    )

    assert grounding.candidate_id == candidate["candidate_id"]
    assert grounding.status == "grounded_shadow"
    assert grounding.current_valid is False
    assert "cgf_disposition_missing" not in grounding.issue_codes
    assert grounding.grounding_source == "cgf_firewall"
    assert grounding.grounding_disposition in {
        "shadow_bound",
        "novel_cg3",
        "non_binding_abstain",
        "veto_false_analog",
        "unknown_blocked",
    }


def test_grounding_port_rejects_foreign_basis_with_candidate_only_control() -> None:
    """Grounding binds N4 to active B, while run subject S remains a separate identity."""

    subject = _problem("stable_subject_s")
    active_basis = subject.model_copy(update={"runtime_hints": {"revision": "B1"}})
    foreign_basis = subject.model_copy(update={"runtime_hints": {"revision": "B2"}})
    subject_ref = gy_content_hash(subject.model_dump(mode="json"))
    active_basis_ref = gy_content_hash(active_basis.model_dump(mode="json"))
    foreign_basis_ref = gy_content_hash(foreign_basis.model_dump(mode="json"))
    assert subject_ref != active_basis_ref
    assert active_basis_ref != foreign_basis_ref

    content_hash = "sha256:" + "4" * 64
    candidate = {
        "candidate_id": "candidate_active_basis",
        "atom": {
            "content_hash": content_hash,
            "problem_frame_ref": active_basis_ref,
            "target_world_slots": ("firm_survival",),
            "world_model_record_ref": "world_model_record_active_basis",
        },
    }
    disposition = {
        "proposal_id": "proposal_active_basis",
        "candidate_id": candidate["candidate_id"],
        "raw_candidate_hash": content_hash,
        "disposition": "shadow_bound",
        "selected_relation": "exact",
        "identified_atom_id": "atom_active_basis",
        "shadow_atom_content_hash": content_hash,
        "certificate_chain": {},
    }
    result = {
        "design_problem_ref": active_basis_ref,
        "grounding_dispositions": (disposition,),
    }

    control = PolicyGroundingPort()(
        candidate=candidate,
        problem=active_basis,
        cycle_index=1,
        generation_result=result,
    )
    assert control.status == "grounded_shadow"
    assert control.current_valid is False  # candidate work only, never current authority

    foreign_result = {**result, "design_problem_ref": foreign_basis_ref}
    candidate_markers = (
        candidate["candidate_id"],
        candidate["atom"]["content_hash"],
        candidate["atom"]["problem_frame_ref"],
        candidate["atom"]["target_world_slots"],
    )
    assert candidate_markers == (
        "candidate_active_basis",
        content_hash,
        active_basis_ref,
        ("firm_survival",),
    )
    assert result["design_problem_ref"] == active_basis_ref
    assert foreign_result["design_problem_ref"] == foreign_basis_ref
    assert foreign_result["grounding_dispositions"] is result["grounding_dispositions"]
    refused = PolicyGroundingPort()(
        candidate=candidate,
        problem=active_basis,
        cycle_index=1,
        generation_result=foreign_result,
    )
    assert refused.status == "grounding_unavailable"
    assert "generation_result_problem_scope_mismatch" in refused.issue_codes
    assert refused.acquisition_requirement is not None
    assert candidate_markers == (
        candidate["candidate_id"],
        candidate["atom"]["content_hash"],
        candidate["atom"]["problem_frame_ref"],
        candidate["atom"]["target_world_slots"],
    )

    foreign_candidate = {
        **candidate,
        "atom": {**candidate["atom"], "problem_frame_ref": foreign_basis_ref},
    }
    assert foreign_candidate["candidate_id"] == candidate["candidate_id"]
    assert foreign_candidate["atom"]["content_hash"] == content_hash
    assert foreign_candidate["atom"]["target_world_slots"] == ("firm_survival",)
    assert result["grounding_dispositions"] is foreign_result["grounding_dispositions"]
    foreign_atom = PolicyGroundingPort()(
        candidate=foreign_candidate,
        problem=active_basis,
        cycle_index=1,
        generation_result=result,
    )
    assert foreign_atom.status == "grounding_unavailable"
    assert "candidate_problem_scope_mismatch" in foreign_atom.issue_codes


@pytest.mark.asyncio
async def test_candidate_owner_target_missing_fails_closed_through_cgf_grounding() -> None:
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(missing_owner_target=True),
        grounding_port=PolicyGroundingPort(),
        value_port=PendingN8ValuePort(),
    )

    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)

    assert run.cycles[0].grounding.status == "grounding_unavailable"
    assert "candidate_owner_target_missing" in run.cycles[0].grounding.issue_codes
    assert run.fronts.decision.candidate_ids == ()


@pytest.mark.asyncio
async def test_proxy_gap_candidate_stays_quarantined_before_any_promotion() -> None:
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(proxy_gap=True),
        grounding_port=PolicyGroundingPort(),
        value_port=PendingN8ValuePort(),
        promotion_port=_FabricatedPromotionPort(),
        authority_scope="contract_testing",
    )

    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)

    summary = run.candidate_summaries[0]
    assert summary.front == "quarantine"
    assert summary.adversarial_validation_status == "completed_shadow_only"
    assert summary.quarantine_action == "adversarial_validate"
    assert run.fronts.decision.candidate_ids == ()
    assert run.fronts.quarantine.candidate_ids == (summary.candidate_id,)


def test_real_cg4_proxy_gap_shape_routes_to_quarantine() -> None:
    result, candidate = _real_cg4_proxy_gap_result()
    problem = _recorded_problem_for_candidate(candidate)

    grounding = PolicyGroundingPort()(
        candidate=candidate,
        problem=problem,
        cycle_index=0,
        generation_result=result,
    )

    assert grounding.quarantine_action == "adversarial_validate"
    summary = CandidateSummary(
        candidate_id=grounding.candidate_id,
        content_hash=candidate["atom"]["content_hash"],
        cycle_index=0,
        generation_channel="n4_owner",
        proxy_score=0.95,
        voi_estimate=0.6,
        grounding_status=grounding.status,
        grounding_source=grounding.grounding_source,
        grounding_disposition=grounding.grounding_disposition,
        grounding_score=grounding.grounding_score,
        current_valid=grounding.current_valid,
        front="quarantine",
        high_proxy=True,
        low_grounding=True,
        quarantine_action=grounding.quarantine_action,
        adversarial_validation_status="completed_shadow_only",
    )
    fronts = _derive_fronts((summary,))

    assert fronts.decision.candidate_ids == ()
    assert fronts.quarantine.candidate_ids == (summary.candidate_id,)


def test_raw_dict_promotion_receipt_cannot_enter_decision_front() -> None:
    current_valid = CandidateSummary(
        candidate_id="candidate_current_valid",
        content_hash="sha256:" + "2" * 64,
        cycle_index=0,
        generation_channel="n4_owner",
        proxy_score=0.2,
        voi_estimate=0.1,
        grounding_status="current_valid",
        grounding_source="cgf_firewall",
        grounding_disposition="shadow_bound",
        grounding_score=0.9,
        current_valid=True,
        front="research",
        high_proxy=False,
        low_grounding=False,
    )
    conflict = current_valid.model_copy(
        update={
            "candidate_id": "candidate_conflict",
            "content_hash": "sha256:" + "3" * 64,
            "proxy_score": 0.95,
            "grounding_score": 0.2,
            "front": "quarantine",
            "high_proxy": True,
            "low_grounding": True,
            "quarantine_action": "adversarial_validate",
            "adversarial_validation_status": "required_before_decision",
        }
    )
    promoted = _apply_promotion_to_summaries(
        (current_valid, conflict),
        PromotionPortObservation(
            status="certified_current_valid",
            certified_candidate_ids=("candidate_current_valid", "candidate_conflict"),
            receipts=(
                _n9_receipt("candidate_current_valid", consumer_promotable=True),
                _n9_receipt("candidate_conflict", consumer_promotable=True),
            ),
        ),
    )
    fronts = _derive_fronts(tuple(promoted))

    assert fronts.decision.candidate_ids == ()
    assert fronts.research.candidate_ids == ("candidate_current_valid",)
    assert fronts.quarantine.candidate_ids == ("candidate_conflict",)


def test_blocked_value_candidate_cannot_be_promoted_to_decision_front() -> None:
    current_valid = CandidateSummary(
        candidate_id="candidate_value_blocked",
        content_hash="sha256:" + "2" * 64,
        cycle_index=0,
        generation_channel="n4_owner",
        proxy_score=0.2,
        voi_estimate=0.1,
        grounding_status="current_valid",
        grounding_source="cgf_firewall",
        grounding_disposition="shadow_bound",
        grounding_score=0.9,
        current_valid=True,
        value_status="value_blocked",
        value_decision_grade="blocked",
        value_blockers=("uncalibrated_forecast_minted_value",),
        front="research",
        high_proxy=False,
        low_grounding=False,
    )
    promoted = _apply_promotion_to_summaries(
        (current_valid,),
        PromotionPortObservation(
            status="certified_current_valid",
            certified_candidate_ids=("candidate_value_blocked",),
            receipts=(_n9_receipt("candidate_value_blocked", consumer_promotable=True),),
        ),
    )
    fronts = _derive_fronts(tuple(promoted))

    assert fronts.decision.candidate_ids == ()
    assert fronts.research.candidate_ids == ("candidate_value_blocked",)


def test_nonbinding_resolution_cannot_become_promotion_eligible() -> None:
    """World identity for refusal cannot be laundered into decision authority."""

    nonbinding = CandidateSummary(
        candidate_id="candidate_nonbinding_world_identity",
        content_hash="sha256:" + "6" * 64,
        cycle_index=0,
        generation_channel="n4_owner",
        proxy_score=0.9,
        voi_estimate=0.8,
        grounding_status="grounding_gap",
        grounding_source="cgf_firewall",
        grounding_disposition="non_binding_abstain",
        grounding_score=0.2,
        current_valid=False,
        value_status="value_blocked",
        value_decision_grade="blocked",
        value_blockers=("method_estimand_binding_mismatch",),
        front="research",
        high_proxy=True,
        low_grounding=True,
    )
    projected = _apply_promotion_to_summaries(
        (nonbinding,),
        PromotionPortObservation(
            status="certified_current_valid",
            certified_candidate_ids=(nonbinding.candidate_id,),
            receipts=(_n9_receipt(nonbinding.candidate_id, consumer_promotable=True),),
        ),
    )
    fronts = _derive_fronts(tuple(projected))

    assert fronts.decision.candidate_ids == ()
    assert projected[0].certified_by_n9 is False


def test_contract_lane_n9_receipt_cannot_enter_decision_front() -> None:
    current_valid = CandidateSummary(
        candidate_id="candidate_contract_lane",
        content_hash="sha256:" + "2" * 64,
        cycle_index=0,
        generation_channel="n4_owner",
        proxy_score=0.2,
        voi_estimate=0.1,
        grounding_status="current_valid",
        grounding_source="cgf_firewall",
        grounding_disposition="shadow_bound",
        grounding_score=0.9,
        current_valid=True,
        front="research",
        high_proxy=False,
        low_grounding=False,
    )
    promoted = _apply_promotion_to_summaries(
        (current_valid,),
        PromotionPortObservation(
            status="certified_current_valid",
            certified_candidate_ids=("candidate_contract_lane",),
            receipts=(
                _n9_receipt(
                    "candidate_contract_lane",
                    consumer_promotable=False,
                    promotion_lane="contract_testing",
                    non_promotable_reason="non_production_anchor_scope",
                ),
            ),
        ),
    )
    fronts = _derive_fronts(tuple(promoted))

    assert fronts.decision.candidate_ids == ()
    assert fronts.research.candidate_ids == ("candidate_contract_lane",)


class _BlockedValuePort:
    def __call__(self, **kwargs: Any) -> ValuePortObservation:
        del kwargs
        return ValuePortObservation(
            status="value_blocked",
            authority_blockers=("uncalibrated_forecast_minted_value",),
            reason="S10 calibration refused authority.",
            decision_grade="blocked",
        )


class _DataGapValuePort:
    def __call__(self, **kwargs: Any) -> ValuePortObservation:
        candidate = kwargs["candidate"]
        problem = kwargs["problem"]
        return ValuePortObservation(
            status="value_blocked",
            candidate_id=candidate.candidate_id,
            authority_blockers=("acquire_data:value_panel_data_missing",),
            reason="Owner-bound panel observations are missing.",
            decision_grade="blocked",
            acquisition_requirement=l1_variable_availability_requirement_gap(
                candidate_id=candidate.candidate_id,
                candidate_content_hash=candidate.atom.content_hash,
                design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
                availability=L1VariableAvailability(
                    variable_id="firm_survival",
                    status="unavailable",
                    dataset_count=0,
                    metric_binding_count=0,
                    observation_count=0,
                    coverage_ref=(
                        "repo://production_data/dataset_catalog.duckdb#variable/firm_survival"
                    ),
                ),
                authority_level=problem.authority_profile.requested_authority_level,
            ),
        )


class _CostedDataGapValuePort:
    def __call__(self, **kwargs: Any) -> ValuePortObservation:
        candidate = kwargs["candidate"]
        problem = kwargs["problem"]
        variable_id = "administrative_tax_receipts"
        return ValuePortObservation(
            status="value_blocked",
            candidate_id=candidate.candidate_id,
            authority_blockers=("acquire_data:value_panel_data_missing",),
            reason="Current owner tax-receipt observations are missing.",
            decision_grade="blocked",
            acquisition_requirement=l1_variable_availability_requirement_gap(
                candidate_id=candidate.candidate_id,
                candidate_content_hash=candidate.atom.content_hash,
                design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
                availability=L1VariableAvailability(
                    variable_id=variable_id,
                    status="unavailable",
                    dataset_count=0,
                    metric_binding_count=0,
                    observation_count=0,
                    coverage_ref=(
                        f"repo://production_data/dataset_catalog.duckdb#variable/{variable_id}"
                    ),
                ),
                authority_level=problem.authority_profile.requested_authority_level,
            ),
        )


class _OverlayDataGapValuePort:
    def __call__(self, **kwargs: Any) -> ValuePortObservation:
        candidate = kwargs["candidate"]
        problem = kwargs["problem"]
        variable_id = "cells.distress_score"
        return ValuePortObservation(
            status="value_blocked",
            candidate_id=candidate.candidate_id,
            authority_blockers=("acquire_data:value_panel_data_missing",),
            reason="Current owner distress observations are missing.",
            decision_grade="blocked",
            acquisition_requirement=l1_variable_availability_requirement_gap(
                candidate_id=candidate.candidate_id,
                candidate_content_hash=candidate.atom.content_hash,
                design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
                availability=L1VariableAvailability(
                    variable_id=variable_id,
                    status="unavailable",
                    dataset_count=0,
                    metric_binding_count=0,
                    observation_count=0,
                    coverage_ref=(
                        f"repo://production_data/dataset_catalog.duckdb#variable/{variable_id}"
                    ),
                ),
                authority_level=problem.authority_profile.requested_authority_level,
            ),
        )


@_requires_owner_catalog
def test_phase5_value_port_configuration_preserves_manifest_omission() -> None:
    """Constructor serialization preserves omission and explicit invalid source."""
    problem, context, candidate = _canonical_strict_world_case()
    simulation = SimulationPortObservation(
        candidate_id=candidate.candidate_id,
        status="joint_simulated",
        simulation_ref="sha256:" + "9" * 64,
        world_model_record=context.world_model_record,
        k_world_ref_before=context.world_model_record.content_hash,
        k_world_ref_after=context.world_model_record.content_hash,
    )
    execution_context = generation_cycle_module.simulation_value_execution_context(
        candidate=candidate,
        simulation=simulation,
        problem=problem,
    )
    omitted = generation_cycle_module.FoundryValuePort(evaluation_context=execution_context)
    omitted_inputs = omitted._selection_inputs()
    assert "observation_to_contract_manifest" not in omitted_inputs
    assert (
        generation_cycle_module._select_value_method(
            candidate={},
            problem={},
            inputs=omitted_inputs,
        )["status"]
        == "selected"
    )
    supplied_null = generation_cycle_module.FoundryValuePort(
        evaluation_context=execution_context,
        observation_to_contract_manifest=None,
    )
    null_inputs = supplied_null._selection_inputs()
    assert "observation_to_contract_manifest" in null_inputs
    assert (
        generation_cycle_module._select_value_method(
            candidate={},
            problem={},
            inputs=null_inputs,
        )["status"]
        == "blocked"
    )
    with pytest.raises(ValueError, match="value_method_manifest_source_invalid"):
        generation_cycle_module._value_method_route_constraint(
            candidate={},
            problem={},
            inputs=null_inputs,
        )


def test_default_foundry_value_port_forwards_artifact_store_to_owner_gateway(
    tmp_path: Path,
) -> None:
    """The default transport consumer receives the same CAS store as its port."""

    from types import SimpleNamespace

    store = FileSystemCAS(tmp_path / "foundry-value-port-selected-graph")
    port = generation_cycle_module.FoundryValuePort(
        evaluation_context=SimpleNamespace(),  # type: ignore[arg-type]
        artifact_store=store,
    )

    assert isinstance(port._owner_gateway, RealValueOwnerGateway)
    assert port._owner_gateway.artifact_store is store


@_requires_owner_catalog
def test_default_value_port_binds_the_actual_n5_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lazy N8 wrapper binds and exercises the N5 observation from this call."""

    problem, context, candidate = _canonical_strict_world_case()
    world = context.world_model_record
    simulation = SimulationPortObservation(
        candidate_id=candidate.candidate_id,
        status="joint_simulated",
        simulation_ref="sha256:" + "9" * 64,
        world_model_record=world,
        k_world_ref_before=world.content_hash,
        k_world_ref_after=world.content_hash,
    )
    owner_calls: list[tuple[object, ...]] = []

    class ProbeOwnerGateway:
        def load_value_data_profile(self, **kwargs: Any) -> Any:
            owner_calls.append((kwargs["candidate"], kwargs["problem"], kwargs["world_record"]))
            raise generation_cycle_module.ValueOwnerAccessError("fresh_n5_owner_probe")

        def produce_forecast_inputs(self, **kwargs: Any) -> Any:
            del kwargs
            raise AssertionError("forecast_called_after_owner_probe")

        def build_transport_inputs(self, **kwargs: Any) -> Any:
            del kwargs
            raise AssertionError("transport_called_after_owner_probe")

    owner_gateway = ProbeOwnerGateway()
    captured_init: list[dict[str, Any]] = []
    real_foundry_port = generation_cycle_module.FoundryValuePort

    class CapturingFoundryValuePort:
        def __init__(self, **kwargs: Any) -> None:
            captured_init.append(kwargs)
            self._delegate = real_foundry_port(**kwargs)
            assert "observation_to_contract_manifest" not in self._delegate._selection_inputs()

        def __call__(self, **kwargs: Any) -> ValuePortObservation:
            return self._delegate(**kwargs)

    monkeypatch.setattr(
        generation_cycle_module,
        "FoundryValuePort",
        CapturingFoundryValuePort,
    )
    wrapper = generation_cycle_module._DefaultSimulationBoundFoundryValuePort(
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
        owner_gateway=owner_gateway,
    )

    observation = wrapper(
        candidate=candidate,
        simulation=simulation,
        problem=problem,
        cycle_index=7,
    )

    assert observation.status == "value_blocked"
    assert observation.authority_blockers == ("fresh_n5_owner_probe",)
    assert owner_calls == [(candidate, problem, world)]
    assert len(captured_init) == 1
    captured = captured_init[0]
    execution_context = captured["evaluation_context"]
    assert captured["owner_gateway"] is owner_gateway
    assert execution_context.evaluation_mode == "simulate_only"
    assert execution_context.design_problem_ref == gy_content_hash(problem.model_dump(mode="json"))
    assert execution_context.candidate_ref.artifact_id == candidate.candidate_id
    assert execution_context.candidate_ref.content_hash == candidate.atom.content_hash
    assert execution_context.world_model_record_ref.artifact_id == world.world_model_record_id
    assert execution_context.world_model_record_ref.content_hash == world.content_hash
    assert execution_context.evaluation_input_refs[0].content_hash == simulation.simulation_ref


class _WorldKnowledgeGapValuePort:
    def __call__(self, **kwargs: Any) -> ValuePortObservation:
        del kwargs
        return ValuePortObservation(
            status="value_blocked",
            candidate_id="candidate_cgf_shadow",
            authority_blockers=("treatment_assignment_not_owner_derived",),
            reason="Owner treatment assignment is missing.",
            decision_grade="blocked",
            acquisition_requirement=value_input_world_knowledge_requirement_gap(
                claim_ref="value-claim:candidate_cgf_shadow"
            ),
        )


class _TransplantedWorldKnowledgeGapValuePort:
    def __call__(self, **kwargs: Any) -> ValuePortObservation:
        del kwargs
        return ValuePortObservation(
            status="value_blocked",
            candidate_id="candidate_from_another_cycle",
            authority_blockers=("treatment_assignment_not_owner_derived",),
            reason="Transplanted owner-treatment gap.",
            decision_grade="blocked",
            acquisition_requirement=value_input_world_knowledge_requirement_gap(
                claim_ref="value-claim:candidate_from_another_cycle"
            ),
        )


class _RepointedDataGapValuePort:
    def __call__(self, **kwargs: Any) -> ValuePortObservation:
        candidate = kwargs["candidate"]
        problem = kwargs["problem"]
        return ValuePortObservation(
            status="value_blocked",
            candidate_id=candidate.candidate_id,
            authority_blockers=("acquire_data:value_panel_data_missing",),
            reason="Owner data gap repointed to another candidate payload.",
            decision_grade="blocked",
            acquisition_requirement=l1_variable_availability_requirement_gap(
                candidate_id=candidate.candidate_id,
                candidate_content_hash="sha256:" + "0" * 64,
                design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
                availability=L1VariableAvailability(
                    variable_id="firm_survival",
                    status="unavailable",
                    dataset_count=0,
                    metric_binding_count=0,
                    observation_count=0,
                    coverage_ref=(
                        "repo://production_data/dataset_catalog.duckdb#variable/firm_survival"
                    ),
                ),
                authority_level=problem.authority_profile.requested_authority_level,
            ),
        )


@pytest.mark.asyncio
async def test_value_block_feeds_revision_before_promotion() -> None:
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_BlockedValuePort(),
        promotion_port=_FabricatedPromotionPort(),
        authority_scope="contract_testing",
    )

    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)

    assert run.value_port.status == "value_blocked"
    assert run.cycles[0].counterexample.counterexample_class == "value_gap"
    assert run.cycles[0].counterexample.diagnostic.code.endswith(
        "uncalibrated_forecast_minted_value"
    )
    assert run.fronts.decision.candidate_ids == ()


def test_n7_compiler_preserves_a_valid_named_scope_profile_on_requirement_specs() -> None:
    problem = _problem("n7_profile_request")
    controller = GenerationCycleController(authority_scope="contract_testing")
    profile = {
        "profile_id": "future:ua:2026",
        "jurisdiction": "UA",
        "time_window": {"start": "2026-01-01", "end": "2026-12-31"},
        "time_role": "observation_time",
        "granularity": "annual",
        "required_constructs": ["firm_survival"],
        "candidate_construct_proposals": ["future:construct"],
    }

    specs = controller._n7_data_requirement_specs(
        problem,
        acquisition_request={
            "required_data_families": ["production_msme_panel"],
            "scope_profile": profile,
        },
    )

    assert len(specs) == 1
    assert specs[0].required_data_families == ("production_msme_panel",)
    assert specs[0].scope.jurisdiction == "UA"
    assert specs[0].scope.time_role == "observation_time"
    assert specs[0].metadata["scope_profile"] == {
        "profile_id": "future:ua:2026",
        "jurisdiction": "UA",
        "time_window": {"start": "2026-01-01", "end": "2026-12-31"},
        "time_role": "observation_time",
        "granularity": "annual",
        "required_constructs": ["firm_survival"],
        "candidate_construct_proposals": ["future:construct"],
    }


def test_n7_explicit_empty_family_frontier_does_not_invent_a_source() -> None:
    controller = GenerationCycleController(authority_scope="contract_testing")

    specs = controller._n7_data_requirement_specs(
        _problem("n7_explicit_empty_family_frontier"),
        acquisition_request={
            "required_data_families": [],
            "scope_profile": {"profile_id": "profile:empty-frontier"},
        },
    )

    assert specs == ()


def test_n7_malformed_family_frontier_is_a_typed_refusal() -> None:
    controller = GenerationCycleController(authority_scope="contract_testing")

    with pytest.raises(GenerationCycleError, match="n7_data_families_invalid"):
        controller._n7_data_requirement_specs(
            _problem("n7_invalid_family_frontier"),
            acquisition_request={"required_data_families": ["health_panel", None]},
        )


def test_n7_with_no_requirement_families_keeps_the_existing_empty_noop() -> None:
    controller = GenerationCycleController(authority_scope="contract_testing")

    assert (
        controller._n7_data_requirement_specs(
            _problem("n7_no_requirement_profile"),
            acquisition_request={},
        )
        == ()
    )


def test_n7_scope_profile_preserves_typed_frequency_without_inventing_time_role() -> None:
    original = _problem("n7_typed_frequency")
    jurisdiction_time = original.jurisdiction_time.model_copy(
        update={
            "time_semantics": TimeSemantics(
                frequency="Q",
                start_date="2026-01-01",
                end_date="2027-01-01",
            )
        }
    )
    problem = original.model_copy(update={"jurisdiction_time": jurisdiction_time})
    controller = GenerationCycleController(authority_scope="contract_testing")

    profile = controller._n7_scope_profile(problem, acquisition_request={})

    assert profile["granularity"] == "Q"
    assert profile["time_window"] == {
        "start": "2026-01-01",
        "end": "2027-01-01",
    }
    assert "time_role" not in profile


@pytest.mark.asyncio
async def test_malformed_n7_scope_profile_is_retained_as_typed_route_refusal(
    tmp_path: Path,
) -> None:
    problem = _problem("n7_profile_refusal").model_copy(
        update={
            "runtime_hints": {
                **_problem("n7_profile_refusal").runtime_hints,
                "n7_scope_profile": {"profile_id": "  "},
            }
        }
    )
    controller = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_AcquisitionGrounding(),
        value_port=PendingN8ValuePort(),
        authority_scope="contract_testing",
        measurement_root_execution_binding=measurement_execution_binding(tmp_path),
    )

    run = await controller.run(
        problem,
        budget_state=_budget(),
        min_cycles=1,
        max_cycles=1,
    )

    cycle = run.cycles[0]
    assert cycle.terminal_kind == "acquisition_required"
    assert cycle.acquisition_receipt is None
    assert cycle.acquisition_routing_report is None
    assert cycle.counterexample.diagnostic.code == (
        "n6.acquisition.n7_cycle_substrate_context_invalid"
    )


@pytest.mark.asyncio
async def test_value_data_gap_routes_to_n7_acquisition_terminal() -> None:
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
    )

    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)

    assert run.value_port.status == "value_blocked"
    assert run.cycles[0].terminal_kind == "acquisition_required"
    assert run.cycles[0].revision_request.revision_strategy == "acquire_or_elicit"
    assert run.cycles[0].refinement_decision.decision == "acquire"
    assert run.cycles[0].search_iteration.status == "acquisition_required"
    assert (
        run.cycles[0].revision_request.strategy_payload["acquisition_request"]["driver"]
        == "acquire_data:value_panel_data_missing"
    )
    assert run.cycles[0].acquisition_routing_report is None
    assert run.cycles[0].acquisition_receipt is None
    assert run.cycles[0].counterexample.diagnostic.code == (
        "n6.acquisition.n7_compiler_report_persistence_unavailable"
    )
    assert run.fronts.decision.candidate_ids == ()


def test_n7_bound_l1_gap_selects_its_exact_compiler_family() -> None:
    problem = _problem("n7_l1_gap_family_binding")
    source_gap = l1_variable_availability_requirement_gap(
        candidate_id="candidate_l1_gap_family",
        candidate_content_hash="sha256:" + "1" * 64,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        availability=L1VariableAvailability(
            variable_id="firm_survival",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://controlled-test/firm-survival",
        ),
        authority_level="research",
    )

    families, limitation = generation_cycle_module._n7_compiler_families_for_source_gap(
        problem,
        acquisition_request={
            "driver": "acquire_data:value_panel_data_missing",
            "requirement_gap": source_gap.model_dump(mode="json"),
        },
        source_gap=source_gap,
    )
    conflicting, conflict_code = generation_cycle_module._n7_compiler_families_for_source_gap(
        problem,
        acquisition_request={
            "driver": "acquire_data:value_panel_data_missing",
            "required_data_families": ("other_family",),
            "requirement_gap": source_gap.model_dump(mode="json"),
        },
        source_gap=source_gap,
    )

    assert families == ("firm_survival",)
    assert limitation is None
    assert conflicting == ()
    assert conflict_code == "unbound_requirement_input_refused"


def test_n7_data_requirement_basis_uses_compiler_report_and_refuses_unbound_gap_or_hint() -> None:
    problem = _problem().model_copy(
        update={"runtime_hints": {"n7_data_requirement_specs": (_n7_data_requirement_spec(),)}}
    )
    gap = l1_variable_availability_requirement_gap(
        candidate_id="candidate_generic_gap",
        candidate_content_hash="sha256:" + "1" * 64,
        design_problem_ref="sha256:" + "2" * 64,
        availability=L1VariableAvailability(
            variable_id="generic_gap_measure",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://controlled-test/generic-gap-measure",
        ),
        authority_level="research",
    )

    basis = GenerationCycleController()._n7_data_requirement_basis_with_report(
        problem,
        acquisition_request={"requirement_gap": gap.model_dump(mode="json")},
    )

    assert basis.specs == tuple(basis.compilation_report.specs)
    assert basis.capability_resolutions == (
        basis.compilation_report.capability_requirement_resolutions
    )
    assert basis.unbound_input_fields == (
        "acquisition_request.requirement_gap",
        "runtime_hints.n7_data_requirement_specs",
    )
    assert all(spec != gap for spec in basis.specs)


@pytest.mark.parametrize(
    "raw_gap",
    [None, [], "present-but-malformed", {"schema_version": "wrong"}],
)
def test_n7_present_malformed_gap_is_recorded_as_unbound_input_refusal(raw_gap: Any) -> None:
    problem = _problem().model_copy(
        update={"runtime_hints": {"n7_data_requirement_specs": (_n7_data_requirement_spec(),)}}
    )
    basis = GenerationCycleController()._n7_data_requirement_basis_with_report(
        problem,
        acquisition_request={"requirement_gap": raw_gap},
    )
    assert basis.specs == tuple(basis.compilation_report.specs)
    assert basis.unbound_input_fields == (
        "acquisition_request.requirement_gap",
        "runtime_hints.n7_data_requirement_specs",
    )


def test_n7_source_gap_routes_only_one_exact_compiler_requirement() -> None:
    source_gap = l1_variable_availability_requirement_gap(
        candidate_id="candidate_route_join",
        candidate_content_hash="sha256:" + "7" * 64,
        design_problem_ref="sha256:" + "8" * 64,
        availability=L1VariableAvailability(
            variable_id="owner_panel_missing",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://controlled-test/owner-panel-missing",
        ),
        authority_level="research",
    )
    matching_spec = _n7_data_requirement_spec().model_copy(
        update={"required_data_families": ("owner_panel_missing",)}
    )
    other_spec = _n7_data_requirement_spec().model_copy(
        update={
            "requirement_id": "data-requirement:other-panel",
            "claim_id": "claim-other-panel",
            "required_data_families": ("other_panel",),
        }
    )
    original_specs = tuple(spec.model_dump(mode="json") for spec in (matching_spec, other_spec))

    routed, limitation = generation_cycle_module._n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=(matching_spec, other_spec),
        capability_resolutions=None,
    )

    assert limitation is None
    assert len(routed) == 2
    selected = next(
        gap for gap in routed if gap.compiled_requirement_ref == matching_spec.requirement_id
    )
    untouched = next(
        gap for gap in routed if gap.compiled_requirement_ref == other_spec.requirement_id
    )
    assert source_gap.requirement_gap_id in selected.scenario_requirement_refs
    assert source_gap.requirement_gap_id not in untouched.scenario_requirement_refs
    planned = generation_cycle_module._n7_source_semantic_planning_gaps(
        source_gap=source_gap,
        compiler_gaps=routed,
        specs=(matching_spec, other_spec),
    )
    selected_plan = next(
        gap for gap in planned if gap.compiled_requirement_ref == matching_spec.requirement_id
    )
    untouched_plan = next(
        gap for gap in planned if gap.compiled_requirement_ref == other_spec.requirement_id
    )
    assert untouched_plan == untouched.to_acquisition_gap()
    assert selected_plan.gap_id == source_gap.requirement_gap_id
    assert selected_plan.requirement_gap_ref == source_gap.requirement_gap_id
    assert selected_plan.gap_type == source_gap.gap_type
    assert selected_plan.requirement_schema_version == source_gap.requirement_schema_version
    assert selected_plan.missing_requirement_fields == source_gap.missing_requirement_fields
    assert selected_plan.claim_ref == source_gap.claim_ref
    assert source_gap.compiled_requirement_ref in selected_plan.scenario_requirement_refs
    assert matching_spec.requirement_id in selected_plan.scenario_requirement_refs
    assert source_gap.model_dump(mode="json")["compiled_requirement_ref"] == (
        source_gap.compiled_requirement_ref
    )
    from polisyos.runtime.quality.acquisition_planner import plan_evidence_acquisition

    report = plan_evidence_acquisition(run_id="source-semantic-test", gaps=planned)
    record = next(
        r for r in report.acquisition_records if r.gap_id == source_gap.requirement_gap_id
    )
    assert record.recommended_strategy.value == "production_snapshot_build"
    assert (
        tuple(spec.model_dump(mode="json") for spec in (matching_spec, other_spec))
        == original_specs
    )


def test_n7_source_gap_refuses_missing_or_ambiguous_compiler_match() -> None:
    source_gap = l1_variable_availability_requirement_gap(
        candidate_id="candidate_ambiguous_route",
        candidate_content_hash="sha256:" + "9" * 64,
        design_problem_ref="sha256:" + "a" * 64,
        availability=L1VariableAvailability(
            variable_id="duplicate_panel",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://controlled-test/duplicate-panel",
        ),
        authority_level="research",
    )
    matching = _n7_data_requirement_spec().model_copy(
        update={"required_data_families": ("duplicate_panel",)}
    )
    repeated = matching.model_copy(
        update={
            "requirement_id": "data-requirement:duplicate-panel-second-claim",
            "claim_id": "claim:duplicate-panel-second-claim",
        }
    )

    no_match, no_match_code = generation_cycle_module._n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=(_n7_data_requirement_spec(),),
        capability_resolutions=None,
    )
    ambiguous, ambiguous_code = generation_cycle_module._n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=(matching, repeated),
        capability_resolutions=None,
    )

    assert no_match == ()
    assert no_match_code == "requirement_gap_not_compiled"
    assert ambiguous == ()
    assert ambiguous_code == "requirement_gap_not_compiled"
    # A copied source ID cannot override a conflicting family in the same spec.
    wrong_family = matching.model_copy(
        update={
            "required_data_families": ("other_panel",),
            "source_requirement_refs": (source_gap.requirement_gap_id,),
        }
    )
    wrong, wrong_code = generation_cycle_module._n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=(wrong_family,),
        capability_resolutions=None,
    )
    assert wrong == ()
    assert wrong_code == "requirement_gap_not_compiled"


@pytest.mark.asyncio
async def test_n7_source_gap_request_requires_exact_current_problem_and_gap_bytes() -> None:
    problem = _problem()
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
    )
    run = await controller.run(problem, budget_state=_budget(), max_cycles=1)
    cycle = run.cycles[0]
    request = cycle.revision_request.strategy_payload["acquisition_request"]

    source_gap, limitation = generation_cycle_module._n7_cycle_source_gap(
        problem,
        cycle=cycle,
        acquisition_request=request,
    )
    changed_gap_request = {
        **request,
        "requirement_gap": {
            **request["requirement_gap"],
            "claim_ref": "value-claim:foreign-candidate",
        },
    }
    transplanted_problem = problem.model_copy(
        update={"problem_statement": "Different content with the same problem ID."}
    )
    changed_source, changed_code = generation_cycle_module._n7_cycle_source_gap(
        problem,
        cycle=cycle,
        acquisition_request=changed_gap_request,
    )
    transplanted_source, transplanted_code = generation_cycle_module._n7_cycle_source_gap(
        transplanted_problem,
        cycle=cycle,
        acquisition_request=request,
    )
    basis = controller._n7_data_requirement_basis_with_report(
        problem,
        acquisition_request=request,
        cycle=cycle,
    )
    conflict_basis = controller._n7_data_requirement_basis_with_report(
        problem,
        acquisition_request={**request, "required_data_families": ("foreign_family",)},
        cycle=cycle,
    )

    assert source_gap is not None
    assert limitation is None
    assert changed_source is None
    assert changed_code == "unbound_requirement_input_refused"
    assert transplanted_source is None
    assert transplanted_code == "unbound_requirement_input_refused"
    assert basis.unbound_input_fields == ()
    assert tuple(spec.required_data_families for spec in basis.specs) == (("firm_survival",),)
    assert basis.compilation_report.requirement_basis.basis_grade == "consumer_asserted"
    assert basis.routing_limitation_code is None
    assert len(basis.routed_compiler_gaps) == 1
    assert source_gap.requirement_gap_id in basis.routed_compiler_gaps[0].scenario_requirement_refs
    assert conflict_basis.routing_limitation_code == "unbound_requirement_input_refused"
    assert conflict_basis.routed_compiler_gaps == ()

    injected_request = {**request, "compiled_requirement_specs": []}
    injected_revision = cycle.revision_request.model_copy(
        update={
            "strategy_payload": {
                **cycle.revision_request.strategy_payload,
                "acquisition_request": injected_request,
            }
        }
    )
    injected_cycle = cycle.model_copy(update={"revision_request": injected_revision})
    injected_basis = controller._n7_data_requirement_basis_with_report(
        problem, acquisition_request=injected_request, cycle=injected_cycle
    )
    assert injected_basis.specs
    assert injected_basis.unbound_input_fields == (
        "acquisition_request.compiled_requirement_specs",
    )
    assert injected_basis.routed_compiler_gaps == ()


@pytest.mark.parametrize(
    "unbound_input",
    [
        {"requirement_gap": "present-but-malformed"},
        {"compiled_requirement_specs": []},
    ],
)
def test_n7_unbound_input_suppresses_compiler_routes_without_cycle(
    unbound_input: dict[str, Any],
) -> None:
    """An unbound request cannot expose routes even when the compiler has a real spec."""
    problem = _problem("n7_unbound_compiler_route")
    controller = GenerationCycleController()
    request = {"required_data_families": ("firm_survival",)}
    clean = controller._n7_data_requirement_basis_with_report(problem, acquisition_request=request)
    unbound = controller._n7_data_requirement_basis_with_report(
        problem, acquisition_request={**request, **unbound_input}
    )

    assert clean.unbound_input_fields == ()
    assert clean.routing_limitation_code is None
    assert len(clean.routed_compiler_gaps) == 1
    assert tuple(spec.required_data_families for spec in unbound.specs) == (("firm_survival",),)
    assert unbound.unbound_input_fields
    assert unbound.routed_compiler_gaps == ()


@pytest.mark.asyncio
async def test_current_n7_rejects_copied_source_ref_with_conflicting_compiler_family(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    n7_complete_catalog_source: tuple[Path, Any],
) -> None:
    """Current routes refuse a contradictory source ref before dispatch and on readback."""
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerBindingError,
        load_acquisition_planner_report,
        run_acquisition_closed_loop,
    )

    source_root, catalog_source = n7_complete_catalog_source
    store = FileSystemCAS(tmp_path / "wrong-family-cas")
    problem = _problem("n7_copied_source_family")
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
        authority_scope="contract_testing",
        repo_root=source_root,
        catalog_serving_source=catalog_source,
        artifact_store=store,
        generated_at=datetime(2026, 10, 30, tzinfo=UTC),
    )
    run = await controller.run(problem, budget_state=_budget(), max_cycles=1)
    cycle = run.cycles[0]
    source_gap = generation_cycle_module._cycle_acquisition_requirement(
        cycle.grounding, cycle.value_port
    )
    assert source_gap is not None
    assert cycle.acquisition_routing_report is not None
    assert cycle.acquisition_routing_report.status == "warn"
    assert len(cycle.acquisition_routing_report.acquisition_records) == 1

    compiler_owner = generation_cycle_module.DataRequirementCompiler
    real_compile = compiler_owner.compile_for_scenario

    class _UnexpectedOwner:
        def acquire(self, **kwargs: Any) -> None:
            raise AssertionError(f"blocked route reached owner: {kwargs}")

    for source_ref, retain_matching in (
        (source_gap.requirement_gap_id, False),
        (source_gap.compiled_requirement_ref, False),
        (source_gap.requirement_gap_id, True),
    ):

        def compile_with_conflict(
            compiler: Any,
            scenario: Any,
            *,
            source_ref: str = source_ref,
            retain_matching: bool = retain_matching,
        ) -> Any:
            report = real_compile(compiler, scenario)
            assert len(report.specs) == 1
            matching = report.specs[0]
            wrong = matching.model_copy(
                update={
                    "requirement_id": matching.requirement_id + ":wrong-family",
                    "claim_id": matching.claim_id + ":wrong-family",
                    "required_data_families": ("other_panel",),
                    "source_requirement_refs": (source_ref,),
                }
            )
            # Change only the source binding. Recompute the legacy projection so
            # an unrelated stale family cannot fail readback before routing.
            return type(report).model_validate(
                {
                    **report.model_dump(mode="python"),
                    "specs": (matching, wrong) if retain_matching else (wrong,),
                    "legacy_admissible_data_source_families": (),
                }
            )

        with monkeypatch.context() as patched:
            patched.setattr(compiler_owner, "compile_for_scenario", compile_with_conflict)
            for source_semantic_enabled in (False, True):
                patched.setattr(
                    generation_cycle_module,
                    "_N7_SOURCE_SEMANTIC_EMISSION_ENABLED",
                    source_semantic_enabled,
                )
                planned = controller._plan_n7_requirement_gap_if_requested(problem, cycle=cycle)
                assert planned is not None
                if retain_matching and source_semantic_enabled:
                    # The versioned source-semantic law can select the one
                    # matching family and keep the unrelated compiler gap.
                    assert planned.report.status == "warn"
                    continue
                assert planned.basis.routing_limitation_code == "requirement_gap_not_compiled"
                assert planned.basis.routed_compiler_gaps == ()
                assert planned.report.status == "blocked"
                assert planned.report.basis_limitation_code == "unbound_requirement_input_refused"
                assert planned.report.cost_estimation_status == "not_estimated"
                assert planned.report.acquisition_records == ()
                assert planned.cost_basis is None
                fresh = FileSystemCAS.open_existing_read_only(tmp_path / "wrong-family-cas")
                report = load_acquisition_planner_report(fresh, planned.report_ref)
                assert report == planned.report
                assert report.requirement_basis_binding is not None
                compiler_payload = load_core_json_artifact(
                    fresh, report.requirement_basis_binding.compiler_report_ref
                )
                assert any(
                    row["required_data_families"] == ["other_panel"]
                    and source_ref in row["source_requirement_refs"]
                    for row in compiler_payload["specs"]
                )
                with pytest.raises(
                    AcquisitionPlannerBindingError,
                    match="n7_basis_refusal_must_not_dispatch_owner",
                ):
                    run_acquisition_closed_loop(
                        run_id=report.run_id,
                        acquisition_request=planned.acquisition_request,
                        data_requirement_specs=planned.basis.specs,
                        world_snapshot=planned.world_snapshot,
                        capability_requirement_resolutions=planned.basis.capability_resolutions,
                        requirement_basis_binding=report.requirement_basis_binding,
                        design_problem=problem,
                        owner_gateway=_UnexpectedOwner(),
                        generated_at=report.generated_at,
                        planner_report=report,
                        planner_report_ref=planned.report_ref,
                        artifact_store=store,
                        require_persisted_planner_report=True,
                    )


def test_legacy_ref_only_planner_record_replays_with_its_original_law(tmp_path: Path) -> None:
    """Legacy-shaped bytes retain their original replay law without granting authority."""
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.data_requirement import DataRequirementCompilationReport
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerBindingError,
        _n7_legacy_planner_records_match,
        bind_acquisition_planner_report,
        load_acquisition_planner_report,
        n7_planner_input_content_hash,
        persist_and_verify_acquisition_planner_report,
        persist_and_verify_data_requirement_compilation_report,
        plan_requirement_gap_acquisition,
        run_acquisition_closed_loop,
    )

    problem = _problem("n7_legacy_family_replay")
    controller = GenerationCycleController()
    basis = controller._n7_data_requirement_basis_with_report(
        problem, acquisition_request={"required_data_families": ("firm_survival",)}
    )
    source_gap = l1_variable_availability_requirement_gap(
        candidate_id="legacy-candidate",
        candidate_content_hash="sha256:" + "1" * 64,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        availability=L1VariableAvailability(
            variable_id="firm_survival",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://test/legacy-firm-survival",
        ),
        authority_level="research",
    )
    assert len(basis.specs) == 1
    wrong = basis.specs[0].model_copy(
        update={
            "required_data_families": ("other_panel",),
            "source_requirement_refs": (source_gap.requirement_gap_id,),
        }
    )
    compiler = basis.compilation_report.model_copy(update={"specs": (wrong,)})
    store = FileSystemCAS(tmp_path / "legacy-family-cas")
    binding = persist_and_verify_data_requirement_compilation_report(
        store, compiler, expected_scenario_id=problem.design_problem_id
    )
    gaps, error = generation_cycle_module._n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=compiler.specs,
        capability_resolutions=compiler.capability_requirement_resolutions,
        strict_family=False,
    )
    assert error is None and len(gaps) == 1
    legacy = plan_requirement_gap_acquisition(
        run_id="legacy-family-replay",
        requirement_gaps=gaps,
        generated_at=datetime(2026, 10, 30, tzinfo=UTC),
        requirement_basis_binding=binding,
    )
    request = {"cycle_index": 0, "requirement_gap": source_gap.model_dump(mode="json")}
    world = AcquisitionWorldSnapshot(world_ref="world://legacy-family")
    context_hash = n7_planner_input_content_hash(
        run_id=legacy.run_id,
        acquisition_request=request,
        compiled_requirement_specs=compiler.specs,
        world_snapshot=world,
        capability_requirement_resolutions=compiler.capability_requirement_resolutions,
        requirement_basis_binding=binding,
        design_problem=problem,
        generated_at=legacy.generated_at,
    )
    legacy = bind_acquisition_planner_report(legacy, planning_context_hash=context_hash)
    assert legacy.status == "warn"
    ref = persist_and_verify_acquisition_planner_report(store, legacy)
    fresh = FileSystemCAS.open_existing_read_only(tmp_path / "legacy-family-cas")
    reopened = load_acquisition_planner_report(fresh, ref)
    reopened_compiler = DataRequirementCompilationReport.model_validate(
        load_core_json_artifact(fresh, binding.compiler_report_ref)
    )
    assert reopened == legacy
    assert reopened_compiler.model_dump(mode="json") == compiler.model_dump(mode="json")
    assert _n7_legacy_planner_records_match(
        source_gap=source_gap,
        specs=reopened_compiler.specs,
        capability_resolutions=reopened_compiler.capability_requirement_resolutions,
        report=reopened,
    )
    assert reopened.basis_limitation_code == "consumer_declared_basis_candidate_only"
    current_gaps, current_error = generation_cycle_module._n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=reopened_compiler.specs,
        capability_resolutions=reopened_compiler.capability_requirement_resolutions,
    )
    assert current_gaps == ()
    assert current_error == "requirement_gap_not_compiled"

    class _UnexpectedOwner:
        def acquire(self, **kwargs: Any) -> None:
            raise AssertionError(f"wrong-family route reached owner: {kwargs}")

    with pytest.raises(AcquisitionPlannerBindingError, match="n7_candidate_source_not_established"):
        run_acquisition_closed_loop(
            run_id=reopened.run_id,
            acquisition_request=request,
            data_requirement_specs=reopened_compiler.specs,
            world_snapshot=world,
            capability_requirement_resolutions=reopened_compiler.capability_requirement_resolutions,
            requirement_basis_binding=binding,
            design_problem=problem,
            owner_gateway=_UnexpectedOwner(),
            generated_at=reopened.generated_at,
            planner_report=reopened,
            planner_report_ref=ref,
            artifact_store=store,
            require_persisted_planner_report=True,
        )


def test_unmarked_world_knowledge_gap_remains_a_generic_acquisition_input() -> None:
    """The source-family join does not reinterpret a different typed gap."""
    from polisyos.runtime.quality.acquisition_planner import run_acquisition_closed_loop

    gap = value_input_world_knowledge_requirement_gap(claim_ref="claim:world-knowledge")
    receipt = run_acquisition_closed_loop(
        run_id="unmarked-world-knowledge",
        acquisition_request={"cycle_index": 0, "requirement_gap": gap.model_dump(mode="json")},
        data_requirement_specs=(gap,),
        world_snapshot=AcquisitionWorldSnapshot(world_ref="world://knowledge"),
        generated_at=datetime(2026, 10, 30, tzinfo=UTC),
    )
    assert receipt.compiled_requirement_specs == (gap.model_dump(mode="json"),)
    assert (
        receipt.planner_report.acquisition_records[0].requirement_gap_ref == gap.requirement_gap_id
    )
    assert receipt.status == "blocked"
    assert f"owner_artifact_missing:{gap.compiled_requirement_ref}" in receipt.fail_closed_reasons
    assert receipt.owner_artifacts == ()


def test_unmarked_candidate_rejects_unvalidated_compiler_spec(tmp_path: Path) -> None:
    """A copied model with invalid content cannot become a current route."""
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerBindingError,
        bind_acquisition_planner_report,
        n7_planner_input_content_hash,
        persist_and_verify_acquisition_planner_report,
        plan_requirement_gap_acquisition,
        run_acquisition_closed_loop,
    )

    problem = _problem("n7_invalid_compiler_spec")
    basis = GenerationCycleController()._n7_data_requirement_basis_with_report(
        problem, acquisition_request={"required_data_families": ("firm_survival",)}
    )
    source_gap = l1_variable_availability_requirement_gap(
        candidate_id="invalid-spec-candidate",
        candidate_content_hash="sha256:" + "2" * 64,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        availability=L1VariableAvailability(
            variable_id="firm_survival",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://test/invalid-spec-firm-survival",
        ),
        authority_level="research",
    )
    valid_spec = basis.specs[0].model_copy(
        update={"source_requirement_refs": (source_gap.requirement_gap_id,)}
    )
    invalid_spec = valid_spec.model_copy(update={"missingness_tolerance": 2.0})
    gaps, error = generation_cycle_module._n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=(valid_spec,),
        capability_resolutions=basis.capability_resolutions,
    )
    assert error is None
    report = plan_requirement_gap_acquisition(
        run_id="invalid-spec-route",
        requirement_gaps=gaps,
        generated_at=datetime(2026, 10, 30, tzinfo=UTC),
    )
    request = {"cycle_index": 0, "requirement_gap": source_gap.model_dump(mode="json")}
    world = AcquisitionWorldSnapshot(world_ref="world://invalid-spec")
    context_hash = n7_planner_input_content_hash(
        run_id=report.run_id,
        acquisition_request=request,
        compiled_requirement_specs=(invalid_spec,),
        world_snapshot=world,
        capability_requirement_resolutions=basis.capability_resolutions,
        design_problem=problem,
        generated_at=report.generated_at,
    )
    report = bind_acquisition_planner_report(report, planning_context_hash=context_hash)
    store = FileSystemCAS(tmp_path / "invalid-spec-cas")
    ref = persist_and_verify_acquisition_planner_report(store, report)

    class _UnexpectedOwner:
        def acquire(self, **kwargs: Any) -> None:
            raise AssertionError("unvalidated compiler spec reached owner")

    with pytest.raises(AcquisitionPlannerBindingError, match="n7_candidate_source_not_established"):
        run_acquisition_closed_loop(
            run_id=report.run_id,
            acquisition_request=request,
            data_requirement_specs=(invalid_spec,),
            world_snapshot=world,
            capability_requirement_resolutions=basis.capability_resolutions,
            design_problem=problem,
            owner_gateway=_UnexpectedOwner(),
            generated_at=report.generated_at,
            planner_report=report,
            planner_report_ref=ref,
            artifact_store=store,
            require_persisted_planner_report=True,
        )


def test_unmarked_candidate_cannot_autoplan_a_colliding_compiler_id() -> None:
    """A compiler-only plan is not a selected-source plan, even if IDs collide."""
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerBindingError,
        run_acquisition_closed_loop,
    )

    problem = _problem("n7_colliding_compiler_id")
    basis = GenerationCycleController()._n7_data_requirement_basis_with_report(
        problem, acquisition_request={"required_data_families": ("firm_survival",)}
    )
    source_gap = l1_variable_availability_requirement_gap(
        candidate_id="colliding-id-candidate",
        candidate_content_hash="sha256:" + "3" * 64,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        availability=L1VariableAvailability(
            variable_id="firm_survival",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://test/colliding-id-firm-survival",
        ),
        authority_level="research",
    )
    colliding_spec = basis.specs[0].model_copy(
        update={
            "requirement_id": source_gap.requirement_gap_id,
            "source_requirement_refs": (source_gap.requirement_gap_id,),
        }
    )

    class _UnexpectedOwner:
        def acquire(self, **kwargs: Any) -> None:
            raise AssertionError("compiler-only plan reached the selected-source owner")

    with pytest.raises(AcquisitionPlannerBindingError, match="n7_candidate_source_not_established"):
        run_acquisition_closed_loop(
            run_id="colliding-id-route",
            acquisition_request={
                "cycle_index": 0,
                "requirement_gap": source_gap.model_dump(mode="json"),
            },
            data_requirement_specs=(colliding_spec,),
            world_snapshot=AcquisitionWorldSnapshot(world_ref="world://colliding-id"),
            owner_gateway=_UnexpectedOwner(),
            generated_at=datetime(2026, 10, 30, tzinfo=UTC),
        )


@pytest.fixture
def n7_complete_catalog_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[Path, Any]]:
    """Publish and admit the test-owned Catalog source through its real owners."""
    from polisyos.runtime.quality.substrate_registry import (
        require_catalog_source_registry_binding,
    )
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_route_inputs,
        complete_candidate_cycle_catalog_source,
    )

    inputs = build_candidate_cycle_substrate_route_inputs(
        tmp_path / "n7-candidate-source", include_owner_slot_manifest=True
    )
    with complete_candidate_cycle_catalog_source(inputs.root, monkeypatch) as prepared:
        selection, source, registry = prepared
        assert selection.catalog_run_profile == "prod_full"
        require_catalog_source_registry_binding(inputs.root, registry, source)
        yield inputs.root, source


@pytest.mark.asyncio
async def test_n7_typed_gap_persists_costed_plan_before_authority_refusal(
    tmp_path: Path,
    n7_complete_catalog_source: tuple[Path, Any],
) -> None:
    from polisyos.runtime.quality.acquisition_planner import (
        acquisition_report_inputs,
        load_acquisition_planner_report,
        validate_persisted_data_requirement_compilation_report,
    )

    source_root, catalog_source = n7_complete_catalog_source
    assert current_catalog_serving_source() is catalog_source
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(target_world_slots=("administrative_tax_receipts",)),
        value_port=_CostedDataGapValuePort(),
        authority_scope="contract_testing",
        repo_root=source_root,
        catalog_serving_source=catalog_source,
        artifact_store=FileSystemCAS(tmp_path / ".tmp/n6-generation-source-cas"),
    )

    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)

    cycle = run.cycles[0]
    assert cycle.acquisition_routing_report is not None, cycle.counterexample.diagnostic.model_dump(
        mode="json"
    )
    assert cycle.acquisition_routing_report_ref is not None
    assert cycle.acquisition_cost_basis_record is not None
    assert cycle.acquisition_receipt is None
    assert controller._source_repository is not None
    persisted_report = load_acquisition_planner_report(
        controller._source_repository.store,
        cycle.acquisition_routing_report_ref,
    )
    assert persisted_report == cycle.acquisition_routing_report
    basis_binding = persisted_report.requirement_basis_binding
    assert basis_binding is not None
    assert basis_binding.scenario_id == _problem().design_problem_id
    assert basis_binding.resolution.state == "established"
    assert basis_binding.resolution.basis_grade == "consumer_asserted"
    assert persisted_report.status == "warn"
    assert persisted_report.basis_limitation_code == "consumer_declared_basis_candidate_only"
    assert len(persisted_report.acquisition_records) == 1
    assert cycle.acquisition_cost_basis_record.missing_distribution == "administrative_tax_receipts"
    assert cycle.acquisition_cost_basis_record.schedule_content_hash == (
        "sha256:258c2dd22214b8a3bf9157cb6ad186b6320317b526d2f951098bd72ead9328d3"
    )
    assert cycle.acquisition_cost_basis_record.total_amount == 1255.0
    assert (
        cycle.acquisition_cost_basis_hash == cycle.acquisition_cost_basis_record.record_content_hash
    )
    fresh = FileSystemCAS.open_existing_read_only(tmp_path / ".tmp/n6-generation-source-cas")
    assert load_acquisition_planner_report(fresh, cycle.acquisition_routing_report_ref) == (
        persisted_report
    )
    assert cycle.counterexample.diagnostic.code == (
        "n6.acquisition.n7_execution_scope_not_established"
    )
    assert (
        validate_persisted_data_requirement_compilation_report(
            controller._source_repository.store,
            basis_binding,
        )
        == ()
    )
    planner_inputs = acquisition_report_inputs(persisted_report)
    assert any(
        row.role == "data_requirement_compiler_report"
        and row.artifact_id == basis_binding.compiler_report_ref.artifact_id
        for row in planner_inputs
    )


@pytest.mark.asyncio
async def test_n7_unscheduled_source_gap_stays_uncosted_candidate(
    tmp_path: Path,
    n7_complete_catalog_source: tuple[Path, Any],
) -> None:
    """An unscheduled source gap remains a candidate, without a fabricated cost."""
    from polisyos.runtime.quality.acquisition_planner import (
        bind_acquisition_planner_report,
        load_acquisition_planner_report,
    )

    source_root, catalog_source = n7_complete_catalog_source
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
        authority_scope="contract_testing",
        repo_root=source_root,
        catalog_serving_source=catalog_source,
        artifact_store=FileSystemCAS(tmp_path / ".tmp/n6-generation-source-cas"),
    )
    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)
    cycle = run.cycles[0]
    assert cycle.acquisition_routing_report_ref is not None
    assert cycle.acquisition_routing_report is not None
    assert cycle.acquisition_cost_basis_record is None
    assert cycle.acquisition_cost_basis_hash is None
    assert cycle.acquisition_receipt is None
    fresh = FileSystemCAS.open_existing_read_only(tmp_path / ".tmp/n6-generation-source-cas")
    report = load_acquisition_planner_report(fresh, cycle.acquisition_routing_report_ref)
    assert report == cycle.acquisition_routing_report
    assert report.requirement_basis_binding is not None
    assert report.requirement_basis_binding.resolution.basis_grade == "consumer_asserted"
    assert report.status == "warn"
    assert report.basis_limitation_code == "consumer_declared_basis_candidate_only"
    source_gap = generation_cycle_module._cycle_acquisition_requirement(
        cycle.grounding, cycle.value_port
    )
    assert source_gap is not None
    assert generation_cycle_module._requirement_missing_distributions(source_gap) == (
        "firm_survival",
    )
    assert len(report.acquisition_records) == 1
    assert source_gap.requirement_gap_id in report.acquisition_records[0].scenario_requirement_refs
    assert generation_cycle_module._n7_generic_fallback_source_record_matches(
        source_gap, report.acquisition_records[0]
    )
    assert report.planning_context_hash is not None
    valid_record = report.acquisition_records[0]
    malformed_duplicates = (
        valid_record.model_copy(
            update={
                "acquisition_id": valid_record.acquisition_id + ":wrong-data-family",
                "requirement_family": "policy_requirement",
            }
        ),
        valid_record.model_copy(
            update={
                "acquisition_id": valid_record.acquisition_id + ":missing-compiled-ref",
                "compiled_requirement_ref": None,
            }
        ),
        valid_record.model_copy(
            update={
                "acquisition_id": valid_record.acquisition_id + ":missing-family-ref",
                "missing_requirement_fields": tuple(
                    field
                    for field in valid_record.missing_requirement_fields
                    if field != "required_data_family:firm_survival"
                ),
            }
        ),
    )
    for malformed in malformed_duplicates:
        assert source_gap.requirement_gap_id in malformed.scenario_requirement_refs
        assert not generation_cycle_module._n7_generic_fallback_source_record_matches(
            source_gap, malformed
        )
        malformed_report = report.model_copy(
            update={
                "acquisition_records": (*report.acquisition_records, malformed),
                "planning_context_hash": None,
                "planning_binding_hash": None,
            }
        )
        malformed_report = bind_acquisition_planner_report(
            malformed_report,
            planning_context_hash=report.planning_context_hash,
        )
        malformed_cycle_payload = cycle.model_dump(mode="json")
        malformed_cycle_payload["acquisition_routing_report"] = malformed_report.model_dump(
            mode="json"
        )
        with pytest.raises(ValueError, match="acquisition_route_requirement_mismatch"):
            generation_cycle_module.GenerationCycleRecord.model_validate(malformed_cycle_payload)
    assert cycle.counterexample.diagnostic.code == (
        "n6.acquisition.n7_execution_scope_not_established"
    )


@pytest.mark.asyncio
async def test_conflicting_n7_family_declaration_is_costed_refusal(
    tmp_path: Path,
    n7_complete_catalog_source: tuple[Path, Any],
) -> None:
    from polisyos.runtime.quality.acquisition_planner import load_acquisition_planner_report

    class _ConflictingFamilyRevision:
        def __call__(self, **kwargs: Any) -> Any:
            default = kwargs["default_revision"]
            payload = dict(default.strategy_payload)
            request = dict(payload["acquisition_request"])
            request["required_data_families"] = ("other_panel",)
            payload["acquisition_request"] = request
            return default.model_copy(update={"strategy_payload": payload})

    source_root, catalog_source = n7_complete_catalog_source
    assert current_catalog_serving_source() is catalog_source
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_CostedDataGapValuePort(),
        revision_policy=_ConflictingFamilyRevision(),
        authority_scope="contract_testing",
        repo_root=source_root,
        catalog_serving_source=catalog_source,
        artifact_store=FileSystemCAS(tmp_path / ".tmp/n6-generation-source-cas"),
    )

    problem = _problem()
    run = await controller.run(problem, budget_state=_budget(), max_cycles=1)

    cycle = run.cycles[0]
    assert cycle.acquisition_routing_report is not None, cycle.counterexample.diagnostic.model_dump(
        mode="json"
    )
    request = cycle.revision_request.strategy_payload["acquisition_request"]
    assert tuple(request["required_data_families"]) == ("other_panel",)
    source_gap, source_error = generation_cycle_module._n7_cycle_source_gap(
        problem, cycle=cycle, acquisition_request=request
    )
    assert source_gap is not None
    assert source_error is None
    families, family_error = generation_cycle_module._n7_compiler_families_for_source_gap(
        problem, acquisition_request=request, source_gap=source_gap
    )
    assert families == ()
    assert family_error == "unbound_requirement_input_refused"
    basis = controller._n7_data_requirement_basis_with_report(
        problem, acquisition_request=request, cycle=cycle
    )
    assert basis.unbound_input_fields == ()
    assert basis.compilation_report.requirement_basis.basis_grade == "not_established"
    assert basis.specs == ()
    assert basis.routed_compiler_gaps == ()
    assert basis.routing_limitation_code == "unbound_requirement_input_refused"
    assert cycle.acquisition_cost_basis_record is None
    assert cycle.acquisition_routing_report.status == "blocked"
    assert cycle.acquisition_routing_report.basis_limitation_code == (
        "unbound_requirement_input_refused"
    )
    assert cycle.acquisition_routing_report.cost_estimation_status == "not_estimated"
    assert cycle.acquisition_routing_report.acquisition_records == ()
    assert cycle.acquisition_receipt is None
    assert cycle.acquisition_routing_report_ref is not None
    fresh = FileSystemCAS.open_existing_read_only(tmp_path / ".tmp/n6-generation-source-cas")
    assert load_acquisition_planner_report(fresh, cycle.acquisition_routing_report_ref) == (
        cycle.acquisition_routing_report
    )
    assert (
        generation_cycle_module.GenerationCycleRecord.model_validate(cycle.model_dump(mode="json"))
        == cycle
    )


@pytest.mark.asyncio
@_requires_owner_catalog
@pytest.mark.parametrize("native_reentry", [False, True], ids=["ordinary", "native"])
async def test_active_overlay_reentry_is_exact_direct_and_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    native_reentry: bool,
) -> None:
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.data_requirement import DataRequirementCompilationReport
    from polisyos.runtime.quality.acquisition_planner import (
        load_acquisition_planner_report,
        validate_persisted_data_requirement_compilation_report,
    )
    from polisyos.runtime.quality.substrate_registry import (
        CatalogServingSourceSelection,
        catalog_serving_source_scope,
        resolve_catalog_serving_source,
    )
    from tests._helpers.semantic_epoch_native import _real_epoch_scenario
    from tests.unit.runtime.quality.test_acquisition_executor import (
        _activate_real_epoch_scenario,
    )

    problem = _problem("ds15_active_overlay_reentry")
    source_cas_path = tmp_path / ".tmp/active-overlay-n7-cas"
    source_store = FileSystemCAS(source_cas_path)
    catalog_owner_root = (REPO_ROOT / "production_data").resolve(strict=True).parent
    selected_catalog_path = default_substrate_catalog_paths(
        REPO_ROOT,
        source_owner_root=catalog_owner_root,
    ).l1_dcat_path
    catalog_source = resolve_catalog_serving_source(
        REPO_ROOT,
        selection=CatalogServingSourceSelection(
            snapshot_root=selected_catalog_path.parent,
            source_owner_root=catalog_owner_root,
            catalog_run_profile="prod_full",
            database_relative_path=Path(selected_catalog_path.name),
        ),
        requested_profile="prod_full",
    )
    with catalog_serving_source_scope(catalog_source):
        controller = GenerationCycleController(
            generation_port=_CgfGenerationPort(target_world_slots=("cells.distress_score",)),
            value_port=_OverlayDataGapValuePort(),
            authority_scope="contract_testing",
            repo_root=REPO_ROOT,
            artifact_store=source_store,
            catalog_serving_source=catalog_source,
        )
        source_run = await controller.run(problem, budget_state=_budget(), max_cycles=1)
    source_cycle = source_run.cycles[0]
    assert source_cycle.acquisition_routing_report is not None, (
        source_cycle.counterexample.diagnostic.model_dump(mode="json")
    )
    assert source_cycle.acquisition_routing_report_ref is not None
    source_gap = source_cycle.value_port.acquisition_requirement
    assert source_gap is not None
    assert source_gap.metadata["availability"]["variable_id"] == "cells.distress_score"

    fresh_source_store = FileSystemCAS.open_existing_read_only(source_cas_path)
    persisted_report = load_acquisition_planner_report(
        fresh_source_store,
        source_cycle.acquisition_routing_report_ref,
    )
    assert persisted_report == source_cycle.acquisition_routing_report
    basis_binding = persisted_report.requirement_basis_binding
    assert basis_binding is not None
    assert (
        validate_persisted_data_requirement_compilation_report(
            fresh_source_store,
            basis_binding,
            require_selected_writer_profile=True,
        )
        == ()
    )
    compiler_report = DataRequirementCompilationReport.model_validate(
        load_core_json_artifact(fresh_source_store, basis_binding.compiler_report_ref)
    )
    assert compiler_report.scenario_id == problem.design_problem_id
    matching_records = tuple(
        row
        for row in persisted_report.acquisition_records
        if source_gap.requirement_gap_id in row.scenario_requirement_refs
    )
    assert len(matching_records) == 1
    distress_record = matching_records[0]
    assert distress_record.compiled_requirement_ref is not None
    matching_specs = tuple(
        spec
        for spec in compiler_report.specs
        if spec.requirement_id == distress_record.compiled_requirement_ref
    )
    assert len(matching_specs) == 1
    assert distress_record.missing_requirement_fields == (
        "required_data_family:cells.distress_score",
        *(f"mandatory_facet:{facet}" for facet in matching_specs[0].mandatory_facets),
    )
    assert matching_specs[0].required_data_families == ("cells.distress_score",)
    assert source_cycle.acquisition_receipt is None

    scenario = _real_epoch_scenario(tmp_path / "epoch")
    _production, activated = _activate_real_epoch_scenario(scenario)
    observation_projection = scenario.overlay.read_activated_semantic_epoch_observations(
        receipt_ref=activated.receipt_ref,
        artifact_store=scenario.store,
        passport=scenario.passport,
        authority=scenario.authority,
    )
    progress_reads = []
    current_checks = []
    reentry_args: dict[str, Any] = {}
    coordinator = progress = None
    if native_reentry:
        from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
        from polisyos.runtime.quality import acquisition_world_growth
        from polisyos.runtime.quality.acquisition_route_loop import AcquisitionRouteLoop
        from polisyos.runtime.quality.generic_simulation_admission import (
            GenericCycleNativeWorldContextHandoffV1,
        )
        from polisyos.runtime.quality.native_source_reentry_history import (
            NativeSourceReentryCoordinator,
            NativeSourceReentryProgress,
        )

        service = object.__new__(ControlPlaneService)
        job = SimpleNamespace(
            kind="acquisition", state="running", run_id=source_run.run_id, job_id="native-action"
        )
        scope = SimpleNamespace(status="established", tenant_id="tenant", cell_id="cell")
        service._control_store = SimpleNamespace(
            current_execution_job_admission=lambda: SimpleNamespace(job=job, scope=scope)
        )
        service._artifact_store = source_store
        service._acquisition_route_sink = None
        service._diagnostic_event_log = None
        collection_ref = source_cycle.acquisition_routing_report_ref
        closure = SimpleNamespace(
            route_id="native-route",
            generation_run=source_run,
            source_cycle=source_cycle,
            route_source_cycle=source_cycle,
            design_problem_basis=problem,
            cost_basis_record=source_cycle.acquisition_cost_basis_record,
            planner_report=persisted_report,
            native_derivation_leaf_scope=object(),
        )
        monkeypatch.setattr(
            AcquisitionRouteLoop, "resolve_current_route", lambda *_args, **_kwargs: closure
        )
        monkeypatch.setattr(
            acquisition_world_growth,
            "verify_native_derivation_reentry_collection",
            lambda *_args, **_kwargs: source_gap,
        )
        context = SimpleNamespace(world_model_record=source_cycle.simulation.world_model_record)
        handoff = GenericCycleNativeWorldContextHandoffV1.model_construct(context=context)
        controller._cycle_substrate_context = context
        controller._generic_cycle_simulation_handoff = handoff
        coordinator = object.__new__(NativeSourceReentryCoordinator)
        coordinator.bridge = SimpleNamespace(_source_control_service=service)
        coordinator.handoff = handoff
        coordinator.collection_ref = collection_ref
        progress = NativeSourceReentryProgress()

        def read_progress(owner):
            progress_reads.append(owner)
            return progress

        monkeypatch.setattr(NativeSourceReentryCoordinator, "progress", read_progress)
        monkeypatch.setattr(
            NativeSourceReentryCoordinator, "_current", lambda owner: current_checks.append(owner)
        )
        reentry_args = {
            "source_control_service": service,
            "action_route_id": closure.route_id,
            "native_input_collection_ref": collection_ref,
            "native_reentry_coordinator": coordinator,
        }

    cycles_started = []

    class ReachedNativeCycleEngineError(Exception):
        pass

    async def direct_cycle(state: dict[str, Any]) -> dict[str, Any]:
        cycle_index = state["cycle_index"]
        assert state["problem"] is problem
        assert state["stable_design_problem_ref"] == source_run.design_problem_ref
        assert state["candidate_scenario_origin_source_ref"] is None
        assert state["candidate_scenario_proposal_reissue"] is None
        assert state["native_reentry_coordinator"] is coordinator
        assert state["native_reentry_progress"] is progress
        assert cycle_index == source_cycle.cycle_index + 1
        assert state["previous_cycle"] is source_cycle
        value_port_override = state["value_port_override"]
        cycles_started.append(cycle_index)
        if native_reentry:
            assert value_port_override is None
            assert current_checks == [coordinator]
            assert progress_reads == [coordinator]
            raise ReachedNativeCycleEngineError
        assert isinstance(
            value_port_override,
            generation_cycle_module._DefaultSimulationBoundFoundryValuePort,
        )
        assert isinstance(value_port_override.owner_gateway, RealValueOwnerGateway)
        assert (
            value_port_override.owner_gateway.catalog_overlay_path == scenario.overlay.overlay_path
        )
        return {
            **state,
            "cycle": source_cycle.model_copy(update={"cycle_index": cycle_index}),
            "candidate_summaries": tuple(
                row.model_copy(update={"cycle_index": cycle_index})
                for row in source_run.candidate_summaries
            ),
        }

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("legacy_or_world_write_reentry_path_called")

    monkeypatch.setattr(controller._engine, "run_async", direct_cycle)
    monkeypatch.setattr(controller, "run", forbidden)
    monkeypatch.setattr(controller, "_reenter_cycle_after_n7_acquisition", forbidden)
    monkeypatch.setattr(controller, "_run_n7_acquisition_if_requested", forbidden)
    monkeypatch.setattr(generation_cycle_module, "run_acquisition_closed_loop", forbidden)
    selected_catalog_files = (scenario.authority.baseline_path, scenario.overlay.overlay_path)
    catalog_before = tuple(
        hashlib.sha256(path.read_bytes()).digest() for path in selected_catalog_files
    )

    reentry = controller.reenter_after_active_acquisition_overlay(
        original_run=source_run,
        source_cycle=source_cycle,
        problem=problem,
        overlay_receipt=activated,
        observation_projection=observation_projection,
        baseline_path=scenario.authority.baseline_path,
        overlay_path=scenario.overlay.overlay_path,
        budget_state=_budget(),
        **reentry_args,
    )

    if native_reentry:
        with pytest.raises(ReachedNativeCycleEngineError):
            await reentry
        assert cycles_started == [source_cycle.cycle_index + 1]
        return

    receipt = await reentry
    assert not progress_reads
    assert isinstance(receipt, AcquisitionOverlayReentryReceipt)
    assert cycles_started == [source_cycle.cycle_index + 1]
    assert receipt.source_run_id == source_run.run_id
    assert receipt.source_candidate_ref == source_cycle.selected_candidate_ref
    assert receipt.overlay_receipt_ref == str(activated.receipt_ref.artifact_id)
    assert receipt.overlay_receipt_content_hash == activated.receipt_content_hash
    assert receipt.epoch_id == activated.epoch_id
    assert receipt.passport_id == activated.passport_id
    assert receipt.overlay_path == scenario.overlay.overlay_path.as_posix()
    assert receipt.new_cycle.cycle_index == source_cycle.cycle_index + 1
    assert source_run.cycles == (source_cycle,)
    assert tuple(hashlib.sha256(path.read_bytes()).digest() for path in selected_catalog_files) == (
        catalog_before
    )

    from tests.unit.runtime.quality.test_value_gate import (
        _candidate as _value_gate_candidate,
    )
    from tests.unit.runtime.quality.test_value_gate import (
        _non_simulation_execution_context,
    )
    from tests.unit.runtime.quality.test_value_gate import (
        _problem as _value_gate_problem,
    )
    from tests.unit.runtime.quality.test_value_gate import (
        _world_record as _value_gate_world_record,
    )

    stale_context = _non_simulation_execution_context(
        mode="deployment",
        candidate=_value_gate_candidate(),
        world=_value_gate_world_record(),
        problem=_value_gate_problem("value_gate_problem"),
    )

    class ForbiddenOwnerGateway:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"stale_context_reached_owner:{name}")

    stale_controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(target_world_slots=("cells.distress_score",)),
        value_port=generation_cycle_module.FoundryValuePort(
            evaluation_context=stale_context,
            owner_gateway=ForbiddenOwnerGateway(),
        ),
    )
    monkeypatch.setattr(stale_controller, "_run_cycle", forbidden)
    with pytest.raises(
        GenerationCycleError,
        match="acquisition_reentry_evaluation_context_rebinding_required",
    ):
        await stale_controller.reenter_after_active_acquisition_overlay(
            original_run=source_run,
            source_cycle=source_cycle,
            problem=problem,
            overlay_receipt=activated,
            observation_projection=observation_projection,
            baseline_path=scenario.authority.baseline_path,
            overlay_path=scenario.overlay.overlay_path,
            budget_state=_budget(),
        )


@pytest.mark.asyncio
async def test_active_overlay_reentry_rejects_binding_and_trace_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    n7_complete_catalog_source: tuple[Path, Any],
) -> None:
    import duckdb

    from tests._helpers.semantic_epoch_native import _real_epoch_scenario
    from tests.unit.runtime.quality.test_acquisition_executor import (
        _activate_real_epoch_scenario,
    )

    problem = _problem("ds15_overlay_reentry_mutations")
    source_root, catalog_source = n7_complete_catalog_source
    source_store = FileSystemCAS(tmp_path / ".tmp/active-overlay-n7-cas")
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(target_world_slots=("cells.distress_score",)),
        value_port=_OverlayDataGapValuePort(),
        authority_scope="contract_testing",
        repo_root=source_root,
        catalog_serving_source=catalog_source,
        artifact_store=source_store,
    )
    source_run = await controller.run(problem, budget_state=_budget(), max_cycles=1)
    source_cycle = source_run.cycles[0]
    assert source_cycle.acquisition_routing_report_ref is not None
    scenario = _real_epoch_scenario(tmp_path / "epoch-a")
    _production, activated = _activate_real_epoch_scenario(scenario)
    observation_projection = scenario.overlay.read_activated_semantic_epoch_observations(
        receipt_ref=activated.receipt_ref,
        artifact_store=scenario.store,
        passport=scenario.passport,
        authority=scenario.authority,
    )

    async def forbidden_cycle(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("reentry_cycle_called_for_mismatched_owner_state")

    monkeypatch.setattr(controller, "_run_cycle", forbidden_cycle)
    arguments = {
        "original_run": source_run,
        "source_cycle": source_cycle,
        "problem": problem,
        "overlay_receipt": activated,
        "observation_projection": observation_projection,
        "baseline_path": scenario.authority.baseline_path,
        "overlay_path": scenario.overlay.overlay_path,
        "budget_state": _budget(),
    }

    with pytest.raises(
        GenerationCycleError,
        match="acquisition_reentry_case_binding_mismatch",
    ):
        await controller.reenter_after_active_acquisition_overlay(
            **{**arguments, "problem": _problem("another_case")}
        )

    mismatched_run = await GenerationCycleController(
        generation_port=_CgfGenerationPort(target_world_slots=("administrative_tax_receipts",)),
        value_port=_CostedDataGapValuePort(),
        authority_scope="contract_testing",
        repo_root=source_root,
        catalog_serving_source=catalog_source,
        artifact_store=source_store,
    ).run(problem, budget_state=_budget(), max_cycles=1)
    (mismatched_cycle,) = mismatched_run.cycles
    assert mismatched_cycle.acquisition_routing_report_ref is not None
    with pytest.raises(
        GenerationCycleError,
        match="acquisition_reentry_requirement_overlay_mismatch",
    ):
        await controller.reenter_after_active_acquisition_overlay(
            **{
                **arguments,
                "original_run": mismatched_run,
                "source_cycle": mismatched_cycle,
            }
        )

    with pytest.raises(
        GenerationCycleError,
        match="acquisition_reentry_activation_receipt_mismatch",
    ):
        await controller.reenter_after_active_acquisition_overlay(
            **{
                **arguments,
                "overlay_receipt": activated.model_copy(
                    update={"epoch_id": activated.epoch_id + 1}
                ),
            }
        )

    with pytest.raises(
        GenerationCycleError,
        match="acquisition_reentry_overlay_binding_mismatch",
    ):
        await controller.reenter_after_active_acquisition_overlay(
            **{**arguments, "overlay_path": tmp_path / "overlay-b.duckdb"}
        )

    selected_source = ArtifactRef(
        artifact_id="sha256:" + "e" * 64,
        kind="runtime.quality.n4_candidate_scenario_source",
        media_type="application/json",
    )
    reentry_controller = GenerationCycleController(
        authority_scope="contract_testing", repo_root=source_root, artifact_store=source_store
    )
    monkeypatch.setattr(reentry_controller, "_run_cycle", forbidden_cycle)
    monkeypatch.setattr(
        reentry_controller,
        "_candidate_simulation_handoff",
        SimpleNamespace(run_id=source_run.run_id, tenant_id="test-tenant", cell_id="test-cell"),
    )

    def with_prior_context(context_ref: ArtifactRef | None) -> dict[str, Any]:
        simulation = source_cycle.simulation.model_copy(
            update={
                "candidate_simulation_context_job_ref": context_ref,
                "diagnostics": {
                    "candidate_simulation_n4_source_selected_ref": selected_source.model_dump(
                        mode="json"
                    )
                },
            }
        )
        selected_cycle = source_cycle.model_copy(update={"simulation": simulation})
        return {
            **arguments,
            "original_run": source_run.model_copy(update={"cycles": (selected_cycle,)}),
            "source_cycle": selected_cycle,
        }

    prior_context = ArtifactRef(
        artifact_id="sha256:" + "f" * 64,
        kind="runtime.quality.cycle_substrate_context_job",
        media_type="application/json",
    )
    # A fresh controller must read the exact selected N4 source from its owner
    # store. Missing selected bytes and missing prior context fail separately.
    with pytest.raises(FileNotFoundError, match=r"e{64}"):
        await reentry_controller.reenter_after_active_acquisition_overlay(
            **with_prior_context(prior_context)
        )
    with pytest.raises(
        GenerationCycleError, match="acquisition_reentry_prior_evaluation_owner_missing"
    ):
        await reentry_controller.reenter_after_active_acquisition_overlay(
            **with_prior_context(None)
        )

    connection = duckdb.connect(str(scenario.overlay.overlay_path))
    try:
        connection.execute(
            "DELETE FROM acquisition_semantic_receipts "
            "WHERE receipt_kind = 'epoch.activated_overlay_admission_receipt'"
        )
    finally:
        connection.close()
    with pytest.raises(
        GenerationCycleError,
        match="acquisition_reentry_post_epoch_trace_missing",
    ):
        await controller.reenter_after_active_acquisition_overlay(**arguments)


@pytest.mark.asyncio
async def test_honest_single_cycle_acquisition_terminal_validates() -> None:
    """A coherent one-cycle terminal is not a missing positive denominator."""

    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
        repo_root=REPO_ROOT,
    )

    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)

    assert len(run.cycles) == 1
    assert run.cycles[0].terminal_kind == "acquisition_required"
    assert validate_generation_cycle_candidate_run(run) == ()
    strict_issue_codes = {
        issue["code"] for issue in validate_generation_cycle_run(run, repo_root=REPO_ROOT)
    }
    assert "strangle_receipt_currentness_not_established" in strict_issue_codes
    assert "single_pass_fixture_survives_as_production_cycle" not in strict_issue_codes


@pytest.mark.asyncio
async def test_fabricated_single_cycle_unreachable_terminal_combination_is_red() -> None:
    """A supported terminal label cannot override the real stage state."""

    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
    )
    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)
    fabricated_cycle = run.cycles[0].model_copy(update={"terminal_kind": "frontier_stable"})
    fabricated_run = run.model_copy(update={"cycles": (fabricated_cycle,)})

    issue_codes = {
        str(issue.get("code")) for issue in validate_generation_cycle_run(fabricated_run)
    }

    assert "incoherent_single_terminal_state" in issue_codes


@pytest.mark.asyncio
async def test_empty_completed_cycle_run_is_red() -> None:
    """The one-directional relaxation still requires a non-empty denominator."""

    run = await GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
    ).run(_problem(), budget_state=_budget(), max_cycles=1)

    empty = run.model_copy(update={"cycles": ()})
    issue_codes = {str(issue.get("code")) for issue in validate_generation_cycle_run(empty)}

    assert "cycle_denominator_empty" in issue_codes


def test_every_promotion_input_is_preceded_by_produce_persist_and_fresh_resolve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    events: list[str] = []
    original_gate = runtime.open_world_authority.prepare_verified_projection
    original_n9 = promotion_sequence_module._run_canonical_promotion_sequence_with_owner_gate

    def prepare_gate(**kwargs: Any) -> Any:
        events.append("fresh_resolve_vector")
        return original_gate(**kwargs)

    def run_n9(*args: Any, **kwargs: Any) -> Any:
        events.append("n9")
        return original_n9(*args, **kwargs)

    monkeypatch.setattr(
        runtime.open_world_authority,
        "prepare_verified_projection",
        prepare_gate,
    )
    monkeypatch.setattr(
        promotion_sequence_module,
        "_run_canonical_promotion_sequence_with_owner_gate",
        run_n9,
    )
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    summary = _open_world_summary()
    problem = _problem(f"open_world_ordered_gate_{uuid4().hex}")
    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(summary,),
    )
    events.clear()
    observation = CanonicalN9PromotionPort(
        promotion_runtime=runtime,
        epoch_n9_evidence_resolver=runtime.epoch_n9_evidence_resolver,
        repo_root=REPO_ROOT,
    )(
        admitted_batch=admitted_batch,
        problem=problem,
        deployment_identity=_canonical_loaded_deployment_identity(),
    )

    assert observation.status == "not_promoted"
    assert observation.reason == "confidence_ledger_refused:n6_census_issuer_not_appointed"
    assert observation.certified_candidate_ids == ()
    assert observation.receipts == ()
    assert "n9" not in events

    # The production call stops before the ledger opens. The isolated replay
    # still has to reopen the stored vector before the verification runner.
    events.clear()
    verification_runner = (
        promotion_sequence_module._run_canonical_promotion_sequence_for_verification
    )

    def verify_n9(*args: Any, **kwargs: Any) -> Any:
        events.append("verification_n9")
        return verification_runner(*args, **kwargs)

    monkeypatch.setattr(
        promotion_sequence_module, "_run_canonical_promotion_sequence_for_verification", verify_n9
    )
    receipt, _session = _verify_open_world_batch(runtime, problem, admitted_batch, tmp_path)
    assert events == ["fresh_resolve_vector", "verification_n9"]
    gate = receipt.owner_projection.open_world_gate
    assert gate is not None
    assert gate.status == "not_established"
    assert "open_world_risk:deployment_scope_not_established" in receipt.refusal_reasons


def _verify_open_world_batch(
    runtime: PromotionRuntime,
    problem: DesignProblem,
    admitted: core_contracts.PersistedPreN9AdmittedCandidateBatch,
    tmp_path: Path,
) -> tuple[CanonicalPromotionReceipt, confidence_ledger_module.ConfidenceLedgerSession]:
    """Replay the real batch projections in an isolated, non-authority ledger."""
    port = CanonicalN9PromotionPort(promotion_runtime=runtime, repo_root=REPO_ROOT)
    factory = contract._OneShotVerificationSessionFactory(REPO_ROOT, tmp_path / "isolated-n9")
    session = factory(problem, ())
    assert not session.is_authority_session
    observation = port._replay_admitted_batch_for_verification(
        admitted_batch=admitted,
        problem=problem,
        confidence_ledger_session=session,
    )
    assert observation.status == "not_promoted"
    assert observation.certified_candidate_ids == ()
    assert observation.reason == "verification_n9_sequence_non_consumer", observation.reason
    (raw,) = observation.receipts
    receipt = CanonicalPromotionReceipt.model_validate(raw)
    assert receipt.confidence_ledger_projection.authority_provenance == "verification"
    assert receipt.non_promotable_reason == "verification_only_replay"
    assert not receipt.promoted and not receipt.consumer_promotable
    assert validate_canonical_promotion_receipt(receipt) == (
        {"code": "confidence_ledger_authority_provenance_invalid"},
    )
    return receipt, session


def _run_open_world_n9_case(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[
    PromotionRuntime,
    DesignProblem,
    CandidateSummary,
    CanonicalPromotionReceipt,
    confidence_ledger_module.ConfidenceLedgerSession,
]:
    monkeypatch.setattr(
        promotion_sequence_module,
        "_legacy_policy_promotion_callers",
        lambda repo_root: (),
    )
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem(f"open_world_replay_{tmp_path.name}_{uuid4().hex}")
    summary = _open_world_summary()
    admitted_batch = _positive_epoch_admitted_batch(
        runtime=runtime,
        problem=problem,
        summaries=(summary,),
    )
    receipt, session = _verify_open_world_batch(runtime, problem, admitted_batch, tmp_path)
    return runtime, problem, summary, receipt, session


def test_offline_replay_recomputes_open_world_vector_and_verifier_provenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, problem, summary, receipt, session = _run_open_world_n9_case(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
    )
    fresh_store = FileSystemCAS(tmp_path / "cas")
    fresh_resolver = OpenWorldRiskVectorArtifactRepository(store=fresh_store)
    fresh_epoch_resolver = PromotionRuntime(
        store=fresh_store,
        completed_epoch_batches=DecisionValidityService(fresh_store),
    ).epoch_n9_evidence_resolver

    issues = promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        receipt,
        repo_root=REPO_ROOT,
        confidence_ledger_session=session,
        candidate_summary=summary,
        design_problem=problem,
        open_world_resolver=fresh_resolver,
        epoch_validity_resolver=fresh_epoch_resolver,
    )

    assert issues == ()
    assert runtime.resolver is not fresh_resolver


def test_offline_replay_rejects_missing_or_mutated_epoch_gate_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, problem, summary, receipt, session = _run_open_world_n9_case(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
    )

    missing = promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        receipt,
        repo_root=REPO_ROOT,
        confidence_ledger_session=session,
        candidate_summary=summary,
        design_problem=problem,
        open_world_resolver=runtime.resolver,
    )
    assert "epoch_validity_resolver_not_established" in {issue["code"] for issue in missing}

    projection = receipt.owner_projection.epoch_validity_projection
    assert projection is not None
    gate_blob, _ = runtime.store._paths(projection.gate_receipt_ref.artifact_id)
    gate_blob.write_bytes(b'{"forged":"gate"}')

    rejected = promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        receipt,
        repo_root=REPO_ROOT,
        confidence_ledger_session=session,
        candidate_summary=summary,
        design_problem=problem,
        open_world_resolver=runtime.resolver,
        epoch_validity_resolver=runtime.epoch_n9_evidence_resolver,
    )

    assert "epoch_validity_gate_evidence_unresolved" in {issue["code"] for issue in rejected}


@pytest.mark.asyncio
async def test_generation_run_carries_epoch_owner_into_decision_front_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Losing the owned resolver at the run boundary must fail even on a refusal."""

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    original_apply = generation_cycle_module._apply_promotion_to_summaries
    received_resolvers: list[object] = []

    def apply_with_replay(*args: Any, **kwargs: Any) -> list[CandidateSummary]:
        received_resolvers.append(kwargs.get("epoch_validity_resolver"))
        return original_apply(*args, **kwargs)

    monkeypatch.setattr(
        generation_cycle_module,
        "_apply_promotion_to_summaries",
        apply_with_replay,
    )
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
        promotion_runtime=runtime,
        repo_root=REPO_ROOT,
    )
    run = await controller.run(
        _problem("epoch_owner_decision_front_bridge"),
        budget_state=_budget(),
        max_cycles=1,
    )

    assert received_resolvers == [runtime.epoch_n9_evidence_resolver], (
        "epoch_owner_forwarding_missing_at_generation_run"
    )
    stored = runtime.store.put_json(
        run.model_dump(mode="json"),
        ArtifactWriteOptions(kind="test.generation_cycle_run", media_type="application/json"),
        canon.CanonSpec(forbid_floats=False),
    )
    replayed = GenerationCycleRun.model_validate(
        canon.from_canonical_bytes(runtime.store.get_bytes(stored.artifact_id))
    )
    assert replayed.fronts.decision.candidate_ids == ()
    assert replayed.promotion_port.status == "not_promoted"
    assert replayed.cycles
    assert replayed.candidate_summaries
    assert replayed.promotion_port.reason == (
        "generation_cycle_n6_census_not_established:n6_census_issuer_not_appointed"
    )


@pytest.mark.parametrize("epoch_evidence", ["valid", "missing_resolver", "corrupted_artifact"])
def test_decision_front_replays_epoch_owner_and_preserves_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    epoch_evidence: str,
) -> None:
    """Certification markers cannot replace fresh epoch evidence or erase refusals."""

    runtime, problem, summary, receipt, session = _run_open_world_n9_case(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
    )
    stored = runtime.store.put_json(
        receipt.model_dump(mode="json"),
        ArtifactWriteOptions(kind="test.n9_promotion_receipt", media_type="application/json"),
        canon.CanonSpec(forbid_floats=False),
    )
    payload = canon.from_canonical_bytes(runtime.store.get_bytes(stored.artifact_id))
    promotion = PromotionPortObservation(
        status="certified_current_valid",
        certified_candidate_ids=(summary.candidate_id,),
        receipts=(payload,),
    )
    if epoch_evidence == "corrupted_artifact":
        projection = receipt.owner_projection.epoch_validity_projection
        assert projection is not None
        gate_blob, _ = runtime.store._paths(projection.gate_receipt_ref.artifact_id)
        gate_blob.write_bytes(b'{"epoch_gate_marker":"retained_without_owner_evidence"}')
    original_validate = promotion_sequence_module.validate_canonical_promotion_receipt
    replay_issues: list[tuple[dict[str, Any], ...]] = []

    def validate_with_owner(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], ...]:
        issues = original_validate(*args, **kwargs)
        assert issues == ({"code": "confidence_ledger_authority_provenance_invalid"},)
        replay_issues.append(
            promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
                *args, repo_root=REPO_ROOT, confidence_ledger_session=session, **kwargs
            )
        )
        return issues

    monkeypatch.setattr(
        promotion_sequence_module,
        "validate_canonical_promotion_receipt",
        validate_with_owner,
    )
    result = _apply_promotion_to_summaries(
        (summary,),
        promotion,
        problem=problem,
        open_world_resolver=runtime.resolver,
        epoch_validity_resolver=(
            None if epoch_evidence == "missing_resolver" else runtime.epoch_n9_evidence_resolver
        ),
    )

    assert len(replay_issues) == 1
    codes = {issue["code"] for issue in replay_issues[0]}
    if epoch_evidence == "valid":
        assert replay_issues[0] == (), "epoch_owner_replay_is_not_clean"
    elif epoch_evidence == "missing_resolver":
        assert "epoch_validity_resolver_not_established" in codes
    else:
        assert "epoch_validity_gate_evidence_unresolved" in codes
    assert result == [summary]
    assert _derive_fronts(tuple(result)).decision.candidate_ids == ()
    assert payload["promoted"] is False
    assert payload["refusal_reasons"] == list(receipt.refusal_reasons)


def test_fresh_process_replay_rejects_deleted_or_mutated_open_world_vector(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, problem, summary, receipt, session = _run_open_world_n9_case(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
    )
    missing_resolver = OpenWorldRiskVectorArtifactRepository(
        store=FileSystemCAS(tmp_path / "empty-cas")
    )

    issues = promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        receipt,
        repo_root=REPO_ROOT,
        confidence_ledger_session=session,
        candidate_summary=summary,
        design_problem=problem,
        open_world_resolver=missing_resolver,
    )

    assert "open_world_vector_unresolved" in {row["code"] for row in issues}

    gate = receipt.owner_projection.open_world_gate
    assert gate is not None
    blob_file, _ = runtime.store._paths(gate.vector_artifact_ref.artifact_id)
    blob_file.write_bytes(b"corrupted-open-world-vector")
    corrupted_issues = (
        promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
            receipt,
            repo_root=REPO_ROOT,
            confidence_ledger_session=session,
            candidate_summary=summary,
            design_problem=problem,
            open_world_resolver=OpenWorldRiskVectorArtifactRepository(
                store=FileSystemCAS(tmp_path / "cas")
            ),
        )
    )
    assert {row["code"] for row in corrupted_issues} & {
        "open_world_vector_unresolved",
        "open_world_vector_content_mismatch",
    }


def test_remove_vector_keep_gate_markers_fails_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, problem, summary, receipt, session = _run_open_world_n9_case(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
    )
    gate = receipt.owner_projection.open_world_gate
    assert gate is not None

    issues = promotion_sequence_module._validate_canonical_promotion_receipt_for_verification(
        receipt,
        repo_root=REPO_ROOT,
        confidence_ledger_session=session,
        candidate_summary=summary,
        design_problem=problem,
        open_world_resolver=OpenWorldRiskVectorArtifactRepository(
            store=FileSystemCAS(tmp_path / "markers-only-cas")
        ),
    )

    assert receipt.owner_projection.open_world_gate == gate
    assert "open_world_vector_unresolved" in {row["code"] for row in issues}


@pytest.mark.asyncio
async def test_value_gap_for_another_candidate_cannot_be_routed() -> None:
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_TransplantedWorldKnowledgeGapValuePort(),
    )

    with pytest.raises(ValueError, match="cycle_stage_candidate_mismatch"):
        await controller.run(_problem(), budget_state=_budget(), max_cycles=1)


@pytest.mark.asyncio
async def test_value_data_gap_cannot_repoint_same_candidate_content() -> None:
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_RepointedDataGapValuePort(),
    )

    with pytest.raises(
        ValueError,
        match="cycle_acquisition_candidate_binding_mismatch",
    ):
        await controller.run(_problem(), budget_state=_budget(), max_cycles=1)


@pytest.mark.asyncio
async def test_typed_value_world_knowledge_gap_routes_without_renaming_blocker(
    tmp_path: Path,
) -> None:
    await _assert_world_knowledge_gap_route(tmp_path, preserve=False)


@pytest.mark.asyncio
async def test_world_knowledge_gap_preserves_unbound_routing_refusal(tmp_path: Path) -> None:
    await _assert_world_knowledge_gap_route(tmp_path, preserve=True)


async def _assert_world_knowledge_gap_route(tmp_path: Path, *, preserve: bool) -> None:
    from polisyos.runtime.quality.acquisition_planner import load_acquisition_planner_report

    store = FileSystemCAS(tmp_path / "knowledge-gap") if preserve else None
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_WorldKnowledgeGapValuePort(),
        artifact_store=store,
        authority_scope="contract_testing" if preserve else "production",
    )

    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)
    cycle = run.cycles[0]

    assert cycle.value_port.authority_blockers == ("treatment_assignment_not_owner_derived",)
    assert cycle.terminal_kind == "acquisition_required"
    assert cycle.revision_request.revision_strategy == "acquire_or_elicit"
    acquisition = cycle.revision_request.strategy_payload["acquisition_request"]
    assert acquisition["requirement_gap"]["requirement_gap_id"] == (
        "requirement-gap:data_requirement:value-input-world-knowledge"
    )
    assert acquisition["requirement_gap"]["metadata"]["satisfaction_status"] == "unsatisfied"
    assert cycle.acquisition_receipt is None
    if store is None:
        assert cycle.acquisition_routing_report is None
        assert cycle.acquisition_routing_report_ref is None
        assert cycle.counterexample.diagnostic.code == (
            "n6.acquisition.n7_compiler_report_persistence_unavailable"
        )
        return
    assert cycle.acquisition_routing_report is not None
    assert cycle.acquisition_routing_report_ref is not None
    assert (
        load_acquisition_planner_report(
            FileSystemCAS(tmp_path / "knowledge-gap"), cycle.acquisition_routing_report_ref
        )
        == cycle.acquisition_routing_report
    )
    assert cycle.acquisition_routing_report.status == "blocked"
    assert cycle.acquisition_routing_report.basis_limitation_code == (
        "unbound_requirement_input_refused"
    )
    assert cycle.acquisition_routing_report.cost_estimation_status == "not_estimated"
    assert cycle.acquisition_routing_report.acquisition_records == ()


@pytest.mark.asyncio
async def test_canonical_n7_route_attaches_exact_owner_cost_basis(
    tmp_path: Path,
    n7_complete_catalog_source: tuple[Path, Any],
) -> None:
    """A source-bound typed gap keeps its compiled plan and exact cost basis."""

    source_root, catalog_source = n7_complete_catalog_source
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(target_world_slots=("administrative_tax_receipts",)),
        value_port=_CostedDataGapValuePort(),
        authority_scope="contract_testing",
        repo_root=source_root,
        catalog_serving_source=catalog_source,
        artifact_store=FileSystemCAS(tmp_path / "cost-basis"),
    )

    run = await controller.run(_problem(), budget_state=_budget(), max_cycles=1)

    cycle = run.cycles[0]
    assert cycle.acquisition_routing_report is not None
    assert cycle.acquisition_routing_report_ref is not None
    assert cycle.acquisition_cost_basis_record is not None
    cost = cycle.acquisition_cost_basis_record
    assert cost.missing_distribution == "administrative_tax_receipts"
    assert (
        cost.strategy
        == cycle.acquisition_routing_report.acquisition_records[0].recommended_strategy
    )
    assert cost.schedule_content_hash == (
        "sha256:258c2dd22214b8a3bf9157cb6ad186b6320317b526d2f951098bd72ead9328d3"
    )
    assert cycle.acquisition_cost_basis_hash == cost.record_content_hash
    assert cycle.acquisition_routing_report.requirement_basis_binding is not None
    assert cycle.acquisition_routing_report.requirement_basis_binding.compiler_report_ref


@pytest.mark.asyncio
async def test_k_sim_does_not_shrink_k_world() -> None:
    with pytest.raises(ValueError, match="k_sim_must_not_shrink_k_world"):
        _ShrinkingSimulationPort()(
            candidate=_Candidate(
                candidate_id="candidate_bad_sim",
                atom=_Atom("candidate_bad_sim", "sha256:" + "7" * 64),
                diversity_key=("grant", "firms", "sim", "bad"),
            ),
            problem=_problem(),
            cycle_index=0,
        )


@pytest.mark.asyncio
async def test_generation_cycle_contract_mutations_turn_red(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    census_count = 0
    collect_census = generation_cycle_module._collect_strangle_source_census

    def count_census(repo_root: Path) -> Any:
        nonlocal census_count
        census_count += 1
        return collect_census(repo_root)

    monkeypatch.setattr(
        generation_cycle_module,
        "_collect_strangle_source_census",
        count_census,
    )
    try:
        payload, replay_context = await contract._build_live_payload_in_verification_namespace(
            REPO_ROOT,
            state_root=tmp_path,
        )
    except contract._N6VerificationReplayUnavailableError as unavailable:
        # Preserve the two-cycle/12-mutation proof when the owner issues N9. The
        # current head has no appointed N9 issuer, so the honest result is a
        # typed UNRUN with zero callback/session activity, never synthetic green.
        measurement = unavailable.measurement
        if unavailable.code != "n9_final_problem_session_not_reached":
            pytest.fail(f"unexpected unavailable replay code: {unavailable.code}")
        assert measurement["status"] == "UNRUN"
        assert measurement["callback_attempt_count"] == 0
        assert measurement["session_open_count"] == 0
        assert measurement["n6_gate_observation"]["deployment_identity_status"] == "established"
        assert measurement["n6_gate_observation"]["promotion_port_reason"].startswith(
            "generation_cycle_n6_census_not_established:"
        )
        assert measurement["selector_denominator"]["n6_cycles"] > 0
        assert measurement["selector_denominator"]["n6_candidate_summaries"] > 0
        assert measurement["selector_denominator"]["n9_callback_attempt_count"] == 0
        assert measurement["selector_denominator"]["n9_candidate_summaries"] is None
        assert measurement["selector_denominator"]["candidate_ids"] is None
        assert measurement["selector_denominator"]["receipt_candidate_denominator_matches"] is None
        assert measurement["selector_denominator"]["comparison_admissions"] is None
        assert measurement["predicate_basis"]["final_problem_binding"].startswith("not_reached:")
        assert "N9 callback was not reached" in measurement["predicate"]
        return

    # The isolated callback can exercise all mutations without an appointed
    # production issuer. Neither validation pass may invent a source census.
    unappointed = replay_context.run.strangle_receipt.status == "not_established"
    assert census_count == (0 if unappointed else 1), census_count
    strangle_mutation = next(
        item
        for item in payload["behavioral_mutations"]
        if item["mutation_id"] == "single_pass_fixture_survives_as_production_cycle"
    )
    assert strangle_mutation["status"] == "red"
    assert "strangle_receipt_stale" in strangle_mutation["issue_codes"]
    report = contract.validate_payload(payload, repo_root=REPO_ROOT)
    assert census_count == (0 if unappointed else 2), census_count
    if unappointed:
        assert report["status"] == "fail"
        assert {issue["code"] for issue in report["issues"]} == {
            "generation_cycle_source_preservation_not_established",
            "strangle_receipt_currentness_not_established",
            "single_pass_fixture_survives_as_production_cycle",
        }, report["issues"]
        candidate = contract.validate_current_verification_json(REPO_ROOT, json.dumps(payload))
        assert candidate["candidate_validation"]["status"] == "pass", candidate[
            "candidate_validation"
        ]
        assert candidate["existing_current_owner_validation"] == report
        assert candidate["consumer_promotable"] is False
        assert candidate["historical_equivalence"] == "not_established"
    else:
        assert report["status"] == "pass", report["issues"]
    assert len(replay_context.run.cycles) >= 2
    assert replay_context.callback_count == 1
    assert replay_context.session_open_count == 1
    assert replay_context.problem_binding == contract.N9DesignProblemBinding.from_problem(
        replay_context.problem
    )
    assert replay_context.risk_scope == contract.confidence_risk_scope_for_problem(
        replay_context.problem_binding
    )
    assert replay_context.session.risk_scope == replay_context.risk_scope
    run_candidate_ids = {summary.candidate_id for summary in replay_context.run.candidate_summaries}
    assert replay_context.session_factory.candidate_ids
    assert set(replay_context.session_factory.candidate_ids) <= run_candidate_ids
    initial_binding = contract.N9DesignProblemBinding.from_problem(contract._design_problem())
    assert (
        replay_context.problem_binding.problem_content_hash != initial_binding.problem_content_hash
    )
    assert len(replay_context.comparison_admissions) == len(
        replay_context.run.promotion_port.receipts
    )
    mutation_statuses = {
        item["mutation_id"]: item["status"] for item in payload["behavioral_mutations"]
    }
    assert mutation_statuses == {
        "revision_not_terminal_driven": "red",
        "retry_without_new_grammar_admitted": "red",
        "voi_scheduler_ignored_fixed_cycle_count": "red",
        "single_pass_fixture_survives_as_production_cycle": "red",
        "proxy_gap_candidate_promoted_without_adversarial_validate": "red",
        "decision_front_admitted_non_current_valid": "red",
        "grounding_bypassed_cgf_firewall": "red",
        "coverage_depends_on_llm": "red",
        "k_sim_shrank_k_world": "red",
        "full_denominator_curated_subset": "red",
        "incoherent_single_terminal_run": "red",
        "empty_cycle_run": "red",
    }
    assert payload["denominators"]["counts"] == {
        "front_kinds": 4,
        "grounding_dispositions": 5,
        "grounding_statuses": 5,
        "scheduling_actions": 4,
        "terminal_kinds": 12,
    }


def test_n9_verification_port_rejects_same_subject_stale_content_basis_and_maps_fail(
    tmp_path: Path,
) -> None:
    p0 = contract._design_problem()
    p1_payload = p0.model_dump(mode="python")
    p1_payload["problem_statement"] = (
        p0.problem_statement + " Revised basis: prioritize critical supply-chain continuity."
    )
    p1 = DesignProblem.model_validate(p1_payload)

    p0_binding = contract.N9DesignProblemBinding.from_problem(p0)
    p1_binding = contract.N9DesignProblemBinding.from_problem(p1)
    assert p0_binding.design_problem_id == p1_binding.design_problem_id
    assert p0_binding.problem_content_hash != p1_binding.problem_content_hash
    p0_scope = contract.confidence_risk_scope_for_problem(p0_binding)
    p1_scope = contract.confidence_risk_scope_for_problem(p1_binding)
    assert p0_scope != p1_scope

    stale_factory = contract._OneShotVerificationSessionFactory(
        REPO_ROOT,
        tmp_path / "stale-p0",
    )
    stale_session = stale_factory(p0, ())
    assert not stale_session.is_authority_session
    assert stale_session.risk_scope == p0_scope

    stale_port = CanonicalN9PromotionPort._for_verification(
        repo_root=REPO_ROOT,
        confidence_ledger_session=stale_session,
    )
    with pytest.raises(
        ValueError,
        match="confidence_ledger_scope_binding_mismatch",
    ) as stale_error:
        stale_port(summaries=(), problem=p1)

    report = contract._replay_exception_report(
        stale_error.value,
        stage="live_n6_n9_replay",
    )
    assert report["status"] == "fail"
    assert report["predicate_result"] == "fail"
    assert report["issues"] == [
        {
            "code": "confidence_ledger_scope_binding_mismatch",
            "stage": "live_n6_n9_replay",
        }
    ]

    matching_factory = contract._OneShotVerificationSessionFactory(
        REPO_ROOT,
        tmp_path / "matching-p1",
    )
    matching_session = matching_factory(p1, ())
    assert not matching_session.is_authority_session
    assert matching_session.risk_scope == p1_scope

    matching_port = CanonicalN9PromotionPort._for_verification(
        repo_root=REPO_ROOT,
        confidence_ledger_session=matching_session,
    )
    observation = matching_port(summaries=(), problem=p1)
    assert observation.status == "not_promoted"
    assert observation.reason == "verification_n9_sequence_non_consumer"
    assert observation.receipts == ()
    assert observation.certified_candidate_ids == ()


def test_generation_cycle_contract_validator_fails_on_known_scope_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def known_scope_mismatch(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], object]:
        raise contract._N6VerificationReplayRaisedError(
            ValueError("confidence_ledger_scope_binding_mismatch"),
            {
                "callback_attempt_count": 1,
                "session_open_count": 1,
                "selector_denominator": {"candidate_summaries": 2, "promotion_receipts": 0},
            },
        )

    monkeypatch.setattr(
        contract,
        "_build_live_payload_in_verification_namespace",
        known_scope_mismatch,
    )
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload, **_kwargs: {"status": "pass", "issues": []},
    )
    report = contract._validate_committed_contract_text(REPO_ROOT, "{}")

    assert report["status"] == "fail"
    assert {
        "code": "confidence_ledger_scope_binding_mismatch",
        "stage": "live_n6_n9_replay",
    } in report["issues"]
    assert report["n9_replay_measurement"]["callback_attempt_count"] == 1
    assert report["n9_replay_measurement"]["selector_denominator"]["promotion_receipts"] == 0


def test_generation_cycle_contract_typed_inspection_failure_keeps_its_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def inspection_unavailable(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], object]:
        raise contract._N6InputInspectionUnavailableError(
            stage="test_input_read",
            error_type="PermissionError",
        )

    monkeypatch.setattr(
        contract,
        "_build_live_payload_in_verification_namespace",
        inspection_unavailable,
    )
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload, **_kwargs: {"status": "pass", "issues": []},
    )
    with pytest.raises(contract._N6InputInspectionUnavailableError) as raised:
        contract._validate_committed_contract_text(REPO_ROOT, "{}")
    assert raised.value.stage == "test_input_read"


def test_generation_cycle_contract_arbitrary_owner_oserror_is_fail_not_unrun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def owner_io_defect(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], object]:
        raise OSError("owner predicate failed unexpectedly")

    monkeypatch.setattr(
        contract,
        "_build_live_payload_in_verification_namespace",
        owner_io_defect,
    )
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload, **_kwargs: {"status": "pass", "issues": []},
    )
    report = contract._validate_committed_contract_text(REPO_ROOT, "{}")

    assert report["status"] == "fail"
    assert report["issues"][-1]["code"] == "generation_cycle_contract_validator_error"
    assert report["predicate_result"] == "fail"


def test_generation_cycle_contract_unexpected_failure_is_fail_not_unrun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unexpected_error(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], object]:
        raise NameError("unexpected checker defect")

    monkeypatch.setattr(
        contract,
        "_build_live_payload_in_verification_namespace",
        unexpected_error,
    )
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload, **_kwargs: {"status": "pass", "issues": []},
    )
    report = contract._validate_committed_contract_text(REPO_ROOT, "{}")

    assert report["status"] == "fail"
    assert report["issues"][-1]["code"] == "generation_cycle_contract_validator_error"
    assert report["predicate_result"] == "fail"


def test_generation_cycle_contract_one_shot_callback_reports_unrun_without_second_session_write(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    factory = contract._OneShotVerificationSessionFactory(REPO_ROOT, tmp_path / "session")
    problem = contract._design_problem()
    artifact_path = tmp_path / contract.OUTPUT_PATH
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text("{}", encoding="utf-8")

    def state_snapshot() -> tuple[list[str], dict[str, str]]:
        root = tmp_path / "session"
        directories = sorted(
            path.relative_to(tmp_path).as_posix() for path in root.rglob("*") if path.is_dir()
        )
        files = {
            path.relative_to(tmp_path).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*")
            if path.is_file()
        }
        return directories, files

    async def duplicate_callback(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], object]:
        factory(problem, ())
        before_second_attempt = state_snapshot()
        try:
            factory(problem, ())
        except contract._N6VerificationReplayUnavailableError as exc:
            error = exc
        else:  # pragma: no cover - a broken one-shot fence
            pytest.fail("second session callback unexpectedly succeeded")
        after_second_attempt = state_snapshot()
        assert before_second_attempt == after_second_attempt
        assert factory.callback_attempt_count == 2
        assert factory.session_open_count == 1
        raise contract._N6VerificationReplayRaisedError(
            error,
            contract._verification_session_factory_measurement(factory),
        )

    monkeypatch.setattr(
        contract,
        "_build_live_payload_in_verification_namespace",
        duplicate_callback,
    )
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload, **_kwargs: {"status": "pass", "issues": []},
    )

    exit_code = contract.main(["--repo-root", str(tmp_path), "--check", "--output-format", "json"])

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert exit_code == 2
    assert report["status"] == "UNRUN"
    assert report["predicate_result"] == "not_run"
    assert report["issues"][0]["code"] == "verification_session_factory_reused"
    n9_measurement = report["measurement"]["selector_denominator"]["n6_n9_replay"]
    assert n9_measurement["callback_attempt_count"] == 2
    assert n9_measurement["session_open_count"] == 1
    assert "second callback predicate was not reached" in n9_measurement["predicate"]
    assert any(
        item.get("path") == contract.OUTPUT_PATH and item.get("status") == "read"
        for item in report["measurement"]["files"]["inputs"]
    )
    assert "Traceback" not in captured.out + captured.err


def test_generation_cycle_contract_cli_uses_exit_two_for_unrun(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    artifact_path = tmp_path / contract.OUTPUT_PATH
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text("seed", encoding="utf-8")
    read_text = Path.read_text

    def unreadable_input(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == artifact_path:
            raise PermissionError("input is inaccessible")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable_input)

    exit_code = contract.main(["--repo-root", str(tmp_path), "--check", "--output-format", "text"])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "UNRUN layer3_gy_generation_cycle_contract" in captured.err
    assert "Measurement details:" in captured.err


def test_generation_cycle_contract_check_discloses_measured_inputs_and_n9_denominator(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    artifact_path = tmp_path / contract.OUTPUT_PATH
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_bytes((REPO_ROOT / contract.OUTPUT_PATH).read_bytes())

    exit_code = contract.main(["--repo-root", str(tmp_path), "--check", "--output-format", "json"])

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert report["status"] == "UNRUN"
    files = report["measurement"]["files"]
    assert files["complete_verdict"] is False
    assert files["finding_coverage"] == "explicit file-reader operations only"
    assert any(
        item.get("path") == contract.OUTPUT_PATH
        and item.get("operation") == "read_text"
        and item.get("status") == "read"
        for item in files["inputs"]
    )
    n9 = report["measurement"]["selector_denominator"]["n6_n9_replay"]
    assert n9["status"] == "not_reached"
    assert n9["callback_attempt_count"] == 0
    assert n9["session_open_count"] == 0
    assert n9["currentness"]["historical_replay"]["status"] == "pass"
    assert n9["selector_denominator"]["n9_candidate_summaries"] is None
    assert report["measurement"]["unresolved_by_construction"]


def test_generation_cycle_contract_write_refuses_when_n9_is_not_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loss of the loaded identity blocks even an isolated N9 replay."""
    observe = generation_cycle_module.observe_n6_deployment_currentness

    def without_loaded_identity(**kwargs: Any) -> Any:
        return observe(**kwargs).model_copy(
            update={
                "status": "not_established",
                "census_verdict": "UNRUN",
                "loaded_identity_status": "not_established",
                "loaded_deployment_identity": None,
                "loaded_identity_reason_code": "loaded_deployment_identity_not_established",
                "reason_code": "loaded_deployment_identity_not_established",
            }
        )

    monkeypatch.setattr(
        generation_cycle_module, "observe_n6_deployment_currentness", without_loaded_identity
    )
    with pytest.raises(contract._N6VerificationReplayUnavailableError) as raised:
        contract.build_contract_json_for_write(REPO_ROOT)

    assert raised.value.code == "n9_final_problem_session_not_reached"
    assert raised.value.measurement["callback_attempt_count"] == 0
    assert raised.value.measurement["session_open_count"] == 0
    assert (
        raised.value.measurement["n6_gate_observation"]["deployment_identity_status"]
        == "not_established"
    )


def test_generation_cycle_contract_owner_refuses_stale_comparison_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The frozen-contract owner refuses stale comparison identity independently of N9."""

    frozen = json.loads((REPO_ROOT / contract.OUTPUT_PATH).read_text(encoding="utf-8"))
    plan = contract.build_gy_comparison_projection_plan_from_manifest(
        frozen,
        manifest=frozen["comparison_admission_manifest"],
        owner_rule_registry=(
            contract.canonical_promotion_verification_comparison_owner_rule_registry()
        ),
    )
    live = copy.deepcopy(frozen)
    stale = copy.deepcopy(frozen)
    stale_manifest = stale["comparison_admission_manifest"]
    assert stale_manifest
    stale_manifest[0]["predicate_provenance"] = "not_established"
    stale["contract_content_hash"] = contract._contract_content_hash(stale)
    artifact_path = tmp_path / contract.OUTPUT_PATH
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text(json.dumps(stale), encoding="utf-8")

    with pytest.raises(
        ValueError,
        match="generation_cycle_comparison_admission_manifest_drift",
    ):
        contract._reconcile_frozen_contract(tmp_path, live, plan)

    # Removal probe: with the owner comparison predicate removed, this stale
    # admission is accepted and rewritten under the live plan's identity.
    monkeypatch.setattr(
        contract,
        "_frozen_comparison_identity_admissible",
        lambda _frozen, _plan: True,
    )
    reconciled = contract._reconcile_frozen_contract(tmp_path, live, plan)
    assert reconciled["comparison_admission_manifest"] == plan.manifest


def test_generation_cycle_strangle_receipt_recomputes_production_callers() -> None:
    receipt = StrangleReceipt.recompute(REPO_ROOT)

    assert receipt.status == "strangled"
    assert receipt.production_single_pass_callers == ()
    assert receipt.default_cycle_controller.endswith("GenerationCycleController")
    assert not any(
        "src/polisyos/runtime/http/services/control/workspace_loop_transition.py" in caller
        for caller in receipt.allowed_fixture_callers
    )


def test_generation_cycle_strangle_receipt_counts_new_production_caller(tmp_path: Path) -> None:
    caller = (
        tmp_path
        / "src"
        / "polisyos"
        / "runtime"
        / "http"
        / "services"
        / "control"
        / "production_single_pass_probe.py"
    )
    caller.parent.mkdir(parents=True)
    caller.write_text(
        "def execute(loop):\n    return loop.run_fixture('ua_msme_credit_worldbank_measurement')\n",
        encoding="utf-8",
    )

    receipt = StrangleReceipt.recompute(tmp_path)

    assert receipt.status == "drift"
    assert receipt.allowed_fixture_callers == ()
    assert receipt.production_single_pass_callers == (
        "src/polisyos/runtime/http/services/control/production_single_pass_probe.py:2",
    )


@pytest.mark.asyncio
async def test_n6_strangle_drift_is_distinguished_from_unknown_and_candidate_remains_available(
    tmp_path: Path,
) -> None:
    """Known source drift blocks authority; absent census evidence stays UNRUN."""

    run = await GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
        repo_root=tmp_path,
    ).run(_problem(), budget_state=_budget(), max_cycles=1)
    assert run.cycles
    assert run.candidate_summaries

    unknown_receipt = StrangleReceipt.recompute(tmp_path)
    assert unknown_receipt.status == "not_established"
    unknown_run = run.model_copy(update={"strangle_receipt": unknown_receipt})
    unknown_issues = (
        generation_cycle_module._validate_generation_cycle_run_with_current_source_receipt(
            unknown_run,
            current_strangle_receipt=unknown_receipt,
        )
    )
    unknown_codes = {issue["code"] for issue in unknown_issues}
    assert "strangle_receipt_not_established" in unknown_codes
    assert "single_pass_fixture_survives_as_production_cycle" not in unknown_codes
    assert "strangle_receipt_currentness_not_established" in unknown_codes
    assert validate_generation_cycle_candidate_run(unknown_run) == ()

    source = tmp_path / "src" / "polisyos" / "runtime" / "single_pass_probe.py"
    source.parent.mkdir(parents=True)
    marker_source = (
        "def execute(loop):\n"
        "    # run_fixture marker remains after removing the call\n"
        "    marker = 'run_fixture'\n"
        "    return loop.run_fixture('fixture_name')\n"
    )
    source.write_text(marker_source, encoding="utf-8")
    drift_receipt = StrangleReceipt.recompute(tmp_path)
    assert drift_receipt.status == "drift"
    drift_run = run.model_copy(update={"strangle_receipt": drift_receipt})
    drift_issues = (
        generation_cycle_module._validate_generation_cycle_run_with_current_source_receipt(
            drift_run,
            current_strangle_receipt=drift_receipt,
        )
    )
    drift_codes = {issue["code"] for issue in drift_issues}
    assert "single_pass_fixture_survives_as_production_cycle" in drift_codes
    assert "strangle_receipt_not_established" not in drift_codes
    # Candidate computation remains available; only strict authority is held.
    assert validate_generation_cycle_candidate_run(drift_run) == ()

    source.write_text(
        marker_source.replace("return loop.run_fixture('fixture_name')", "return None"),
        encoding="utf-8",
    )
    removed_property_receipt = StrangleReceipt.recompute(tmp_path)
    assert removed_property_receipt.status == "strangled"
    assert "run_fixture" in source.read_text(encoding="utf-8")
    removed_property_run = run.model_copy(update={"strangle_receipt": removed_property_receipt})
    removed_property_issues = (
        generation_cycle_module._validate_generation_cycle_run_with_current_source_receipt(
            removed_property_run,
            current_strangle_receipt=removed_property_receipt,
        )
    )
    removed_property_codes = {issue["code"] for issue in removed_property_issues}
    assert "single_pass_fixture_survives_as_production_cycle" not in removed_property_codes
    assert "strangle_receipt_currentness_not_established" in removed_property_codes


def test_generation_cycle_strangle_receipt_rechecks_comment_edit_on_later_invocation(
    tmp_path: Path,
) -> None:
    source = tmp_path / "src" / "polisyos" / "runtime.py"
    source.parent.mkdir(parents=True)
    source.write_text("def run():\n    return None\n", encoding="utf-8")

    earlier = StrangleReceipt.recompute(tmp_path)
    source.write_text(
        "def run():\n    return None\n\n# harmless later source edit\n",
        encoding="utf-8",
    )
    later = StrangleReceipt.recompute(tmp_path)

    assert earlier.status == later.status == "strangled"
    assert earlier.source_content_hash != later.source_content_hash
    with pytest.raises(
        GenerationCycleError,
        match="generation_cycle_strangle_receipt_stale",
    ):
        earlier.verify_current(tmp_path)


def test_generation_cycle_contract_check_maps_temporary_workspace_oserror_to_unrun(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    artifact_path = tmp_path / contract.OUTPUT_PATH
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text("{}", encoding="utf-8")

    def unavailable_tempdir(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("temporary workspace unavailable")

    monkeypatch.setattr(contract, "TemporaryDirectory", unavailable_tempdir)
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload, **_kwargs: {"status": "pass", "issues": []},
    )
    monkeypatch.setattr(
        contract,
        "inspect_n6_source_census",
        lambda _repo_root: contract.N6SourceCensusGateResult(
            source_verdict="UNRUN",
            source_path_count=1,
            source_path_enumeration_complete=True,
            source_path_set_sha256="0" * 64,
            semantic_census_sha256="1" * 64,
            inputs={"source_scope": "src/polisyos"},
        ),
    )
    exit_code = contract.main(["--repo-root", str(tmp_path), "--check", "--output-format", "json"])

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert report["status"] == "UNRUN"
    assert report["measurement"]["command"]["selected_mode"] == "check"
    assert any(
        issue.get("code") == "generation_cycle_contract_inspection_workspace_unavailable"
        and issue.get("stage") == "gy-n6-committed-check-"
        for issue in report["issues"]
    )
    assert report["measurement"]["files"]["complete_verdict"] is False


@pytest.mark.parametrize(
    "scenario",
    ["normal_cleanup_failure", "exception_cleanup_failure", "successful_cleanup"],
)
def test_generation_cycle_contract_check_types_cleanup_and_preserves_evidence(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    scenario: str,
) -> None:
    artifact_path = tmp_path / contract.OUTPUT_PATH
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text("{}", encoding="utf-8")
    cleanup_calls: list[tuple[type[BaseException] | None, BaseException | None]] = []
    partial_measurement = {
        "callback_attempt_count": 1,
        "status": "partial",
        "selector_denominator": {"candidate_summaries": 2},
    }
    cleanup_fails = scenario != "successful_cleanup"

    class FakeTemporaryDirectory:
        def __enter__(self) -> str:
            return str(tmp_path)

        def __exit__(
            self,
            error_type: type[BaseException] | None,
            error: BaseException | None,
            _traceback: Any,
        ) -> bool:
            cleanup_calls.append((error_type, error))
            if cleanup_fails:
                raise OSError("temporary workspace cleanup failed")
            return False

    monkeypatch.setattr(
        contract,
        "TemporaryDirectory",
        lambda **_kwargs: FakeTemporaryDirectory(),
    )
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload, **_kwargs: {"status": "pass", "issues": []},
    )

    monkeypatch.setattr(
        contract,
        "inspect_n6_source_census",
        lambda _repo_root: contract.N6SourceCensusGateResult(
            source_verdict="UNRUN",
            source_path_count=1,
            source_path_enumeration_complete=True,
            source_path_set_sha256="0" * 64,
            semantic_census_sha256="1" * 64,
            inputs={"source_scope": "src/polisyos"},
        ),
    )

    primary: contract._N6VerificationReplayRaisedError | None = None
    if scenario == "exception_cleanup_failure":
        primary = contract._N6VerificationReplayRaisedError(
            ValueError("primary N9 replay failure"),
            partial_measurement,
        )

        def failing_inspection(_repo_root: Path, _text: str) -> dict[str, Any]:
            with contract._inspection_workspace("cleanup-exception-exit-"):
                raise primary

        monkeypatch.setattr(contract, "_validate_committed_contract_text", failing_inspection)
    else:

        async def live_payload(
            _repo_root: Path,
            *,
            state_root: Path,
        ) -> tuple[dict[str, Any], SimpleNamespace]:
            assert state_root == tmp_path
            return {}, SimpleNamespace(comparison_plan=object())

        monkeypatch.setattr(
            contract,
            "_build_live_payload_in_verification_namespace",
            live_payload,
        )
        monkeypatch.setattr(
            contract,
            "_verification_replay_measurement",
            lambda _context: partial_measurement,
        )
        monkeypatch.setattr(
            contract,
            "_canonical_contract_json",
            lambda _payload, **_kwargs: "{}",
        )

    exit_code = contract.main(["--repo-root", str(tmp_path), "--check", "--output-format", "json"])

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    if scenario == "normal_cleanup_failure":
        assert exit_code == 2
        assert report["status"] == "UNRUN"
        assert report["issues"][0]["code"] == (
            "generation_cycle_contract_inspection_workspace_cleanup_unavailable"
        )
        assert report["issues"][0]["error_type"] == "OSError"
        assert report["measurement"]["selector_denominator"]["n6_n9_replay"] == (
            partial_measurement
        )
        assert cleanup_calls == [(None, None)]
        assert "Traceback" not in captured.out + captured.err
    elif scenario == "exception_cleanup_failure":
        assert exit_code == 2
        assert report["status"] == "UNRUN"
        assert report["measurement"]["selector_denominator"]["n6_n9_replay"] == (
            partial_measurement
        )
        assert report["inspection_failure"]["receipts"]["primary_failure"] == {
            "error_type": "_N6VerificationReplayRaisedError",
            "original_error_type": "ValueError",
        }
        assert cleanup_calls == [(type(primary), primary)]
        assert "Traceback" not in captured.out + captured.err
    else:
        assert exit_code == 2
        assert report["status"] == "UNRUN"
        assert any(
            issue.get("code") == "n6_source_census_not_established" for issue in report["issues"]
        )
        assert report["measurement"]["selector_denominator"]["n6_n9_replay"] == (
            partial_measurement
        )
        assert cleanup_calls == [(None, None)]
        assert "inspection_failure" not in report


def test_generation_cycle_contract_validator_removal_probe_rejects_missing_run_with_markers(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    markers_only = {
        "schema_version": contract.GENERATION_CYCLE_CONTRACT_SCHEMA_VERSION,
        "contract_id": "policyos.runtime.generation_cycle_controller",
        "producer": "tools.quality.validation.check_layer3_gy_generation_cycle_contract",
        "denominators": contract._denominators(),
        "positive_gate": {"cycle_count": 2},
        "strangle_receipt": {"status": "strangled"},
        "behavioral_mutations": [
            {"mutation_id": mutation_id, "status": "red"}
            for mutation_id in contract._EXPECTED_MUTATION_IDS
        ],
        "fail_closed_probes": [{"status": "fail_closed"}],
    }
    markers_only["contract_content_hash"] = contract._contract_content_hash(markers_only)
    report = contract.validate_payload(markers_only, repo_root=REPO_ROOT)
    assert report["status"] == "fail"
    assert any(issue.get("code") == "generation_cycle_run_missing" for issue in report["issues"])

    artifact_path = tmp_path / contract.OUTPUT_PATH
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text(json.dumps(markers_only), encoding="utf-8")
    exit_code = contract.main(["--repo-root", str(tmp_path), "--check", "--output-format", "json"])
    cli_report = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert cli_report["status"] == "fail"
    assert any(
        issue.get("code") == "generation_cycle_run_missing" for issue in cli_report["issues"]
    )


def test_generation_cycle_contract_validator_removal_probe_rejects_stale_factory_scope_at_real_cli_boundary(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original_run = contract.GenerationCycleController.run
    observed = {"mutation_applied": False}

    async def return_run_with_stale_factory_scope(
        controller: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        run = await original_run(controller, *args, **kwargs)
        promotion_port = controller._promotion_port
        factory = getattr(promotion_port, "_confidence_ledger_session_factory", None)
        if (
            factory is None
            or factory.callback_attempt_count == 0
            or factory.problem is None
            or factory.problem_binding is None
            or factory.session is None
        ):
            return run

        recomputed_binding = contract.N9DesignProblemBinding.from_problem(factory.problem)
        recomputed_scope = contract.confidence_risk_scope_for_problem(recomputed_binding)
        assert factory.problem_binding == recomputed_binding
        assert factory.risk_scope == recomputed_scope
        assert factory.session.risk_scope == recomputed_scope

        same_subject_prior_problem = contract._design_problem()
        stale_binding = contract.N9DesignProblemBinding.from_problem(same_subject_prior_problem)
        assert stale_binding.design_problem_id == recomputed_binding.design_problem_id
        assert stale_binding.problem_content_hash != recomputed_binding.problem_content_hash
        stale_scope = contract.confidence_risk_scope_for_problem(stale_binding)
        assert stale_scope != recomputed_scope

        # Corrupt only the retained basis after the real N9 owner consumed the
        # matching session. The callback/session markers remain present.
        factory.risk_scope = stale_scope
        assert factory.session.risk_scope == recomputed_scope
        observed["mutation_applied"] = True
        return run

    monkeypatch.setattr(
        contract.GenerationCycleController,
        "run",
        return_run_with_stale_factory_scope,
    )
    exit_code = contract.main(["--repo-root", str(REPO_ROOT), "--check", "--output-format", "json"])

    report = json.loads(capsys.readouterr().out)
    n9 = report["measurement"]["selector_denominator"]["n6_n9_replay"]
    if not observed["mutation_applied"]:
        # Currentness/source-census can legitimately stop before a real N9
        # session exists. Preserve the real CLI probe as typed UNRUN in that
        # case; do not manufacture a session or treat its markers as evidence.
        assert exit_code == 2
        assert report["status"] == "UNRUN"
        assert n9["callback_attempt_count"] == 0
        assert n9["session_open_count"] == 0
        assert n9["status"] == "not_reached"
        assert any(
            issue.get("code")
            in {
                "generation_cycle_currentness_reissue_required",
                "n6_source_census_not_established",
                "n9_final_problem_session_not_reached",
            }
            for issue in report["issues"]
        )
        return

    assert exit_code == 1
    assert report["status"] == "fail"
    assert any(
        issue.get("code") == "confidence_ledger_scope_binding_mismatch"
        for issue in report["issues"]
    )
    assert n9["session_matches_final_n9_risk_scope"] is False
    assert n9["callback_attempt_count"] == 1


@pytest.mark.parametrize(
    ("contract_text", "expected_issue"),
    [
        ("seed", "generation_cycle_contract_invalid_json"),
        ("[]", "generation_cycle_contract_object_invalid"),
        ('{"generation_cycle_run":{}}', "generation_cycle_run_invalid"),
    ],
)
def test_generation_cycle_contract_malformed_committed_input_returns_typed_fail(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    contract_text: str,
    expected_issue: str,
) -> None:
    artifact_path = tmp_path / contract.OUTPUT_PATH
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text(contract_text, encoding="utf-8")

    exit_code = contract.main(["--repo-root", str(tmp_path), "--check", "--output-format", "json"])

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert report["status"] == "fail"
    assert report["predicate_result"] == "fail"
    assert any(issue.get("code") == expected_issue for issue in report["issues"])
    assert (
        report["measurement"]["selector_denominator"]["n6_n9_replay"]["callback_attempt_count"] == 0
    )


def test_generation_cycle_contract_cli_reports_unrun_for_unavailable_n9_replay(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    artifact_path = tmp_path / contract.OUTPUT_PATH
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text("{}", encoding="utf-8")
    measurement = {
        "status": "UNRUN",
        "callback_attempt_count": 0,
        "session_open_count": 0,
        "predicate": "N9 callback was not reached",
        "selector_denominator": {"n9_candidate_summaries": None},
    }

    async def n9_unavailable(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], object]:
        raise contract._N6VerificationReplayUnavailableError(
            "n9_final_problem_session_not_reached",
            measurement,
        )

    monkeypatch.setattr(
        contract,
        "_build_live_payload_in_verification_namespace",
        n9_unavailable,
    )
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload, **_kwargs: {"status": "pass", "issues": []},
    )
    exit_code = contract.main(["--repo-root", str(tmp_path), "--check", "--output-format", "json"])

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert report["status"] == "UNRUN"
    assert report["predicate_result"] == "not_run"
    n9 = report["measurement"]["selector_denominator"]["n6_n9_replay"]
    assert n9["callback_attempt_count"] == 0
    assert n9["session_open_count"] == 0
    assert n9["selector_denominator"]["n9_candidate_summaries"] is None
    assert "N9 callback was not reached" in n9["predicate"]


def test_generation_cycle_contract_rederive_entrypoint_returns_typed_unrun(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    measurement = {
        "status": "UNRUN",
        "callback_attempt_count": 0,
        "predicate": "live N6 currentness was not established",
    }

    async def unavailable_live_payload(_repo_root: Path) -> dict[str, Any]:
        raise contract._N6VerificationReplayUnavailableError(
            "n9_final_problem_session_not_reached",
            measurement,
        )

    monkeypatch.setattr(contract, "build_live_payload", unavailable_live_payload)
    exit_code = contract.main(
        ["--repo-root", str(tmp_path), "--rederive-audit", "--output-format", "json"]
    )

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert report["status"] == "UNRUN"
    assert report["issues"][0]["code"] == "n9_final_problem_session_not_reached"
    assert report["n9_replay_measurement"] == measurement


@pytest.mark.asyncio
async def test_blocked_voi_action_does_not_enter_n9_promotion_owner(tmp_path: Path) -> None:
    class _PromotionSpyController(GenerationCycleController):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.promotion_calls = 0

        def decide_next_action(self, **kwargs: Any) -> Any:
            decision = super().decide_next_action(**kwargs)
            return decision.model_copy(
                update={"next_action": "blocked", "reason": "explicit_voi_block"}
            )

        def _promote_completed_generation(self, **kwargs: Any) -> Any:
            self.promotion_calls += 1
            return generation_cycle_module.PromotionPortObservation(
                status="not_promoted", reason="scratch_promotion_spy"
            )

    controller = _PromotionSpyController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_CurrentValidGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=tmp_path,
    )
    run = await controller.run(_problem(), budget_state=_budget(), min_cycles=2, max_cycles=3)
    # Put the owner-entry predicate first to identify the N9-boundary removal red.
    assert controller.promotion_calls == 0
    assert run.terminal_status == "blocked"
    assert run.promotion_port.status == "not_promoted"


@pytest.mark.asyncio
async def test_nonblocked_scheduler_stop_still_reaches_n9_owner(tmp_path: Path) -> None:
    class _PromotionSpyController(GenerationCycleController):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.promotion_calls = 0

        def decide_next_action(self, **kwargs: Any) -> Any:
            decision = super().decide_next_action(**kwargs)
            return decision.model_copy(
                update={"next_action": "stop", "reason": "ordinary_scheduler_stop"}
            )

        def _promote_completed_generation(self, **kwargs: Any) -> Any:
            self.promotion_calls += 1
            return generation_cycle_module.PromotionPortObservation(
                status="not_promoted", reason="scratch_promotion_spy"
            )

    controller = _PromotionSpyController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_CurrentValidGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=tmp_path,
    )
    run = await controller.run(_problem(), budget_state=_budget(), min_cycles=2, max_cycles=3)
    assert run.terminal_status == "completed"
    assert run.cycles[0].grounding.current_valid is True
    assert run.promotion_port.status == "not_promoted"
    assert controller.promotion_calls == 0
    assert run.cycles
    assert run.candidate_summaries
    assert run.promotion_port.reason == (
        "generation_cycle_n6_census_not_established:n6_census_issuer_not_appointed"
    )
    assert validate_generation_cycle_candidate_run(run) == ()


@pytest.mark.parametrize("required", [("panel",), ("unavailable_modality",), ()])
def test_value_owner_projection_preserves_required_modality_and_other_hints(
    required: tuple[str, ...],
) -> None:
    """Available row shape cannot rewrite the request passed to real selection."""
    from polisyos.foundry.methods.selection.advisor import _value_selection_criteria

    problem = _problem().model_copy(
        update={
            "runtime_hints": {
                "value_required_data_modalities": required,
                "declared_owner_rule": "preserve-me",
                "value_data_characteristics": {"n_obs": 99999},
            }
        }
    )
    rows = []
    for period_id in range(4):
        row = {
            "unit_id": "single_unit",
            "period_id": period_id,
            "outcome_value": float(period_id),
            "measurement_unit": "synthetic index",
            "source_row_content_hashes": ("sha256:" + "a" * 64,),
        }
        rows.append(
            generation_cycle_module.ValueOwnerRow(**row, row_content_hash=gy_content_hash(row))
        )
    payload = {
        "schema_version": "policyos.runtime.value_data_profile.v2",
        "outcome": "firm_survival",
        "measurement_unit": "synthetic index",
        "rows": [row.model_dump(mode="json") for row in rows],
        "owner_row_count": 4,
        "unit_count": 1,
        "period_count": 4,
        "available_data_modalities": ("tabular",),
        "treatment_assignment_status": "owner_assignment_unresolved",
        "owner_access_ref": "test://bounded-owner-rows",
        "owner_rows_content_hash": gy_content_hash([row.model_dump(mode="json") for row in rows]),
    }
    profile = generation_cycle_module.ValueDataProfile.model_validate(
        {**payload, "content_hash": gy_content_hash(payload)}
    )
    projected = generation_cycle_module._selector_problem_for_value_profile(problem, profile)
    assert projected.runtime_hints["value_required_data_modalities"] == required
    assert projected.runtime_hints["value_available_data_modalities"] == ("tabular",)
    assert projected.runtime_hints["declared_owner_rule"] == "preserve-me"
    assert projected.runtime_hints["value_data_characteristics"]["n_obs"] == 4
    assert problem.runtime_hints["value_data_characteristics"]["n_obs"] == 99999
    # Exercise the canonical selector's actual criteria, including an empty
    # catalog: neither owner data nor catalog availability weakens the request.
    criteria = _value_selection_criteria(
        candidate={},
        problem=projected,
        value_entries=(),
        observation_to_contract_manifest=None,
    )
    assert criteria.required_data_modalities == required


def _controlled_declared_n4_child_inputs():
    """Declared canonical slots for a bounded producer test, not production inputs.

    The archived real N4 atoms are replay inputs. Their old underscored lever
    declaration cannot silently be aliased to a qualified world slot. This
    controlled companion explicitly declares the atom owner's exact slots and
    uses fresh parent/result/atom identities; it is not the archived PASS.
    """
    import copy

    from polisyos.runtime.quality.design_generation import GenerationUnderAResult
    from polisyos.runtime.quality.intervention_atom_binding import (
        InterventionAtomBinding,
        intervention_atom_content_hash,
    )

    original_result, candidate = _real_n4_generation_result_with_candidate()
    problem = _recorded_problem_for_candidate(candidate)
    result = copy.deepcopy(original_result)
    levers = []
    for row in result["candidates"]:
        atom = row["atom"]
        original = next(
            lever
            for lever in problem.candidate_lever_space.candidate_levers
            if lever.operator_kind == atom["operator_kind"]["trinity_kind"]
        )
        for slot in atom["target_world_slots"]:
            levers.append(original.model_copy(update={"target_slot": slot}))
    problem = DesignProblem.model_validate(
        {
            **problem.model_dump(mode="python"),
            "schema_version": "policyos.runtime.design_problem.v2",
            "candidate_lever_space": {
                "allowed_operator_kinds": sorted({lever.operator_kind for lever in levers}),
                "candidate_levers": [lever.model_dump(mode="python") for lever in levers],
            },
        }
    )
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    result["design_problem_ref"] = problem_ref
    for row in result["candidates"]:
        atom = InterventionAtomBinding.model_validate(row["atom"])
        draft = atom.model_copy(update={"problem_frame_ref": problem_ref})
        atom_ref = intervention_atom_content_hash(draft)
        fresh = draft.model_copy(
            update={
                "content_hash": atom_ref,
                "atom_id": "atom_" + atom_ref.removeprefix("sha256:")[:16],
            }
        )
        row["atom"] = fresh.model_dump(mode="json")
        row["provenance"]["content_hash"] = atom_ref
        for disposition in result["grounding_dispositions"]:
            if disposition.get("candidate_id") == row["candidate_id"]:
                disposition["shadow_atom_content_hash"] = atom_ref
    return problem, GenerationUnderAResult.model_validate(result)


def test_n4_candidate_child_producer_uses_declared_atom_semantics_and_complete_problem():
    from polisyos.runtime.quality.design_generation import (
        DesignGenerationError,
        derive_n4_candidate_child_problems,
    )

    problem, result = _controlled_declared_n4_child_inputs()
    children = derive_n4_candidate_child_problems(problem, result, model_id=result.model_id)
    assert len(children) == 2
    assert len({child.semantic_ref for child in children}) == 2
    assert len({gy_content_hash(child.problem.model_dump(mode="json")) for child in children}) == 2
    retained = problem.model_dump(mode="json")
    for field in ("design_problem_id", "candidate_lever_space", "runtime_hints"):
        retained.pop(field)
    for child in children:
        actual = child.problem.model_dump(mode="json")
        for field in ("design_problem_id", "candidate_lever_space", "runtime_hints"):
            actual.pop(field)
        assert actual == retained
        assert child.source_result_ref == gy_content_hash(result.model_dump(mode="json"))
        assert child.source_atom_refs
        assert child.problem.runtime_hints["n4_candidate_child_source"]["purpose"] == (
            "candidate_lever_exploration_only"
        )
    # Removing the actual N4 source cannot be replaced by a two-node fixture graph.
    with pytest.raises(DesignGenerationError, match="n4_recursive_child_source_untyped"):
        derive_n4_candidate_child_problems(problem, None, model_id=result.model_id)


def test_n4_candidate_child_producer_refuses_undeclared_action():
    from polisyos.runtime.quality.design_generation import (
        DesignGenerationError,
        derive_n4_candidate_child_problems,
    )
    from polisyos.runtime.quality.intervention_atom_binding import (
        intervention_atom_content_hash,
    )

    problem, result = _controlled_declared_n4_child_inputs()
    omitted_candidate = result.candidates[-1]
    omitted_operator = omitted_candidate.atom.operator_kind.trinity_kind
    omitted_slots = omitted_candidate.atom.target_world_slots
    assert len(omitted_slots) == 1
    omitted_slot = omitted_slots[0]
    retained_levers = tuple(
        lever
        for lever in problem.candidate_lever_space.candidate_levers
        if not (lever.operator_kind == omitted_operator and lever.target_slot == omitted_slot)
    )
    assert len(retained_levers) + 1 == len(problem.candidate_lever_space.candidate_levers)
    parent_payload = problem.model_dump(mode="python")
    parent_payload["candidate_lever_space"]["candidate_levers"] = [
        lever.model_dump(mode="python") for lever in retained_levers
    ]
    restricted_problem = type(problem).model_validate(parent_payload)
    restricted_ref = gy_content_hash(restricted_problem.model_dump(mode="json"))

    rebound_candidates = []
    rebound_atom_hashes = {}
    for candidate in result.candidates:
        draft = candidate.atom.model_copy(update={"problem_frame_ref": restricted_ref})
        atom_hash = intervention_atom_content_hash(draft)
        atom = draft.model_copy(
            update={
                "content_hash": atom_hash,
                "atom_id": "atom_" + atom_hash.removeprefix("sha256:")[:16],
            }
        )
        rebound_candidates.append(
            candidate.model_copy(
                update={
                    "atom": atom,
                    "provenance": candidate.provenance.model_copy(
                        update={"content_hash": atom_hash}
                    ),
                }
            )
        )
        rebound_atom_hashes[candidate.candidate_id] = atom_hash
    result_payload = result.model_dump(mode="python")
    result_payload["design_problem_ref"] = restricted_ref
    result_payload["candidates"] = [
        candidate.model_dump(mode="python") for candidate in rebound_candidates
    ]
    for disposition in result_payload["grounding_dispositions"]:
        atom_hash = rebound_atom_hashes.get(disposition.get("candidate_id"))
        if atom_hash is not None:
            disposition["shadow_atom_content_hash"] = atom_hash
    restricted_result = type(result).model_validate(result_payload)

    with pytest.raises(DesignGenerationError) as refusal:
        derive_n4_candidate_child_problems(
            restricted_problem, restricted_result, model_id=result.model_id
        )
    assert refusal.value.code == "n4_recursive_child_declared_lever_semantics_missing"


def test_n4_candidate_child_producer_deduplicates_names_and_refuses_foreign_subject():
    from polisyos.runtime.quality.design_generation import (
        DesignGenerationError,
        _grounding_disposition_summary,
        derive_n4_candidate_child_problems,
        measure_generation_diversity,
    )

    problem, result = _controlled_declared_n4_child_inputs()
    # Keep candidate, disposition, ranking, and diversity denominators truthful
    # while changing the second atom's external name to match the first atom.
    payload = result.model_dump(mode="python")
    first = result.candidates[0]
    alternate = first.model_copy(update={"candidate_id": "candidate_" + "f" * 16})
    payload["candidates"] = [first.model_dump(mode="python"), alternate.model_dump(mode="python")]
    dispositions = [
        row for row in result.grounding_dispositions if row.candidate_id == first.candidate_id
    ]
    assert len(dispositions) == 1
    duplicate_dispositions = tuple(
        (
            dispositions[0].model_copy(update={"candidate_id": alternate.candidate_id})
            if row.candidate_id == result.candidates[1].candidate_id
            else row
        )
        for row in result.grounding_dispositions
    )
    # Archived dispositions have no source actions. They cannot establish
    # current diversity. Measure only the two available atoms for this child
    # derivation probe and keep the three-option refusal as a separate control.
    with pytest.raises(ValueError, match="source_intervention_binding_mismatch"):
        measure_generation_diversity((first, alternate), dispositions=duplicate_dispositions)
    bound = tuple(row for row in duplicate_dispositions if row.candidate_id is not None)
    assert len(bound) == 2
    payload["grounding_dispositions"] = [row.model_dump(mode="python") for row in bound]
    payload["grounding_disposition_summary"] = _grounding_disposition_summary(bound).model_dump(
        mode="python"
    )
    first_ranking = next(
        row for row in result.surrogate_rankings if row.candidate_id == first.candidate_id
    )
    payload["surrogate_rankings"] = [
        first_ranking.model_dump(mode="python"),
        first_ranking.model_copy(update={"candidate_id": alternate.candidate_id}).model_dump(
            mode="python"
        ),
    ]
    original_floor = measure_generation_diversity(
        (first, alternate), min_required=result.diversity_report.min_required
    )
    assert not original_floor.diverse_enough
    assert original_floor.unique_diversity_key_count == 1
    payload["diversity_report"] = measure_generation_diversity(
        (first, alternate), min_required=1
    ).model_dump(mode="python")
    duplicate = type(result).model_validate(payload)
    assert (
        len(derive_n4_candidate_child_problems(problem, duplicate, model_id=result.model_id)) == 1
    )
    with pytest.raises(DesignGenerationError, match="n4_recursive_child_parent_mismatch"):
        derive_n4_candidate_child_problems(
            problem.model_copy(update={"domain": "foreign"}),
            result,
            model_id=result.model_id,
        )
    with pytest.raises(DesignGenerationError, match="n4_recursive_child_model_mismatch"):
        derive_n4_candidate_child_problems(problem, result, model_id="foreign-model")
    foreign = result.candidates[0].atom.model_copy(
        update={
            "intended_downstream_estimand": result.candidates[
                0
            ].atom.intended_downstream_estimand.model_copy(
                update={"target_population": "foreign-population"}
            )
        }
    )
    from polisyos.runtime.quality.intervention_atom_binding import intervention_atom_content_hash

    foreign_ref = intervention_atom_content_hash(foreign)
    foreign = foreign.model_copy(update={"content_hash": foreign_ref})
    candidate = result.candidates[0].model_copy(
        update={
            "atom": foreign,
            "provenance": result.candidates[0].provenance.model_copy(
                update={"content_hash": foreign_ref}
            ),
        }
    )
    altered = result.model_copy(update={"candidates": (candidate, *result.candidates[1:])})
    with pytest.raises(DesignGenerationError, match="n4_recursive_child_subject_mismatch"):
        derive_n4_candidate_child_problems(problem, altered, model_id=result.model_id)


def _inspect_unresolved_n7_constructs(
    controller: GenerationCycleController,
    problem: DesignProblem,
    cycle: Any,
    tmp_path: Path,
) -> tuple[
    tuple[CapabilityRequirementResolution, ...], acquisition_planner_module.AcquisitionPlannerReport
]:
    """Reopen both reports and separate candidate needs from authorized dispatch."""
    from polisyos.runtime.quality.acquisition_planner import (
        load_acquisition_planner_report,
        plan_requirement_gap_acquisition,
        requirement_gaps_from_compiled_specs,
        validate_persisted_data_requirement_compilation_report,
    )

    route = controller._plan_n7_requirement_gap_if_requested(problem, cycle=cycle)
    assert route is not None
    fresh = FileSystemCAS.open_existing_read_only(tmp_path / "compiler-and-route")
    report = load_acquisition_planner_report(fresh, route.report_ref)
    assert report == route.report
    assert report.requirement_basis_binding is not None
    compiled = route.basis.compilation_report
    assert (
        validate_persisted_data_requirement_compilation_report(
            fresh, report.requirement_basis_binding, expected_report=compiled
        )
        == ()
    )
    assert report.status == "blocked"
    assert report.basis_limitation_code == "requirement_basis_not_established"
    assert report.cost_estimation_status == "not_estimated"
    assert not report.acquisition_records
    assert (
        controller._run_n7_acquisition_if_requested(problem, cycle=cycle, planned_route=route)
        is None
    )
    resolutions = compiled.capability_requirement_resolutions
    assert resolutions
    # Candidate planning can still display what each unresolved construct needs.
    gaps = requirement_gaps_from_compiled_specs(
        data_requirement_specs=compiled.specs,
        capability_requirement_resolutions=resolutions,
    )
    return resolutions, plan_requirement_gap_acquisition(
        run_id=report.run_id,
        requirement_gaps=gaps,
    )


def test_n7_profile_only_requirement_persists_blocked_basis_and_exposes_candidate_gaps(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionWorldSnapshot,
        RecordedAcquisitionOwnerGateway,
    )

    problem = _problem("profile_only_n7_requirement")
    world = AcquisitionWorldSnapshot(world_ref="world:profile-only-n7")
    problem = problem.model_copy(
        update={"runtime_hints": {"n7_world_snapshot": world.model_dump(mode="json")}}
    )
    controller = GenerationCycleController(
        artifact_store=FileSystemCAS(tmp_path / "compiler-and-route"),
        acquisition_owner_gateway=RecordedAcquisitionOwnerGateway(artifacts_by_requirement={}),
        repo_root=tmp_path,
        authority_scope="contract_testing",
        measurement_root_execution_binding=measurement_execution_binding(tmp_path),
    )
    cycle = SimpleNamespace(
        terminal_kind="acquisition_required",
        cycle_index=1,
        revision_request=SimpleNamespace(
            strategy_payload={
                "acquisition_request": {
                    "scope_profile": {
                        "profile_id": "profile:controlled-n7",
                        "required_constructs": ["firm_survival", "scope_only_unique_probe"],
                        "candidate_construct_proposals": ["candidate_only_future_construct"],
                    }
                }
            }
        ),
    )

    resolutions, candidate_plan = _inspect_unresolved_n7_constructs(
        controller, problem, cycle, tmp_path
    )
    assert resolutions is not None
    resolution = next(
        item for item in resolutions if item.query.construct == "scope_only_unique_probe"
    )
    assert resolution.state == "not_established"
    assert resolution.binding is None
    assert tuple(item.query.construct for item in resolutions) == (
        "firm_survival",
        "scope_only_unique_probe",
    )
    assert "candidate_only_future_construct" not in {item.query.construct for item in resolutions}
    assert all(item.state == "not_established" for item in resolutions)
    records_by_requirement = {
        item.compiled_requirement_ref: item for item in candidate_plan.acquisition_records
    }
    for item in resolutions:
        record = records_by_requirement[item.query.requirement_id]
        assert record.capability_requirement_resolutions == (item,)
        assert "compiled_data_requirement_spec_missing" in record.missing_requirement_fields


@pytest.mark.parametrize(
    ("field_name", "construct"),
    [
        ("required_constructs", "direct_required_unique_probe"),
        ("construct_refs", "direct_construct_ref_unique_probe"),
    ],
)
def test_n7_direct_construct_alias_persists_blocked_basis_and_exposes_candidate_gaps(
    tmp_path: Path,
    field_name: str,
    construct: str,
) -> None:
    from types import SimpleNamespace

    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionWorldSnapshot,
        RecordedAcquisitionOwnerGateway,
    )

    problem = _problem(f"n7_{field_name}_direct_construct")
    world = AcquisitionWorldSnapshot(world_ref=f"world:n7:{field_name}")
    problem = problem.model_copy(
        update={"runtime_hints": {"n7_world_snapshot": world.model_dump(mode="json")}}
    )
    controller = GenerationCycleController(
        artifact_store=FileSystemCAS(tmp_path / "compiler-and-route"),
        acquisition_owner_gateway=RecordedAcquisitionOwnerGateway(artifacts_by_requirement={}),
        repo_root=tmp_path,
        authority_scope="contract_testing",
        measurement_root_execution_binding=measurement_execution_binding(tmp_path),
    )
    cycle = SimpleNamespace(
        terminal_kind="acquisition_required",
        cycle_index=1,
        revision_request=SimpleNamespace(
            strategy_payload={"acquisition_request": {field_name: [construct]}}
        ),
    )

    resolutions, candidate_plan = _inspect_unresolved_n7_constructs(
        controller, problem, cycle, tmp_path
    )
    assert resolutions is not None
    resolution = next(item for item in resolutions if item.query.construct == construct)
    assert resolution.state == "not_established"
    assert resolution.binding is None
    records_by_requirement = {
        item.compiled_requirement_ref: item for item in candidate_plan.acquisition_records
    }
    assert records_by_requirement[
        resolution.query.requirement_id
    ].capability_requirement_resolutions == (resolution,)


def test_n7_direct_and_profile_construct_union_persists_without_dispatch_receipt(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionWorldSnapshot,
        RecordedAcquisitionOwnerGateway,
    )

    problem = _problem("n7_direct_profile_construct_union")
    world = AcquisitionWorldSnapshot(world_ref="world:n7:direct-profile-union")
    problem = problem.model_copy(
        update={"runtime_hints": {"n7_world_snapshot": world.model_dump(mode="json")}}
    )
    controller = GenerationCycleController(
        artifact_store=FileSystemCAS(tmp_path / "compiler-and-route"),
        acquisition_owner_gateway=RecordedAcquisitionOwnerGateway(artifacts_by_requirement={}),
        authority_scope="contract_testing",
        measurement_root_execution_binding=measurement_execution_binding(tmp_path),
    )
    cycle = SimpleNamespace(
        terminal_kind="acquisition_required",
        cycle_index=1,
        revision_request=SimpleNamespace(
            strategy_payload={
                "acquisition_request": {
                    "required_constructs": ["direct_required_unique_probe"],
                    "construct_refs": ["direct_ref_unique_probe"],
                    "scenario_profile": {
                        "profile_id": "profile:n7-conjunctive",
                        "required_constructs": ["profile_top_unique_probe"],
                        "candidate_construct_proposals": ["profile_candidate_only"],
                    },
                    "context": {
                        "scope_profile": {
                            "profile_id": "profile:n7-conjunctive",
                            "required_constructs": ["profile_context_unique_probe"],
                        }
                    },
                    "candidate_construct_proposals": ["direct_candidate_only"],
                }
            }
        ),
    )

    resolutions, candidate_plan = _inspect_unresolved_n7_constructs(
        controller, problem, cycle, tmp_path
    )
    assert resolutions is not None
    queries = tuple(item.query.construct for item in resolutions)
    assert set(queries) == {
        "direct_required_unique_probe",
        "direct_ref_unique_probe",
        "profile_top_unique_probe",
        "profile_context_unique_probe",
    }
    assert "profile_candidate_only" not in queries
    assert "direct_candidate_only" not in queries
    records_by_requirement = {
        item.compiled_requirement_ref: item for item in candidate_plan.acquisition_records
    }
    for resolution in resolutions:
        record = records_by_requirement[resolution.query.requirement_id]
        assert record.capability_requirement_resolutions == (resolution,)
        assert record.capability_requirement_resolutions[0].state == "not_established"


@pytest.mark.parametrize(
    ("field_name", "field_value"),
    [
        ("required_constructs", None),
        ("construct_refs", None),
        ("candidate_construct_proposals", None),
        (
            "scenario_profile",
            {"profile_id": "profile:n7-null", "required_evidence_constructs": None},
        ),
        (
            "context",
            {
                "scope_profile": {
                    "profile_id": "profile:n7-null-context",
                    "topic_proposals": None,
                }
            },
        ),
    ],
)
def test_n7_malformed_construct_alias_is_typed_refused(
    field_name: str,
    field_value: object,
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionWorldSnapshot,
        RecordedAcquisitionOwnerGateway,
    )
    from polisyos.runtime.quality.generation_cycle import GenerationCycleError

    problem = _problem("n7_malformed_direct_construct")
    world = AcquisitionWorldSnapshot(world_ref="world:n7:null-alias")
    problem = problem.model_copy(
        update={"runtime_hints": {"n7_world_snapshot": world.model_dump(mode="json")}}
    )
    controller = GenerationCycleController(
        acquisition_owner_gateway=RecordedAcquisitionOwnerGateway(artifacts_by_requirement={}),
        authority_scope="contract_testing",
        measurement_root_execution_binding=measurement_execution_binding(tmp_path),
    )
    cycle = SimpleNamespace(
        terminal_kind="acquisition_required",
        cycle_index=1,
        selected_candidate_ref="candidate:n7:null-alias",
        revision_request=SimpleNamespace(
            strategy_payload={
                "acquisition_request": {
                    "required_data_families": ["production_msme_panel"],
                    field_name: field_value,
                }
            }
        ),
    )

    with pytest.raises(GenerationCycleError) as raised:
        controller._run_n7_acquisition_if_requested(problem, cycle=cycle)

    assert raised.value.code == "n7_cycle_substrate_context_invalid"
    assert "profile_constructs_wrong_type" in str(raised.value)


@pytest.mark.parametrize(
    ("domain", "reason"),
    [("", "domain_empty"), (None, "domain_wrong_type")],
)
def test_n7_reports_compiler_domain_refusal_without_changing_candidate_request(
    domain: object,
    reason: str,
) -> None:
    """Malformed internal domain input remains an addressable compiler refusal."""
    problem = _problem("n7_invalid_domain").model_copy(update={"domain": domain})
    request = {"required_data_families": ["production_msme_panel"]}
    with pytest.raises(generation_cycle_module.GenerationCycleError) as raised:
        GenerationCycleController(authority_scope="contract_testing")._n7_data_requirement_basis(
            problem, acquisition_request=request
        )
    assert raised.value.code == "n7_scenario_domain_invalid"
    assert raised.value.source_refusal_code == "scenario_domain_input_invalid"
    assert f"scenario_domain_input_invalid:{reason}:domain" in str(raised.value)
    assert request == {"required_data_families": ["production_msme_panel"]}


def test_n7_candidate_only_proposal_does_not_suppress_scope_fallback() -> None:
    problem = _problem("n7_candidate_only_proposal")
    controller = GenerationCycleController(authority_scope="contract_testing")

    specs, resolutions = controller._n7_data_requirement_basis(
        problem,
        acquisition_request={
            "required_data_families": ["production_msme_panel"],
            "candidate_construct_proposals": ["candidate_only_future_construct"],
        },
    )

    assert specs
    assert all(
        spec.metadata["scope_profile"]["profile_id"]
        == f"design-problem:{problem.design_problem_id}"
        for spec in specs
    )
    assert resolutions is None or all(
        item.query.construct != "candidate_only_future_construct" for item in resolutions
    )


def test_n5_pins_default_graph_and_plan_before_loading_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing a default view cannot redirect a selected JSON read."""
    from polisyos.core.artifacts import artifact_manifest_profile_sha256
    from polisyos.core.security.tenant_context import tenant_scope

    witness = _owner_program_graph_n5_witness(tmp_path, income_values=(1000.0, 2000.0))
    try:
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            request = witness.port._build_joint_simulation_request(
                candidate=witness.candidate,
                problem=witness.problem,
            )
            plan = request.engine_plan[0]
            refs = (plan.program_graph_ref, plan.exec_plan_ref)
            assert all(ref.manifest_profile_sha256 is None for ref in refs)
            pins = {
                str(ref.artifact_id): artifact_manifest_profile_sha256(
                    witness.store.get_manifest(ref)
                )
                for ref in refs
            }
            observed: dict[str, list[str | None]] = {key: [] for key in pins}
            raw = witness.store.get_raw_manifest_bytes

            def rotating_default(ref: Any, *, manifest_profile_sha256: str | None = None) -> bytes:
                key = str(getattr(ref, "artifact_id", ref))
                if key in pins:
                    selected = manifest_profile_sha256 or getattr(
                        ref, "manifest_profile_sha256", None
                    )
                    if observed[key] and selected != pins[key]:
                        pytest.fail("N5 resolved a mutable default after selecting the artifact")
                    observed[key].append(selected)
                return raw(ref, manifest_profile_sha256=manifest_profile_sha256)

            monkeypatch.setattr(witness.store, "get_raw_manifest_bytes", rotating_default)
            bound, _ = witness.port._bound_program_plan(request, plan)
            assert bound.program_store is not None
            for key, seen in observed.items():
                assert seen[:2] == [None, pins[key]], (key, seen)
    finally:
        witness.store.close()


@pytest.mark.parametrize("artifact_role", ["program_graph", "exec_plan", "state_snapshot"])
def test_owner_program_graph_n5_refuses_profileless_selected_json_semantic_inputs(
    tmp_path: Path,
    artifact_role: str,
) -> None:
    """Each semantic N5 JSON read refuses a present sidecar with its CanonInfo removed."""
    from polisyos.common.canonical_profile import CanonicalProfileRefusalError
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.quality.world_model_record import world_model_artifact_views

    witness = _owner_program_graph_n5_witness(
        tmp_path,
        income_values=(1000.0, 2000.0),
        select_program_graph_view=False,
    )
    try:
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            request = witness.port._build_joint_simulation_request(
                candidate=witness.candidate,
                problem=witness.problem,
            )
        plan = request.engine_plan[0]
        views = world_model_artifact_views(request.world_model_record)
        target = {
            "program_graph": plan.program_graph_ref,
            "exec_plan": plan.exec_plan_ref,
            "state_snapshot": views.bound_state_snapshot_ref,
        }[artifact_role]
        assert target is not None
        assert target.manifest_profile_sha256 is None
        # Change the actual disposable manifest so both the bounded wrapper
        # reader and the ordinary selected JSON reader see the same corruption.
        store = FileSystemCAS(tmp_path / "owner-runtime-cas")
        path = store._manifest_path_for_ref(target.artifact_id, None)
        assert path.resolve().is_relative_to(tmp_path.resolve())
        assert path.stat().st_nlink == 1
        payload = json.loads(path.read_bytes())
        assert payload.pop("canon") is not None
        path.write_bytes(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
        with (
            tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"),
            pytest.raises(CanonicalProfileRefusalError, match="canon_profile_absent"),
        ):
            witness.port._bound_program_plan(request, plan)
    finally:
        witness.store.close()


def test_owner_program_graph_n5_requires_core_json_reader_before_store_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A base-only store is refused before N5 reads any selected artifact bytes."""
    from polisyos.core.security.tenant_context import tenant_scope

    witness = _owner_program_graph_n5_witness(
        tmp_path,
        income_values=(1000.0, 2000.0),
        select_program_graph_view=False,
    )

    class BaseOnlyFacade:
        def __init__(self, target: FileSystemCAS) -> None:
            self.target = target
            self.payload_reads = 0
            self.manifest_reads = 0
            self.verify_calls = 0

        def __getattr__(self, name: str) -> object:
            if name == "get_raw_manifest_bytes":
                raise AttributeError(name)
            if name == "get_bytes":
                return self._get_bytes
            if name == "get_manifest":
                return self._get_manifest
            if name == "verify":
                return self._verify
            return getattr(self.target, name)

        def _get_bytes(self, artifact_id: ArtifactRef | str) -> bytes:
            self.payload_reads += 1
            return self.target.get_bytes(artifact_id)

        def _get_manifest(self, artifact_id: ArtifactRef | str) -> object:
            self.manifest_reads += 1
            return self.target.get_manifest(artifact_id)

        def _verify(self, artifact_id: ArtifactRef | str) -> object:
            self.verify_calls += 1
            return self.target.verify(artifact_id)

    try:
        with tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"):
            request = witness.port._build_joint_simulation_request(
                candidate=witness.candidate,
                problem=witness.problem,
            )
        weak_store = BaseOnlyFacade(witness.store)
        monkeypatch.setattr(witness.port, "_artifact_store", weak_store)
        with (
            tenant_scope(None, tenant_id="tenant-n5-owner", cell_id="cell-n5-owner"),
            pytest.raises(WorldModelRecordError) as raised,
        ):
            witness.port._bound_program_plan(request, request.engine_plan[0])

        assert raised.value.code == "n5_runtime_store_core_json_reader_unavailable"
        assert weak_store.payload_reads == 0
        assert weak_store.manifest_reads == 0
        assert weak_store.verify_calls == 0
    finally:
        witness.store.close()


def test_n7_measurement_reader_requires_admitted_scope_before_supplier_reads() -> None:
    from polisyos.runtime.quality.data_forge_binding import (
        FabricMeasurementRootBindingError,
        resolve_measurement_root_evidence,
    )

    supplier_reads: list[str] = []

    class SupplierSpy:
        def get_bytes(self, *_args, **_kwargs):
            supplier_reads.append("get_bytes")
            raise AssertionError("scope check must precede supplier reads")

        def get_manifest(self, *_args, **_kwargs):
            supplier_reads.append("get_manifest")
            raise AssertionError("scope check must precede supplier reads")

    with pytest.raises(
        FabricMeasurementRootBindingError,
        match="measurement_root_execution_scope_not_established",
    ):
        resolve_measurement_root_evidence(
            store=SupplierSpy(),
            measurement_root=object(),
            catalog=object(),
            providers=None,
        )

    assert supplier_reads == []


@pytest.mark.parametrize("envelope_profile", [None, "sha256:" + "c" * 64])
def test_n7_measurement_root_requires_exact_selected_manifest_profile(
    tmp_path: Path, envelope_profile: str | None
) -> None:
    from polisyos.core import artifacts
    from polisyos.pdc import ArtifactEnvelope, ArtifactRef
    from polisyos.runtime.quality.data_forge_binding import (
        FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION,
    )
    from polisyos.runtime.quality.generation_cycle import GenerationCycleError

    profile = "sha256:" + "b" * 64
    artifact_id = "sha256:" + "a" * 64
    envelope_ref = ArtifactRef(
        artifact_id=artifact_id,
        artifact_type="BaseDataset",
        content_hash=artifact_id,
        schema_ref=FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION,
        uri=f"cas://{artifact_id}",
        version="v2",
    )
    envelope = ArtifactEnvelope(
        ref=envelope_ref,
        payload_ref=artifact_id,
        payload_manifest_profile_sha256=envelope_profile,
        payload_schema_ref=FABRIC_MEASUREMENT_ROOT_SCHEMA_VERSION,
        lifecycle_state="shadow",
        created_by={"kind": "producer"},
        producer_operation={"operation_id": "controlled-test"},
    )
    payload_ref = artifacts.ArtifactRef(
        artifact_id=artifacts.ArtifactID(artifact_id),
        kind="policyos.gy.measurement_root_payload",
        media_type="application/json",
        manifest_profile_sha256=profile,
    )
    controller = GenerationCycleController(
        authority_scope="contract_testing",
        measurement_root_execution_binding=measurement_execution_binding(tmp_path),
    )

    with pytest.raises(GenerationCycleError, match="measurement root envelope identity mismatch"):
        controller._validate_n7_acq01_measurement_root_custody(
            _problem("n7_profile_selector_mismatch"),
            measurement_root=envelope,
            measurement_payload_ref=payload_ref,
            data_snapshot_ref=payload_ref,
            store=object(),
            acquisition_receipt=object(),
            active_requirement_ref="active-n7",
        )


@pytest.mark.asyncio
async def test_n4_generic_ingress_refuses_missing_rank_before_grounding() -> None:
    class _UnrankedOwnerPort:
        async def __call__(self, problem: DesignProblem, *, cycle_index: int) -> object:
            del problem, cycle_index
            candidate = _Candidate(
                candidate_id="candidate_unranked_owner",
                atom=_Atom("candidate_unranked_owner", "sha256:" + "4" * 64),
                diversity_key=("grant", "firms", "unranked", "controlled"),
            )
            return _GenerationResult(
                status="generated", candidates=(candidate,), surrogate_rankings=()
            )

    controller = GenerationCycleController(
        generation_port=_UnrankedOwnerPort(),
        authority_scope="contract_testing",
        repo_root=REPO_ROOT,
    )

    with pytest.raises(GenerationCycleError, match="n4_surrogate_ranking_coverage_incomplete"):
        await controller._generate_node(
            {"problem": _problem("n4_unranked_owner_rank"), "cycle_index": 0}
        )


def test_n4_generic_rank_ingress_preserves_explicit_zero() -> None:
    result = SimpleNamespace(
        status="generated",
        candidates=(SimpleNamespace(candidate_id="candidate_zero_rank"),),
        surrogate_rankings=(
            _Ranking(candidate_id="candidate_zero_rank", score=0.0, voi_estimate=0.0),
        ),
    )

    assert generation_cycle_module._ranking_by_candidate(result) == {
        "candidate_zero_rank": (0.0, 0.0)
    }


@pytest.mark.parametrize(
    ("rankings", "error_code"),
    [
        (
            (
                SimpleNamespace(
                    candidate_id="candidate_ranked",
                    score=float("nan"),
                    voi_estimate=0.1,
                ),
            ),
            "n4_surrogate_ranking_non_finite",
        ),
        (
            (
                SimpleNamespace(candidate_id="candidate_ranked", score=0.1, voi_estimate=0.2),
                SimpleNamespace(candidate_id="candidate_ranked", score=0.3, voi_estimate=0.4),
            ),
            "n4_surrogate_ranking_duplicate",
        ),
        (
            (
                SimpleNamespace(candidate_id="candidate_ranked", score=0.1, voi_estimate=0.2),
                SimpleNamespace(candidate_id="candidate_foreign", score=0.3, voi_estimate=0.4),
            ),
            "n4_surrogate_ranking_foreign_candidate",
        ),
        (
            (SimpleNamespace(candidate_id="candidate_ranked", score=None, voi_estimate=0.1),),
            "n4_surrogate_ranking_malformed",
        ),
        ((), "n4_surrogate_ranking_coverage_incomplete"),
    ],
)
def test_n4_generic_rank_ingress_rejects_malformed_or_incomplete_rows(
    rankings: tuple[object, ...], error_code: str
) -> None:
    result = SimpleNamespace(
        status="generated",
        candidates=(SimpleNamespace(candidate_id="candidate_ranked"),),
        surrogate_rankings=rankings,
    )

    with pytest.raises(GenerationCycleError, match=error_code):
        generation_cycle_module._ranking_by_candidate(result)


def test_n4_candidate_scenario_route_remains_explicitly_unranked() -> None:
    result = generation_cycle_module._N4CandidateScenarioGenerationResult(
        status="generated",
        candidates=(SimpleNamespace(candidate_id="candidate_scenario"),),
    )

    assert generation_cycle_module._ranking_by_candidate(result) == {}


def _generic_n5_scoped_source_case(tmp_path: Path, *, tenant_id: str) -> dict[str, object]:
    """Persist a terminal N4 source whose real scope can be replayed by N5."""
    from dataclasses import replace

    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.runtime.quality import design_generation as n4
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.generation_source import GenerationSourceRepository
    from tests.unit.runtime.quality.test_cycle_substrate import _cycle_context

    problem = _problem("generic_n5_scoped_source")
    context = _cycle_context(
        domain=problem.domain,
        design_problem_ref=cycle_job_design_problem_ref(problem),
    )
    context_job_ref = ArtifactRef(
        artifact_id="sha256:" + "a" * 64,
        kind="runtime.quality.cycle_substrate_context_job",
        media_type="application/json",
    )
    profile_ref = ArtifactRef(
        artifact_id="sha256:" + "b" * 64,
        kind="runtime.quality.generic_cycle_simulation_profile",
        media_type="application/json",
    )
    store = FileSystemCAS(tmp_path / "generic-n5-scoped-source-cas")
    run_id = "generic-n5-run"
    source_run_id = "generic-n5-source-run"
    job_id = "generic-n5-job"
    cell_id = "generic-n5-cell"
    result = n4.GenerationUnderAResult(
        status="generation_unavailable",
        design_problem_ref=cycle_job_design_problem_ref(problem),
        model_id="synthetic-c2",
        preflight=n4.ModelProfilePreflight(
            status="gateway_unavailable",
            model_id="synthetic-c2",
        ),
        diversity_report=n4.GenerationDiversityReport(
            min_required=1,
            candidate_count=0,
            unique_diversity_key_count=0,
        ),
    )
    organ = replace(result.as_organ_run(), cycle_substrate_context=context)
    source_ref = GenerationSourceRepository(store).persist_ref(
        run_id=source_run_id,
        cycle_index=0,
        problem=problem,
        organ=organ,
        execution_scope="contract_testing",
        job_id=job_id,
        expected_run_id=run_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        context_job_ref=context_job_ref,
        profile_ref=profile_ref,
    )
    return {
        "cell_id": cell_id,
        "context": context,
        "context_job_ref": context_job_ref,
        "job_id": job_id,
        "problem": problem,
        "profile_ref": profile_ref,
        "run_id": run_id,
        "source_ref": source_ref,
        "source_run_id": source_run_id,
        "store": store,
        "tenant_id": tenant_id,
    }


def _generic_n5_scope_owner_and_handoff(
    case: dict[str, object],
) -> tuple[Any, Any, Any]:
    """Build only typed N5 call-boundary values around the actual CAS source."""
    from polisyos.runtime.quality.cycle_substrate import cycle_job_profile_selection_ref
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationAdmissionOwner,
        GenericCycleSimulationContextHandoffV1,
        GenericCycleSimulationProfileV1,
    )

    problem = case["problem"]
    context = case["context"]
    store = case["store"]
    profile = GenericCycleSimulationProfileV1.model_construct(
        profile_id="generic-n5-test-profile",
        profile_selection_ref=cycle_job_profile_selection_ref(problem),
        profile_selection_kind="problem",
        content_hash="sha256:" + "c" * 64,
    )
    handoff = GenericCycleSimulationContextHandoffV1.model_construct(
        context=context,
        context_job_ref=case["context_job_ref"],
        profile=profile,
        profile_ref=case["profile_ref"],
        job_id=case["job_id"],
        run_id=case["run_id"],
        tenant_id=case["tenant_id"],
        cell_id=case["cell_id"],
    )
    owner = GenericCycleSimulationAdmissionOwner(profiles=(), store=store)
    return owner, handoff, profile


@pytest.mark.parametrize(
    ("call_site", "tenant_id", "cell_id", "expected_reason"),
    [
        (
            "request_builder",
            "tenant-scoped",
            "generic-n5-cell",
            "generic_cycle_simulation_n4_candidate_not_in_source",
        ),
        (
            "request_builder",
            "tenant-foreign",
            "generic-n5-cell",
            "generation_source_owner_profile_mismatch",
        ),
        (
            "request_builder",
            "tenant-scoped",
            "cell-foreign",
            "generation_source_owner_profile_mismatch",
        ),
        (
            "controller",
            "tenant-scoped",
            "generic-n5-cell",
            "generic_cycle_simulation_n4_candidate_not_in_source",
        ),
        (
            "controller",
            "tenant-foreign",
            "generic-n5-cell",
            "generation_source_owner_profile_mismatch",
        ),
        (
            "controller",
            "tenant-scoped",
            "cell-foreign",
            "generation_source_owner_profile_mismatch",
        ),
    ],
)
def test_generic_n5_consumers_replay_scoped_source_before_using_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    call_site: str,
    tenant_id: str,
    cell_id: str,
    expected_reason: str,
) -> None:
    """Both generic N5 consumers use real source bytes and enforce tenant scope."""
    from tests.unit.runtime.quality.test_generic_n5_source_replay import (
        assert_generic_n5_consumers_replay_scoped_source_before_using_candidate,
    )

    assert_generic_n5_consumers_replay_scoped_source_before_using_candidate(
        tmp_path,
        monkeypatch,
        call_site=call_site,
        tenant_id=tenant_id,
        cell_id=cell_id,
        expected_reason=expected_reason,
    )


def test_n7_data_requirement_basis_keeps_noncanonical_typed_gap_ahead_of_stale_hint() -> None:
    problem = _problem().model_copy(
        update={"runtime_hints": {"n7_data_requirement_specs": (_n7_data_requirement_spec(),)}}
    )
    gap = l1_variable_availability_requirement_gap(
        candidate_id="candidate_generic_gap",
        candidate_content_hash="sha256:" + "1" * 64,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        availability=L1VariableAvailability(
            variable_id="generic_gap_measure",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://controlled-test/generic-gap-measure",
        ),
        authority_level="research",
    )
    families, limitation = generation_cycle_module._n7_compiler_families_for_source_gap(
        problem,
        acquisition_request={
            "driver": "acquire_data:value_panel_data_missing",
            "requirement_gap": gap.model_dump(mode="json"),
        },
        source_gap=gap,
    )
    basis = GenerationCycleController()._n7_data_requirement_basis_with_report(
        problem,
        acquisition_request={
            "required_data_families": families,
            "requirement_gap": gap.model_dump(mode="json"),
        },
    )

    assert families == ("generic_gap_measure",)
    assert limitation is None
    assert basis.specs == tuple(basis.compilation_report.specs)
    assert all(spec != gap for spec in basis.specs)
    assert basis.unbound_input_fields == (
        "acquisition_request.requirement_gap",
        "runtime_hints.n7_data_requirement_specs",
    )


def test_n7_dotted_source_driver_preserves_versioned_and_legacy_replay() -> None:
    """Derive source issue bytes from the producer and retain the old projection."""
    problem = _problem()
    atom = _canonical_n7_test_atom(
        problem, candidate_id="candidate_cycle_1", target_world_slot="policy_outcome_slot"
    )
    grounding = generation_cycle_module._grounding_unavailable(
        "candidate_cycle_1",
        issue_codes=("acquire_data:fixture.retained_family",),
        candidate_content_hash=atom.content_hash,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        authority_level=problem.authority_profile.requested_authority_level,
    )
    value = ValuePortObservation(status="value_pending_n8", candidate_id="candidate_cycle_1")
    counterexample = generation_cycle_module._counterexample_record(
        problem=problem,
        cycle_index=0,
        candidate_id="candidate_cycle_1",
        grounding=grounding,
        value_port=value,
    )
    common = {
        "problem": problem,
        "cycle_index": 0,
        "candidate_id": "candidate_cycle_1",
        "terminal_kind": "acquisition_required",
        "counterexample": counterexample,
        "grounding": grounding,
        "value_port": value,
    }
    legacy = generation_cycle_module._default_revision_request(**common)
    current = generation_cycle_module._default_revision_request(**common, source_issue_rule=True)
    old_request = legacy.strategy_payload["acquisition_request"]
    new_request = current.strategy_payload["acquisition_request"]
    assert old_request["driver"] == "retained_family"
    assert "n7_source_join_rule" not in old_request
    assert new_request["driver"] == "acquire_data:fixture.retained_family"
    assert new_request["n7_source_driver_rule"] == "policyos.runtime.n7_source_driver.v1"
    assert new_request["n7_source_join_rule"] == "policyos.runtime.n7_source_compiler_join.v1"
    source, refusal = generation_cycle_module._n7_bound_source_gap(
        problem,
        grounding=grounding,
        value_port=value,
        selected_candidate_ref="candidate_cycle_1",
        selected_candidate_content_hash=atom.content_hash,
        design_problem_basis_ref=gy_content_hash(problem.model_dump(mode="json")),
        acquisition_request=new_request,
    )
    assert source == grounding.acquisition_requirement and refusal is None
    _source, refusal = generation_cycle_module._n7_bound_source_gap(
        problem,
        grounding=grounding,
        value_port=value,
        selected_candidate_ref="candidate_cycle_1",
        selected_candidate_content_hash=atom.content_hash,
        design_problem_basis_ref=gy_content_hash(problem.model_dump(mode="json")),
        acquisition_request={**new_request, "driver": "retained_family"},
    )
    assert refusal == "unbound_requirement_input_refused"


@pytest.mark.asyncio
async def test_n7_grounding_gap_with_unestablished_basis_survives_fresh_reader(
    tmp_path: Path,
    n7_complete_catalog_source: tuple[Path, Any],
) -> None:
    """A real missing-CGF gap yields an honest persisted refusal, not a job error."""
    from dataclasses import replace

    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerBindingError,
        AcquisitionPlannerReport,
        load_acquisition_planner_report,
        plan_evidence_acquisition,
        run_acquisition_closed_loop,
        validate_persisted_data_requirement_compilation_report,
    )

    class _ObserveOwner:
        def __init__(self) -> None:
            self.calls: list[object] = []

        def acquire(self, *, record: object, compiled_requirement_spec: object) -> None:
            self.calls.append((record, compiled_requirement_spec))

    class _WithoutDisposition:
        async def __call__(self, problem: DesignProblem, *, cycle_index: int) -> Any:
            generated = await _CgfGenerationPort()(problem, cycle_index=cycle_index)
            return replace(generated, grounding_dispositions=())

    problem = _problem("n7_unestablished_grounding_gap")
    owner = _ObserveOwner()
    source_root, catalog_source = n7_complete_catalog_source
    assert current_catalog_serving_source() is catalog_source
    controller = GenerationCycleController(
        generation_port=_WithoutDisposition(),
        acquisition_owner_gateway=owner,
        generated_at=datetime(2026, 10, 30, tzinfo=UTC),
        grounding_port=PolicyGroundingPort(),
        value_port=PendingN8ValuePort(),
        authority_scope="contract_testing",
        repo_root=source_root,
        catalog_serving_source=catalog_source,
        artifact_store=FileSystemCAS(tmp_path / ".tmp/n6-generation-source-cas"),
    )
    run = await controller.run(problem, budget_state=_budget(), max_cycles=1)
    cycle = run.cycles[0]
    assert cycle.terminal_kind == "acquisition_required"
    assert cycle.grounding.acquisition_requirement is not None
    assert "cgf_disposition_missing" in cycle.grounding.issue_codes
    assert cycle.acquisition_routing_report is not None, cycle.counterexample.diagnostic.model_dump(
        mode="json"
    )
    assert cycle.acquisition_routing_report_ref is not None
    assert controller._source_repository is not None
    fresh = FileSystemCAS.open_existing_read_only(tmp_path / ".tmp/n6-generation-source-cas")
    report = load_acquisition_planner_report(fresh, cycle.acquisition_routing_report_ref)
    assert report == cycle.acquisition_routing_report
    assert report.requirement_basis_binding is not None
    resolution = report.requirement_basis_binding.resolution
    assert resolution.state == resolution.basis_grade == "not_established"
    assert report.status == "blocked"
    assert report.basis_limitation_code == "requirement_basis_not_established"
    assert report.cost_estimation_status == "not_estimated"
    assert report.acquisition_records == ()
    assert cycle.acquisition_receipt is None
    assert cycle.acquisition_cost_basis_record is None
    assert owner.calls == []
    # A caller may still explore this real source gap as a candidate, but its
    # unestablished compiler basis must survive both planner and DTO reader.
    candidate = plan_evidence_acquisition(
        run_id="unestablished-candidate",
        gaps=(cycle.grounding.acquisition_requirement.to_acquisition_gap(),),
        requirement_basis_binding=report.requirement_basis_binding,
        generated_at=report.generated_at,
    )
    assert candidate.status == "warn"
    assert candidate.basis_limitation_code == "requirement_basis_not_established_candidate_only"
    candidate_payload = candidate.model_dump(mode="json")
    assert AcquisitionPlannerReport.model_validate(candidate_payload) == candidate
    with pytest.raises(ValueError, match="acquisition_planner_basis_limitation_grade_mismatch"):
        AcquisitionPlannerReport.model_validate(
            {**candidate_payload, "basis_limitation_code": "consumer_declared_basis_candidate_only"}
        )
    planned = controller._plan_n7_requirement_gap_if_requested(problem, cycle=cycle)
    assert planned is not None
    assert controller._source_repository is not None
    with pytest.raises(
        AcquisitionPlannerBindingError, match="n7_basis_refusal_must_not_dispatch_owner"
    ):
        run_acquisition_closed_loop(
            run_id=planned.report.run_id,
            acquisition_request=planned.acquisition_request,
            data_requirement_specs=planned.basis.specs,
            world_snapshot=planned.world_snapshot,
            capability_requirement_resolutions=planned.basis.capability_resolutions,
            requirement_basis_binding=planned.report.requirement_basis_binding,
            design_problem=problem,
            owner_gateway=owner,
            generated_at=planned.report.generated_at,
            planner_report=planned.report,
            planner_report_ref=planned.report_ref,
            artifact_store=controller._source_repository.store,
            require_persisted_planner_report=True,
        )
    assert owner.calls == []
    assert (
        validate_persisted_data_requirement_compilation_report(
            fresh, report.requirement_basis_binding
        )
        == ()
    )
    assert (
        generation_cycle_module.GenerationCycleRecord.model_validate(cycle.model_dump(mode="json"))
        == cycle
    )


def test_n7_candidate_basis_missing_route_refuses_and_reopens_with_strict_readback(
    tmp_path: Path,
) -> None:
    """A real candidate compiler plus a different source gap cannot imply authority."""
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerReport,
        bind_acquisition_planner_report,
        load_acquisition_planner_report,
        n7_planner_input_content_hash,
        persist_and_verify_acquisition_planner_report,
        persist_and_verify_data_requirement_compilation_report,
        plan_evidence_acquisition,
        validate_persisted_acquisition_planner_report,
    )

    problem = _problem("n7_candidate_missing_route")
    request = {"required_data_families": ("basis_family_a",)}
    basis = GenerationCycleController()._n7_data_requirement_basis_with_report(
        problem, acquisition_request=request
    )
    assert basis.compilation_report.requirement_basis.state == "established"
    assert basis.compilation_report.requirement_basis.basis_grade == "consumer_asserted"
    assert basis.specs
    store = FileSystemCAS(tmp_path / "candidate-basis-cas")
    binding = persist_and_verify_data_requirement_compilation_report(
        store, basis.compilation_report, expected_scenario_id=problem.design_problem_id
    )
    source_gap = l1_variable_availability_requirement_gap(
        candidate_id="candidate-a",
        candidate_content_hash="sha256:" + "1" * 64,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        availability=L1VariableAvailability(
            variable_id="different_family_b",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://test/different-family-b",
        ),
        authority_level=problem.authority_profile.requested_authority_level,
    )
    routed, reason = generation_cycle_module._n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=basis.specs,
        capability_resolutions=basis.capability_resolutions,
        strict_family=True,
    )
    assert routed == ()
    assert reason == "requirement_gap_not_compiled"
    generated_at = datetime(2026, 10, 30, tzinfo=UTC)
    world = AcquisitionWorldSnapshot(world_ref="world://candidate-basis")
    context_hash = n7_planner_input_content_hash(
        run_id="candidate-basis-route",
        acquisition_request=request,
        compiled_requirement_specs=basis.specs,
        world_snapshot=world,
        capability_requirement_resolutions=basis.capability_resolutions,
        requirement_basis_binding=binding,
        design_problem=problem,
        generated_at=generated_at,
    )
    candidate = plan_evidence_acquisition(
        run_id="candidate-positive",
        gaps=[gap.to_acquisition_gap() for gap in basis.routed_compiler_gaps],
        generated_at=generated_at,
        requirement_basis_binding=binding,
    )
    assert candidate.acquisition_records
    assert candidate.status == "warn"
    assert candidate.basis_limitation_code == "consumer_declared_basis_candidate_only"
    with pytest.raises(ValueError, match="acquisition_planner_basis_limitation_grade_mismatch"):
        AcquisitionPlannerReport.model_validate(
            {
                **candidate.model_dump(mode="json"),
                "basis_limitation_code": "requirement_basis_not_established_candidate_only",
            }
        )
    assert any(
        gate["code"] == "acquisition_planner_candidate_basis" and gate["status"] == "warn"
        for gate in acquisition_planner_module.acquisition_planner_scorecard_gates(
            candidate, canary_kind="production"
        )
    )
    report = plan_evidence_acquisition(
        run_id="candidate-basis-route",
        gaps=(),
        generated_at=generated_at,
        requirement_basis_binding=binding,
    )
    assert report.status == "blocked"
    assert report.basis_limitation_code == "unbound_requirement_input_refused"
    assert report.authority_boundary["provided_gap_set"] == (
        "empty",
        "source_compiler_route_completeness_not_established",
    )
    assert report.cost_estimation_status == "not_estimated"
    assert report.acquisition_records == ()
    report = bind_acquisition_planner_report(report, planning_context_hash=context_hash)
    ref = persist_and_verify_acquisition_planner_report(store, report)
    fresh = FileSystemCAS.open_existing_read_only(tmp_path / "candidate-basis-cas")
    loaded = load_acquisition_planner_report(fresh, ref)
    assert loaded == report
    issues = validate_persisted_acquisition_planner_report(
        fresh,
        ref,
        loaded,
        expected_scenario_id=problem.design_problem_id,
        expected_compiled_requirement_ref=source_gap.compiled_requirement_ref,
    )
    assert {issue["code"] for issue in issues} == {
        "acquisition_planner_basis_refusal",
        "acquisition_compiled_requirement_not_in_basis",
    }

    payload = loaded.model_dump(mode="json")
    for bad, message in (
        (
            {**payload, "basis_limitation_code": "requirement_gap_not_compiled"},
            "acquisition_planner_empty_gap_basis_mismatch",
        ),
        ({**payload, "status": "pass"}, "acquisition_planner_basis_limitation_status_mismatch"),
        (
            {**payload, "status": "warn"},
            "acquisition_planner_basis_refusal_must_block_without_records",
        ),
    ):
        with pytest.raises(ValueError, match=message):
            AcquisitionPlannerReport.model_validate(bad)


def test_n7_candidate_mixed_report_retains_blocked_severity_after_reopen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blocked record dominates a candidate basis warning on the fresh DTO."""
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerReport,
        bind_acquisition_planner_report,
        load_acquisition_planner_report,
        n7_planner_input_content_hash,
        persist_and_verify_acquisition_planner_report,
        persist_and_verify_data_requirement_compilation_report,
        plan_evidence_acquisition,
    )

    original = _problem("n7_candidate_blocked_mix")
    problem = original.model_copy(
        update={
            "authority_profile": original.authority_profile.model_copy(
                update={"requested_authority_level": "production"}
            )
        }
    )
    request = {"required_data_families": ("firm_survival",)}
    basis = GenerationCycleController()._n7_data_requirement_basis_with_report(
        problem, acquisition_request=request
    )
    assert basis.compilation_report.requirement_basis.basis_grade == "consumer_asserted"
    store = FileSystemCAS(tmp_path / "blocked-mix-cas")
    binding = persist_and_verify_data_requirement_compilation_report(
        store, basis.compilation_report, expected_scenario_id=problem.design_problem_id
    )
    source_gap = l1_variable_availability_requirement_gap(
        candidate_id="candidate-a",
        candidate_content_hash="sha256:" + "2" * 64,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        availability=L1VariableAvailability(
            variable_id="firm_survival",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://test/firm-survival",
        ),
        authority_level=problem.authority_profile.requested_authority_level,
    )
    compiled, limitation = generation_cycle_module._n7_route_compiler_gaps(
        source_gap=source_gap,
        specs=basis.specs,
        capability_resolutions=basis.capability_resolutions,
        strict_family=True,
    )
    assert limitation is None
    assert compiled
    first_gaps = generation_cycle_module._n7_source_semantic_planning_gaps(
        source_gap=source_gap,
        compiler_gaps=compiled,
        specs=basis.specs,
    )
    other_source = l1_variable_availability_requirement_gap(
        candidate_id="candidate-b",
        candidate_content_hash="sha256:" + "4" * 64,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        availability=L1VariableAvailability(
            variable_id="firm_survival",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://test/firm-survival-second-candidate",
        ),
        authority_level=problem.authority_profile.requested_authority_level,
    )
    other_compiled, other_limitation = generation_cycle_module._n7_route_compiler_gaps(
        source_gap=other_source,
        specs=basis.specs,
        capability_resolutions=basis.capability_resolutions,
        strict_family=True,
    )
    assert other_limitation is None
    other_gaps = generation_cycle_module._n7_source_semantic_planning_gaps(
        source_gap=other_source,
        compiler_gaps=other_compiled,
        specs=basis.specs,
    )
    gaps = (*first_gaps, *other_gaps)
    # The first ranked action is ineligible; the second gap defaults to an
    # eligible acquisition. The blocked report must dispatch neither.

    voi = {
        "decisions": [
            {
                "decision_id": "voi:blocked-candidate-gap",
                "recommended_action": "survey",
                "metadata": {
                    "requirement_gap_id": source_gap.requirement_gap_id,
                    "acquisition_strategy": "survey",
                },
                "expected_value": 1,
                "expected_cost": 0,
            }
        ]
    }
    generated_at = datetime(2026, 10, 30, tzinfo=UTC)
    with pytest.raises(
        acquisition_planner_module.AcquisitionPlannerBindingError,
        match="n7_blocked_candidate_reader_rollout_not_admitted",
    ):
        plan_evidence_acquisition(
            run_id="blocked-mix",
            gaps=gaps,
            voi_report=voi,
            generated_at=generated_at,
            requirement_basis_binding=binding,
        )
    legacy_shape = plan_evidence_acquisition(
        run_id="blocked-mix",
        gaps=gaps,
        voi_report=voi,
        generated_at=generated_at,
    )
    new_reader_value = AcquisitionPlannerReport.model_validate(
        {
            **legacy_shape.model_dump(mode="json"),
            "requirement_basis_binding": binding.model_dump(mode="json"),
            "basis_limitation_code": "consumer_declared_basis_candidate_only",
        }
    )
    with pytest.raises(
        acquisition_planner_module.AcquisitionPlannerBindingError,
        match="n7_blocked_candidate_reader_rollout_not_admitted",
    ):
        acquisition_planner_module.persist_acquisition_planner_report(store, new_reader_value)
    monkeypatch.setattr(
        acquisition_planner_module, "_N7_BLOCKED_CANDIDATE_REPORT_EMISSION_ENABLED", True
    )
    report = plan_evidence_acquisition(
        run_id="blocked-mix",
        gaps=gaps,
        voi_report=voi,
        generated_at=generated_at,
        requirement_basis_binding=binding,
    )
    assert report.status == "blocked"
    assert any(row.status == "blocked" for row in report.acquisition_records)
    assert any(row.status != "blocked" for row in report.acquisition_records)
    assert report.basis_limitation_code == "consumer_declared_basis_candidate_only"
    assert report.cost_estimation_status is None
    context_hash = n7_planner_input_content_hash(
        run_id="blocked-mix",
        acquisition_request=request,
        compiled_requirement_specs=basis.specs,
        world_snapshot=AcquisitionWorldSnapshot(world_ref="world://blocked-mix"),
        capability_requirement_resolutions=basis.capability_resolutions,
        requirement_basis_binding=binding,
        design_problem=problem,
        generated_at=generated_at,
    )
    report = bind_acquisition_planner_report(report, planning_context_hash=context_hash)
    ref = persist_and_verify_acquisition_planner_report(store, report)
    fresh = FileSystemCAS.open_existing_read_only(tmp_path / "blocked-mix-cas")
    loaded = load_acquisition_planner_report(fresh, ref)
    assert loaded == report

    class _ObserveOwner:
        def __init__(self) -> None:
            self.calls: list[object] = []

        def acquire(self, *, record: object, compiled_requirement_spec: object) -> None:
            self.calls.append((record, compiled_requirement_spec))

    owner = _ObserveOwner()
    with pytest.raises(
        acquisition_planner_module.AcquisitionPlannerBindingError,
        match="n7_basis_refusal_must_not_dispatch_owner",
    ):
        acquisition_planner_module.run_acquisition_closed_loop(
            run_id="blocked-mix",
            acquisition_request=request,
            data_requirement_specs=basis.specs,
            world_snapshot=AcquisitionWorldSnapshot(world_ref="world://blocked-mix"),
            capability_requirement_resolutions=basis.capability_resolutions,
            requirement_basis_binding=binding,
            design_problem=problem,
            owner_gateway=owner,
            generated_at=generated_at,
            planner_report=loaded,
            planner_report_ref=ref,
            artifact_store=store,
            require_persisted_planner_report=True,
        )
    assert owner.calls == []
    # The old v1 reader admitted a warn report with a blocked row and no
    # limitation; preserve its bytes, but its new consumer must fail closed.
    legacy = AcquisitionPlannerReport.model_validate(
        {**loaded.model_dump(mode="json"), "status": "warn", "basis_limitation_code": None}
    )
    legacy = bind_acquisition_planner_report(legacy, planning_context_hash=context_hash)
    legacy_ref = acquisition_planner_module.persist_acquisition_planner_report(store, legacy)
    legacy_bytes = store.get_bytes(legacy_ref)
    legacy_read = load_acquisition_planner_report(fresh, legacy_ref)
    assert legacy_read == legacy
    assert fresh.get_bytes(legacy_ref) == legacy_bytes
    assert store.get_manifest(legacy_ref).artifact_schema.version == "1.1"
    gates = acquisition_planner_module.acquisition_planner_scorecard_gates(
        legacy_read, canary_kind="production"
    )
    gate = next(gate for gate in gates if gate["code"] == "acquisition_planner_basis_inconsistent")
    assert gate["status"] == "fail"
    assert gate["blocking"]
    assert gate["evidence_ref"] is None
    from polisyos.runtime.quality import scorecard as scorecard_owner

    failure = scorecard_owner._blocking_failure_from_gate(gate)
    assert failure["code"] == "acquisition_planner_basis_inconsistent"


def test_n7_provided_empty_gap_set_does_not_claim_known_route_absence(
    tmp_path: Path,
) -> None:
    """A real routable compiler/source pair survives an omitted caller gap."""
    from polisyos.data_requirement import DataRequirementCompiler
    from polisyos.runtime.quality.acquisition_planner import (
        bind_acquisition_planner_report,
        load_acquisition_planner_report,
        n7_planner_input_content_hash,
        persist_and_verify_acquisition_planner_report,
        persist_and_verify_data_requirement_compilation_report,
        plan_evidence_acquisition,
        validate_persisted_acquisition_planner_report,
    )
    from polisyos.runtime.quality.capability_resolver import RequirementToCapabilityResolver

    problem = _problem("n7_omitted_routable_gap")
    request = {
        "required_data_families": ("production_msme_panel",),
        "required_constructs": ("firm_survival",),
    }
    # The original scenario adapter produced a consumer-asserted basis in
    # R165. Use the real claim-ledger compiler and real governed resolver with
    # one declared construct to exercise its recomputed basis.
    resolver = RequirementToCapabilityResolver.governed_fixture(REPO_ROOT)
    compiler_report = DataRequirementCompiler(
        capability_resolver=resolver
    ).compile_for_claim_ledger(
        run_id="run-n7-omitted-routable-gap",
        scenario_id=problem.design_problem_id,
        claim_ledger={
            "claims": [
                {
                    "claim_id": "claim:firm-survival",
                    "claim_family": "implementation",
                    "claim_type": "implementation",
                    "claim_use": "decision_support",
                    "text": "Business continuity outcome.",
                    "metadata": {"required_constructs": ["firm_survival"]},
                    "facet_refs": [],
                    "authority_profile_refs": ["authority_profile.test"],
                    "concept_spine_refs": ["concept://business-continuity"],
                }
            ]
        },
        facet_snapshots=(),
        obligation_graph={"blocking_frontier": []},
        authority_profile_refs=("authority_profile.test",),
    )
    resolution = compiler_report.requirement_basis
    assert resolution.state == "established"
    assert resolution.source == "governed_capability_resolution"
    assert resolution.basis_grade == "recomputed"
    resolutions = compiler_report.capability_requirement_resolutions
    assert resolutions is not None
    assert tuple(item.query.construct for item in resolutions) == ("firm_survival",)
    assert all(item.state == "binding_returned" for item in resolutions)
    assert any(ref.startswith("capability-index:") for ref in resolution.source_refs)
    assert compiler_report.specs
    store = FileSystemCAS(tmp_path / "omitted-gap-cas")
    binding = persist_and_verify_data_requirement_compilation_report(
        store, compiler_report, expected_scenario_id=problem.design_problem_id
    )
    source = l1_variable_availability_requirement_gap(
        candidate_id="candidate-omitted-gap",
        candidate_content_hash="sha256:" + "3" * 64,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        availability=L1VariableAvailability(
            variable_id="production_msme_panel",
            status="unavailable",
            dataset_count=0,
            metric_binding_count=0,
            observation_count=0,
            coverage_ref="repo://test/omitted-gap",
        ),
        authority_level=problem.authority_profile.requested_authority_level,
    )
    routed, reason = generation_cycle_module._n7_route_compiler_gaps(
        source_gap=source,
        specs=compiler_report.specs,
        capability_resolutions=resolutions,
        strict_family=True,
    )
    assert reason is None
    assert routed
    matched = next(
        row for row in routed if source.requirement_gap_id in row.scenario_requirement_refs
    )
    assert isinstance(matched.compiled_requirement_ref, str)
    timestamp = datetime(2026, 10, 30, tzinfo=UTC)
    run_id = "n7-omitted-routable-gap"
    context_hash = n7_planner_input_content_hash(
        run_id=run_id,
        acquisition_request=request,
        compiled_requirement_specs=compiler_report.specs,
        world_snapshot=AcquisitionWorldSnapshot(world_ref="world://omitted-gap"),
        capability_requirement_resolutions=resolutions,
        requirement_basis_binding=binding,
        design_problem=problem,
        generated_at=timestamp,
    )
    positive = plan_evidence_acquisition(
        run_id=run_id,
        gaps=[row.to_acquisition_gap() for row in routed],
        requirement_basis_binding=binding,
        generated_at=timestamp,
    )
    omitted = plan_evidence_acquisition(
        run_id=run_id,
        gaps=(),
        requirement_basis_binding=binding,
        generated_at=timestamp,
    )
    assert positive.acquisition_records
    assert omitted.acquisition_records == ()
    assert omitted.status == "blocked"
    assert omitted.cost_estimation_status == "not_estimated"
    assert omitted.basis_limitation_code == "unbound_requirement_input_refused"
    assert omitted.authority_boundary["provided_gap_set"] == (
        "empty",
        "source_compiler_route_completeness_not_established",
    )
    assert omitted.basis_limitation_code != "requirement_gap_not_compiled"
    positive = bind_acquisition_planner_report(positive, planning_context_hash=context_hash)
    omitted = bind_acquisition_planner_report(omitted, planning_context_hash=context_hash)
    assert positive.planning_binding_hash != omitted.planning_binding_hash
    positive_ref = persist_and_verify_acquisition_planner_report(store, positive)
    omitted_ref = persist_and_verify_acquisition_planner_report(store, omitted)
    fresh = FileSystemCAS.open_existing_read_only(tmp_path / "omitted-gap-cas")
    assert load_acquisition_planner_report(fresh, positive_ref) == positive
    assert load_acquisition_planner_report(fresh, omitted_ref) == omitted
    assert not validate_persisted_acquisition_planner_report(
        fresh,
        positive_ref,
        positive,
        expected_scenario_id=problem.design_problem_id,
        expected_compiled_requirement_ref=matched.compiled_requirement_ref,
    )
    assert {
        issue["code"]
        for issue in validate_persisted_acquisition_planner_report(
            fresh,
            omitted_ref,
            omitted,
            expected_scenario_id=problem.design_problem_id,
            expected_compiled_requirement_ref=matched.compiled_requirement_ref,
        )
    } == {"acquisition_planner_basis_refusal"}


def test_n7_unbound_empty_input_without_compiler_binding_cannot_complete() -> None:
    """An empty caller input is blocked even without a compiler binding."""
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerBindingError,
        AcquisitionPlannerReport,
        acquisition_planner_scorecard_gates,
        plan_evidence_acquisition,
        run_acquisition_closed_loop,
    )

    report = plan_evidence_acquisition(run_id="no-compiler", gaps=())
    assert report.status == "blocked"
    assert report.requirement_basis_binding is None
    assert report.basis_limitation_code is None
    # The v1 schema forbids a cost status without a basis limitation. The
    # existing boundary map explicitly preserves the unestimated outcome.
    assert report.cost_estimation_status is None
    assert report.authority_boundary["provided_gap_set"] == (
        "empty",
        "source_compiler_route_completeness_not_established",
    )
    assert report.authority_boundary["cost_estimation"] == ("not_estimated",)
    assert AcquisitionPlannerReport.model_validate(report.model_dump(mode="json")) == report
    gates = acquisition_planner_scorecard_gates(report, canary_kind="production")
    assert any(gate["status"] == "fail" and gate["blocking"] for gate in gates)
    with pytest.raises(
        AcquisitionPlannerBindingError, match="n7_basis_refusal_must_not_dispatch_owner"
    ):
        run_acquisition_closed_loop(
            run_id="no-compiler",
            acquisition_request={},
            data_requirement_specs=(),
            world_snapshot=AcquisitionWorldSnapshot(world_ref="world://no-compiler"),
        )


def test_n7_ambiguous_compiler_needs_preserve_a_blocked_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    n7_complete_catalog_source: tuple[Path, Any],
) -> None:
    """A live verified NL job still needs one selected acquisition occurrence."""
    import asyncio

    from polisyos.runtime.quality.acquisition_planner import load_acquisition_planner_report
    from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref
    from polisyos.runtime.quality.design_problem import (
        DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY,
        DESIGN_PROBLEM_V3_SCHEMA_VERSION,
        CandidateAcquisitionIntentEnvelopeV1,
        CandidateAcquisitionIntentV1,
    )
    from polisyos.runtime.quality.substrate_registry import (
        build_substrate_registry_from_existing_catalogs,
    )
    from tests.unit.remediation import test_acq_01 as acq01

    class _UnexpectedOwner:
        def acquire(self, **kwargs: object) -> None:
            raise AssertionError("ambiguous candidate scope reached the acquisition owner")

    original = _problem("n7_ambiguous_candidate_scope")
    raw_request = (
        "Compare firm_survival for firms in Ukraine in 2025 and 2026, "
        "using annual observation time."
    )
    first_need = original.evidence_acquisition_needs.needs[0]
    second_need = first_need.model_copy(update={"need_id": "comparator_data"})
    intent_payload = {
        "need_id": first_need.need_id,
        "construct_ref": {"value": "firm_survival", "source_excerpt": "firm_survival"},
        "geography": {"value": "UA", "source_excerpt": "Ukraine"},
        "population": {"value": "firms", "source_excerpt": "firms"},
        "time_start": {"value": "2026", "source_excerpt": "2026"},
        "time_end": {"value": "2026", "source_excerpt": "2026"},
        "time_role": {"value": "observation_time", "source_excerpt": "observation time"},
        "granularity": {"value": "annual", "source_excerpt": "annual"},
    }
    first_intent = CandidateAcquisitionIntentV1.model_validate(intent_payload)
    second_intent = CandidateAcquisitionIntentV1.model_validate(
        {
            **intent_payload,
            "need_id": second_need.need_id,
            "time_start": {"value": "2025", "source_excerpt": "2025"},
            "time_end": {"value": "2025", "source_excerpt": "2025"},
        }
    )
    envelope = CandidateAcquisitionIntentEnvelopeV1(intents=(first_intent, second_intent))
    for intent in envelope.intents:
        intent.validate_request_support(raw_request)
    problem = original.model_copy(
        update={
            "schema_version": DESIGN_PROBLEM_V3_SCHEMA_VERSION,
            "problem_statement": raw_request,
            "domain": "fiscal_credit",
            "nl_provenance": original.nl_provenance.model_copy(update={"raw_request": raw_request}),
            "jurisdiction_time": original.jurisdiction_time.model_copy(update={"region": "UA-30"}),
            "candidate_lever_space": original.candidate_lever_space.model_copy(
                update={
                    "candidate_levers": [
                        original.candidate_lever_space.candidate_levers[0].model_copy(
                            update={"target_slot": "government.balance"}
                        )
                    ]
                },
            ),
            "evidence_acquisition_needs": original.evidence_acquisition_needs.model_copy(
                update={"needs": [first_need, second_need]}
            ),
            "runtime_hints": {
                DESIGN_PROBLEM_CANDIDATE_ACQUISITION_RUNTIME_KEY: envelope.model_dump(mode="json")
            },
        }
    )
    problem = DesignProblem.model_validate(problem.model_dump(mode="python"))
    source_root, catalog_source = n7_complete_catalog_source
    assert current_catalog_serving_source() is catalog_source
    monkeypatch.setattr(acq01, "REPO_ROOT", source_root)

    with acq01._acq01_verified_job_execution(tmp_path, problem) as job:
        scope = job.verified_scope
        problem = problem.model_copy(
            update={
                "nl_provenance": problem.nl_provenance.model_copy(
                    update={
                        "source_context": {
                            "job_id": scope.job_id,
                            "run_id": scope.run_id,
                            "tenant_id": scope.tenant_id,
                            "cell_id": scope.cell_id,
                        }
                    }
                )
            }
        )
        observer = _UnexpectedOwner()
        controller = GenerationCycleController(
            generation_port=_CgfGenerationPort(target_world_slots=("government.balance",)),
            value_port=_DataGapValuePort(),
            authority_scope="contract_testing",
            repo_root=source_root,
            catalog_serving_source=catalog_source,
            artifact_store=job.store,
            acquisition_owner_gateway=observer,
            generated_at=datetime(2026, 10, 30, tzinfo=UTC),
        )
        run = asyncio.run(controller.run(problem, budget_state=_budget(), max_cycles=1))
        cycle = run.cycles[0]
        assert cycle.terminal_kind == "acquisition_required"
        assert cycle.acquisition_routing_report is not None
        assert cycle.acquisition_routing_report.authority_boundary[
            "candidate_scope_limitations"
        ] == ("candidate_acquisition_intent_owner_not_established",)
        request = cycle.revision_request.strategy_payload["acquisition_request"]
        assert "candidate_acquisition_need_id" not in request
        source_gap, source_refusal = generation_cycle_module._n7_cycle_source_gap(
            problem, cycle=cycle, acquisition_request=request
        )
        assert source_gap is not None and source_refusal is None

        registry = build_substrate_registry_from_existing_catalogs(source_root)
        entry_hashes = tuple(entry.entry_content_hash for entry in registry.entries)
        world = generation_cycle_module._build_boundary_world_model_record(
            repo_root=source_root,
            problem=problem,
            outcome=problem.outcome_of_interest.target_variable,
            policy_slot_ids=("government.balance",),
            substrate_registry=registry,
            selected_registry_entry_hashes=entry_hashes,
        )
        context = build_cycle_substrate_context(
            design_problem_ref=cycle_job_design_problem_ref(problem),
            domain=problem.domain,
            substrate_registry=registry,
            selected_registry_entry_hashes=entry_hashes,
            world_model_record=world,
            intervention_substrate=None,
            candidate_levers=(),
            transport_context=None,
            source_pack_content_hash=None,
            substrate_input_content_hash=None,
        )
        scoped_controller = GenerationCycleController(
            authority_scope="contract_testing",
            repo_root=source_root,
            catalog_serving_source=catalog_source,
            artifact_store=job.store,
            acquisition_owner_gateway=observer,
            cycle_substrate_context=context,
            candidate_cycle_verified_nl_job_scope=scope,
        )

        planned = scoped_controller._plan_n7_requirement_gap_if_requested(problem, cycle=cycle)
        assert planned is not None
        reason = "candidate_acquisition_intent_selection_ambiguous"
        assert planned.basis.routing_limitation_code == reason
        assert planned.basis.routed_source_gap is None
        assert planned.basis.routed_compiler_gaps == ()
        assert planned.cost_basis is None
        fresh = FileSystemCAS(job.store.root).for_tenant(scope.tenant_id, scope.cell_id)
        report = load_acquisition_planner_report(fresh, planned.report_ref)
        assert report == planned.report
        assert report.status == "blocked"
        assert report.basis_limitation_code == "unbound_requirement_input_refused"
        assert report.cost_estimation_status == "not_estimated"
        assert report.acquisition_records == ()
        assert report.authority_boundary["candidate_scope_limitations"] == (reason,)
        assert "acquisition_dispatch" in report.authority_boundary["may_not_use_for"]
        assert (
            scoped_controller._run_n7_acquisition_if_requested(
                problem, cycle=cycle, planned_route=planned
            )
            is None
        )

        for selected_id, expected_limitation in (
            ("nonexistent_need", "candidate_acquisition_intent_not_selected"),
            (None, "candidate_acquisition_intent_need_selection_unbound"),
            (first_need.need_id, None),
        ):
            selected_request = {**request, "candidate_acquisition_need_id": selected_id}
            selected_revision = cycle.revision_request.model_copy(
                update={
                    "strategy_payload": {
                        **cycle.revision_request.strategy_payload,
                        "acquisition_request": selected_request,
                    }
                }
            )
            selected_cycle = cycle.model_copy(update={"revision_request": selected_revision})
            profile, limitation = scoped_controller._n7_candidate_acquisition_scope_profile(
                problem,
                envelope.intents,
                acquisition_request=selected_request,
                cycle=selected_cycle,
                request_binding_refused=False,
            )
            assert limitation == expected_limitation
            if expected_limitation is None:
                assert profile is not None
                assert profile["candidate_occurrence"]["need_id"] == first_need.need_id
                assert profile["time_window"] == {"start": "2026", "end": "2026"}
            else:
                assert profile is None


@pytest.mark.asyncio
async def test_n7_blocked_candidate_plan_does_not_cost_or_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    n7_complete_catalog_source: tuple[Path, Any],
) -> None:
    """The real generation path keeps a blocked mixed candidate uncosted."""
    from polisyos.runtime.quality.acquisition_planner import load_acquisition_planner_report

    class _ObserveOwner:
        def __init__(self) -> None:
            self.calls: list[object] = []

        def acquire(self, *, record: object, compiled_requirement_spec: object) -> None:
            self.calls.append((record, compiled_requirement_spec))

    original = _problem("n7_blocked_candidate_generation")
    problem = original.model_copy(
        update={
            "authority_profile": original.authority_profile.model_copy(
                update={"requested_authority_level": "production"}
            )
        }
    )
    owner = _ObserveOwner()
    source_root, catalog_source = n7_complete_catalog_source
    assert current_catalog_serving_source() is catalog_source
    controller = GenerationCycleController(
        generation_port=_CgfGenerationPort(),
        value_port=_DataGapValuePort(),
        authority_scope="contract_testing",
        repo_root=source_root,
        catalog_serving_source=catalog_source,
        artifact_store=FileSystemCAS(tmp_path / ".tmp/n6-generation-source-cas"),
        acquisition_owner_gateway=owner,
        generated_at=datetime(2026, 10, 30, tzinfo=UTC),
    )
    run = await controller.run(problem, budget_state=_budget(), max_cycles=1)
    cycle = run.cycles[0]
    assert cycle.acquisition_routing_report is not None, cycle.counterexample.diagnostic.model_dump(
        mode="json"
    )
    assert cycle.acquisition_routing_report.basis_limitation_code == (
        "consumer_declared_basis_candidate_only"
    )
    original_planner = generation_cycle_module.plan_evidence_acquisition

    def _plan_with_ineligible_ranking(**kwargs: Any) -> Any:
        gap = kwargs["gaps"][0]
        assert gap.mandatory_gate_state.value == "non_overridable"
        return original_planner(
            **kwargs,
            voi_report={
                "decisions": [
                    {
                        "decision_id": "voi:ineligible-data-survey",
                        "metadata": {
                            "requirement_gap_id": gap.gap_id,
                            "acquisition_strategy": "survey",
                        },
                        "expected_value": 1,
                        "expected_cost": 0,
                    }
                ]
            },
        )

    monkeypatch.setattr(
        acquisition_planner_module, "_N7_BLOCKED_CANDIDATE_REPORT_EMISSION_ENABLED", True
    )
    monkeypatch.setattr(generation_cycle_module, "_N7_SOURCE_SEMANTIC_EMISSION_ENABLED", True)
    monkeypatch.setattr(
        generation_cycle_module, "plan_evidence_acquisition", _plan_with_ineligible_ranking
    )
    planned = controller._plan_n7_requirement_gap_if_requested(problem, cycle=cycle)
    assert planned is not None
    assert planned.report.status == "blocked"
    assert planned.report.basis_limitation_code == "consumer_declared_basis_candidate_only"
    assert planned.cost_basis is None
    assert controller._source_repository is not None
    fresh = FileSystemCAS.open_existing_read_only(tmp_path / ".tmp/n6-generation-source-cas")
    assert load_acquisition_planner_report(fresh, planned.report_ref) == planned.report
    assert (
        controller._run_n7_acquisition_if_requested(
            problem,
            cycle=cycle,
            planner_report=planned.report,
            planner_report_ref=planned.report_ref,
            planned_route=planned,
        )
        is None
    )
    assert owner.calls == []
