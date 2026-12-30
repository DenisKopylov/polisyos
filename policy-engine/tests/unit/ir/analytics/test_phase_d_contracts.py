from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable

import pytest
from pydantic import BaseModel, ValidationError

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.ir_adapter import ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.foundry.methods.catalog.causal.strategic import (
    PerformativeLoopSpec,
    persist_strategic_solve_artifacts,
    solve_strategic_response,
)
from polisyos.ir.analytics import strategic as strategic_api
from polisyos.ir.analytics.abstraction import (
    AbstractionCertificate,
    AbstractionPreservationType,
    FiniteStateAbstractionMap,
    VariableStateAbstraction,
    abstraction_error_bound_spec,
    abstraction_recommendation_margin_required,
    load_abstraction_certificate,
    load_finite_state_abstraction_map,
    persist_abstraction_certificate,
    persist_finite_state_abstraction_map,
    verify_finite_state_exact_abstraction,
)
from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, GraphType
from polisyos.ir.analytics.causal_queries import InterventionSpec
from polisyos.ir.analytics.distributional import (
    CausalAssumptionCard,
    CohortDimension,
    CouplingDiagnostics,
    DiscreteDistributionSummary,
    DistributionalBoundUniformity,
    DistributionalCouplingStatus,
    DistributionalEffectBundle,
    DistributionalJustification,
    DistributionalProofArtifact,
    DistributionalProofTarget,
    DistributionalReport,
    DistributionBin,
    ImpactDirection,
    MetricUnit,
    OrdinalPovertyEstimate,
    OrdinalPovertyReport,
    WinnersLosersTable,
    load_causal_assumption_card,
    load_distributional_effect_bundle,
    load_distributional_proof_artifact,
    load_distributional_report,
    load_ordinal_poverty_report,
    persist_causal_assumption_card,
    persist_discrete_distribution_summary,
    persist_distributional_effect_bundle,
    persist_distributional_proof_artifact,
    persist_distributional_report,
    persist_ordinal_poverty_report,
)
from polisyos.ir.analytics.dynamic_regime import RuntimeSupportStatus
from polisyos.ir.analytics.strategic import (
    ComputeBudget as IRComputeBudget,
)
from polisyos.ir.analytics.strategic import (
    FiniteStrategicPayoffTable,
    MeanFieldEquilibriumCertificate,
    MeanFieldMacroSimulationConfig,
    PerformativeLoopAnalysisScope,
    PerformativeLoopProofFamily,
    PerformativeLoopStabilityStatus,
    StrategicAdmissibilityRecord,
    StrategicDecompositionStatus,
    StrategicEquilibriumConcept,
    StrategicEquilibriumDescriptor,
    StrategicFallbackMode,
    StrategicGameClass,
    StrategicResponseBundle,
    StrategicSCM,
    StrategicSolutionConcept,
    StrategicTractabilityClass,
    compile_intervention_spec_to_mean_field_perturbation,
    load_mean_field_equilibrium_certificate,
    load_mean_field_macro_simulation_config,
    load_mean_field_perturbation_spec,
    load_performative_shift_summary,
    load_strategic_decomposition_certificate,
    load_strategic_payoff_table,
    load_strategic_response_bundle,
    load_strategic_scm,
    persist_mean_field_equilibrium_certificate,
    persist_mean_field_macro_simulation_config,
    persist_mean_field_perturbation_spec,
    persist_strategic_payoff_table,
    persist_strategic_response_bundle,
    persist_strategic_scm,
    strategic_admissibility_record_for,
    strategic_admissibility_records,
)
from polisyos.ir.analytics.structural_causal_model import (
    MechanismFamily,
    MechanismSource,
    NodeMechanism,
    StructuralCausalModelSpec,
)
from polisyos.ir.artifacts import ArtifactStore, get_json_artifact, put_json_artifact
from polisyos.ir.artifacts.contracts import ArtifactSelector
from polisyos.ir.kernel import base as kernel_base
from polisyos.ir.model_layer.canon import CanonSpec
from polisyos.ir.registry.refs import (
    ArtifactRefModel,
    EstimandASTRef,
    FiniteStateAbstractionMapRef,
    MeanFieldEquilibriumCertificateRef,
    MeanFieldMacroSimulationConfigRef,
    MeanFieldPerturbationSpecRef,
    ProofBundleRef,
)
from polisyos.scientist.orchestration.kernel.budgets import ComputeBudget


class _ManifestRecordingStore:
    def __init__(self, store: ArtifactStore) -> None:
        self._store = store
        self.selectors: list[ArtifactSelector] = []
        self._get_manifest: Callable[[ArtifactSelector], object] = store.get_manifest

    def __getattr__(self, name: str) -> object:
        return getattr(self._store, name)

    def get_manifest(self, selector: ArtifactSelector) -> object:
        self.selectors.append(selector)
        return self._get_manifest(selector)


def _artifact_id(ch: str) -> str:
    return f"sha256:{ch * 64}"


def _artifact_ref(ch: str, *, kind: str) -> ArtifactRefModel:
    return ArtifactRefModel(
        artifact_id=_artifact_id(ch),
        kind=kind,
        media_type="application/json",
    )


def _strategic_leaf_routes() -> list[
    tuple[Callable[..., object], Callable[..., object], BaseModel]
]:
    return [
        (
            strategic_api.persist_mean_field_perturbation_spec,
            strategic_api.load_mean_field_perturbation_spec,
            compile_intervention_spec_to_mean_field_perturbation(
                InterventionSpec(type="stochastic", distribution="owner-route"),
                source_intervention_ref=_artifact_ref("1", kind="ir.intervention_certificate"),
                baseline_policy_ref=_artifact_ref("2", kind="ir.policy_recommendation"),
            ),
        ),
        (
            strategic_api.persist_mean_field_macro_simulation_config,
            strategic_api.load_mean_field_macro_simulation_config,
            MeanFieldMacroSimulationConfig(
                population_measure_snapshot_ref=_artifact_ref("3", kind="ir.population_snapshot"),
                coefficient_field_ref=_artifact_ref("4", kind="ir.coefficient_field"),
            ),
        ),
        (
            strategic_api.persist_mean_field_solver_residual_report,
            strategic_api.load_mean_field_solver_residual_report,
            strategic_api.MeanFieldSolverResidualReport(
                converged=True,
                iterations=1,
                tolerance=1.0e-6,
                value_residual_max_abs=0.0,
                policy_fixed_point_residual_max_abs=0.0,
                residual_threshold=1.0e-5,
                within_tolerance=True,
            ),
        ),
        (
            strategic_api.persist_mean_field_mass_conservation_report,
            strategic_api.load_mean_field_mass_conservation_report,
            strategic_api.MeanFieldMassConservationReport(
                mass_sum=1.0,
                mass_sum_error=0.0,
                min_mass=0.0,
                stationary_distribution_residual_max_abs=0.0,
                residual_threshold=1.0e-5,
                mass_threshold=1.0e-5,
                within_tolerance=True,
            ),
        ),
        (
            strategic_api.persist_mean_field_equilibrium_certificate,
            strategic_api.load_mean_field_equilibrium_certificate,
            MeanFieldEquilibriumCertificate(
                intervention_kind="distributional",
                intervention_spec_ref=_artifact_ref("5", kind="ir.mean_field_perturbation_spec"),
                mean_field_model_class="second_order",
                well_posedness={
                    "scm_solvability_ref": _artifact_ref("6", kind="ir.proof_bundle"),
                    "monotonicity_type": "lasry_lions",
                    "convexity_verified": True,
                    "regularity_scope": "Lipschitz_in_measure",
                    "uniqueness_status": "local_stable_branch",
                },
                identification={
                    "graph_semantics": "sigma_separation",
                    "positivity_status": "verified",
                    "selection_rule": "stable_branch",
                    "identified_estimands": ("welfare",),
                },
            ),
        ),
        (
            strategic_api.persist_strategic_closure_summary,
            strategic_api.load_strategic_closure_summary,
            strategic_api.StrategicClosureSummary(
                fallback_mode=StrategicFallbackMode.STRATEGIC_BOUNDS,
                equilibrium_selection_dependence="owner-route",
            ),
        ),
        (
            strategic_api.persist_equilibrium_set_summary,
            strategic_api.load_equilibrium_set_summary,
            strategic_api.EquilibriumSetSummary(),
        ),
        (
            strategic_api.persist_equilibrium_selection_summary,
            strategic_api.load_equilibrium_selection_summary,
            strategic_api.EquilibriumSelectionSummary(
                selected_equilibrium={"agent": "action"},
                equilibrium_selection_dependence="owner-route",
            ),
        ),
        (
            strategic_api.persist_performative_shift_summary,
            strategic_api.load_performative_shift_summary,
            strategic_api.PerformativeShiftSummary(),
        ),
        (
            strategic_api.persist_post_adaptation_policy_value_summary,
            strategic_api.load_post_adaptation_policy_value_summary,
            strategic_api.PostAdaptationPolicyValueSummary(
                fallback_mode=StrategicFallbackMode.STRATEGIC_BOUNDS,
                baseline_policy_value=1.0,
                lower_bound=0.0,
                upper_bound=2.0,
            ),
        ),
        (
            strategic_api.persist_strategic_decomposition_certificate,
            strategic_api.load_strategic_decomposition_certificate,
            strategic_api.StrategicDecompositionCertificate(
                decomposition_status=StrategicDecompositionStatus.BOUNDED,
                cross_world_anchor_defined=False,
            ),
        ),
        (
            strategic_api.persist_strategic_decomposition_failure_card,
            strategic_api.load_strategic_decomposition_failure_card,
            strategic_api.StrategicDecompositionFailureCard(
                failure_code="owner_route_limited",
                message="A bounded fallback applies.",
                fallback_mode=StrategicFallbackMode.STRATEGIC_BOUNDS,
                equilibrium_selection_dependence="owner-route",
            ),
        ),
        (
            strategic_api.persist_strategic_component_bounds_summary,
            strategic_api.load_strategic_component_bounds_summary,
            strategic_api.StrategicComponentBoundsSummary(
                component=strategic_api.StrategicDecompositionComponent.CAUSAL,
                lower_bound=0.0,
                upper_bound=1.0,
            ),
        ),
    ]


def _distribution_summary(outcome_name: str) -> DiscreteDistributionSummary:
    return DiscreteDistributionSummary(
        outcome_name=outcome_name,
        sample_size=10,
        total_weight=10.0,
        weighting_mode="uniform",
        mean_value=2.0,
        min_value=1.0,
        max_value=3.0,
        bins=[
            DistributionBin(
                index=0,
                lower_edge=0.0,
                upper_edge=2.0,
                midpoint=1.0,
                probability=0.4,
                sample_count=4,
            ),
            DistributionBin(
                index=1,
                lower_edge=2.0,
                upper_edge=4.0,
                midpoint=3.0,
                probability=0.6,
                sample_count=6,
            ),
        ],
    )


def _ordinal_poverty_estimate() -> OrdinalPovertyEstimate:
    return OrdinalPovertyEstimate(
        headcount_h=0.5,
        ordinal_intensity_a=0.4,
        ordinal_adjusted_headcount_q=0.2,
        af_m0_baseline=0.18,
        beta=1.0,
        k_threshold=2 / 3,
        n_agents=10,
        n_dimensions=3,
        n_poor=5,
        dimension_weights=(1 / 3, 1 / 3, 1 / 3),
        deprivation_cutoffs=(2, 2, 1),
        dimension_names=("health", "education", "housing"),
        threshold_weights_basis="equal",
        dimension_contributions={"available": True},
        cutoff_diagnostics={"recoding_invariance_bound": 0.0},
        poor_mask=(1, 1, 0, 0, 1, 0, 1, 0, 1, 0),
        breadth_scores=(1.0, 2 / 3, 1 / 3, 0.0, 2 / 3, 0.0, 1.0, 0.0, 2 / 3, 0.0),
        severity_scores=(0.6, 0.3, 0.1, 0.0, 0.4, 0.0, 0.7, 0.0, 0.5, 0.0),
        censored_scores=(0.6, 0.3, 0.0, 0.0, 0.4, 0.0, 0.7, 0.0, 0.5, 0.0),
    )


def test_strategic_leaf_routes_bind_owner_schema_and_profile(tmp_path) -> None:
    store = _ensure_ir_artifact_store(FileSystemCAS(tmp_path / "strategic-owner-routes"))

    class _PayloadReadRecordingStore:
        def __init__(self, wrapped: ArtifactStore) -> None:
            self._wrapped = wrapped
            self.payload_reads = 0

        def __getattr__(self, name: str) -> object:
            return getattr(self._wrapped, name)

        def get_bytes(self, selector: ArtifactSelector) -> bytes:
            self.payload_reads += 1
            return self._wrapped.get_bytes(selector)

    for index, (persist, load, payload) in enumerate(_strategic_leaf_routes()):
        ref = persist(store, payload)
        assert isinstance(ref, ArtifactRefModel)
        expected_ref_type = {
            0: MeanFieldPerturbationSpecRef,
            1: MeanFieldMacroSimulationConfigRef,
            4: MeanFieldEquilibriumCertificateRef,
        }.get(index, ArtifactRefModel)
        assert type(ref) is expected_ref_type

        manifest = store.get_manifest(ref)
        schema = manifest.artifact_schema
        assert schema is not None
        assert manifest.kind == ref.kind
        assert schema.name == ref.kind
        assert schema.version
        loaded = load(store, ref)
        assert isinstance(loaded, BaseModel)
        assert loaded.model_dump(mode="json") == payload.model_dump(mode="json")

        foreign_schema_data = put_json_artifact(
            store,
            payload.model_dump(mode="json"),
            kind=ref.kind,
            schema_name=f"ir.foreign_strategic_owner_{index}",
            schema_version="9.9",
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        assert foreign_schema_data["artifact_id"] == str(ref.artifact_id)
        assert foreign_schema_data["manifest_profile_sha256"] != ref.manifest_profile_sha256
        foreign_schema_ref = ref.model_copy(
            update={"manifest_profile_sha256": foreign_schema_data["manifest_profile_sha256"]}
        )
        generic_view = get_json_artifact(store, foreign_schema_ref)
        assert generic_view == payload.model_dump(mode="json")

        owner_reader = _PayloadReadRecordingStore(store)
        with pytest.raises(ValueError, match="ir_owned_artifact_representation_unregistered"):
            load(owner_reader, foreign_schema_ref)
        assert owner_reader.payload_reads == 0
        assert ref.manifest_profile_sha256 is not None


def test_strategic_generic_leaf_rejects_foreign_kind_with_valid_payload(tmp_path) -> None:
    store = _ensure_ir_artifact_store(FileSystemCAS(tmp_path / "strategic-owner-kind"))
    persist, load, payload = _strategic_leaf_routes()[4]
    ref = persist(store, payload)
    assert isinstance(ref, ArtifactRefModel)
    manifest = store.get_manifest(ref)
    schema = manifest.artifact_schema
    assert schema is not None

    foreign_kind_data = put_json_artifact(
        store,
        payload.model_dump(mode="json"),
        kind="ir.foreign_strategic_kind",
        schema_name=schema.name,
        schema_version=schema.version,
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    assert foreign_kind_data["artifact_id"] == str(ref.artifact_id)
    foreign_kind_ref = ArtifactRefModel.model_validate(foreign_kind_data)
    assert get_json_artifact(store, foreign_kind_ref) == payload.model_dump(mode="json")

    with pytest.raises(ValueError, match="ir_strategic_leaf_owner_mismatch"):
        load(store, foreign_kind_ref)


def test_strategic_generic_leaf_preserves_selected_profile_on_read(tmp_path) -> None:
    from collections.abc import Mapping

    from polisyos.ir.artifacts.contracts import InputRef

    class _PayloadReadRecordingStore:
        def __init__(self, wrapped: ArtifactStore) -> None:
            self._wrapped = wrapped
            self.payload_reads = 0

        def __getattr__(self, name: str) -> object:
            return getattr(self._wrapped, name)

        def get_bytes(self, selector: ArtifactSelector) -> bytes:
            self.payload_reads += 1
            return self._wrapped.get_bytes(selector)

    store = _ensure_ir_artifact_store(FileSystemCAS(tmp_path / "strategic-owner-profile"))
    persist, load, payload = _strategic_leaf_routes()[4]
    first_support_persist, _, first_support_payload = _strategic_leaf_routes()[1]
    second_support_persist, _, second_support_payload = _strategic_leaf_routes()[2]

    first_support_ref = first_support_persist(store, first_support_payload)
    second_support_ref = second_support_persist(store, second_support_payload)
    assert isinstance(first_support_ref, ArtifactRefModel)
    assert isinstance(second_support_ref, ArtifactRefModel)
    assert first_support_ref.manifest_profile_sha256 is not None
    assert second_support_ref.manifest_profile_sha256 is not None
    assert first_support_ref.artifact_id != second_support_ref.artifact_id

    first_input = InputRef(
        artifact_id=first_support_ref.artifact_id,
        role="macro_simulation_configuration",
        manifest_profile_sha256=first_support_ref.manifest_profile_sha256,
    )
    second_input = InputRef(
        artifact_id=second_support_ref.artifact_id,
        role="mean_field_solver_residual",
        manifest_profile_sha256=second_support_ref.manifest_profile_sha256,
    )
    first_ref = persist(store, payload, inputs=(first_input,))
    second_ref = persist(store, payload, inputs=(second_input,))
    assert isinstance(first_ref, ArtifactRefModel)
    assert isinstance(second_ref, ArtifactRefModel)
    assert first_ref.artifact_id == second_ref.artifact_id
    assert first_ref.manifest_profile_sha256 is not None
    assert second_ref.manifest_profile_sha256 is not None
    assert first_ref.manifest_profile_sha256 != second_ref.manifest_profile_sha256

    first_manifest = store.get_manifest(first_ref)
    second_manifest = store.get_manifest(second_ref)
    assert first_manifest.canon == second_manifest.canon
    assert [item.model_dump(mode="python") for item in first_manifest.inputs] == [
        first_input.model_dump(mode="python")
    ]
    assert [item.model_dump(mode="python") for item in second_manifest.inputs] == [
        second_input.model_dump(mode="python")
    ]
    default_manifest = store.get_manifest(first_ref.artifact_id)
    assert [item.model_dump(mode="python") for item in default_manifest.inputs] == [
        first_input.model_dump(mode="python")
    ]

    recording_store = _ManifestRecordingStore(store)
    loaded = load(recording_store, second_ref)
    assert isinstance(loaded, BaseModel)
    assert loaded.model_dump(mode="json") == payload.model_dump(mode="json")
    assert recording_store.selectors
    selected_profiles = [
        selector.get("manifest_profile_sha256")
        if isinstance(selector, dict)
        else getattr(selector, "manifest_profile_sha256", None)
        for selector in recording_store.selectors
    ]
    assert all(profile == second_ref.manifest_profile_sha256 for profile in selected_profiles)

    class _DefaultViewFallbackStore:
        def __init__(self, wrapped: ArtifactStore) -> None:
            self._wrapped = wrapped
            self.payload_reads = 0

        def __getattr__(self, name: str) -> object:
            return getattr(self._wrapped, name)

        @staticmethod
        def _default_selector(selector: ArtifactSelector) -> object:
            if isinstance(selector, Mapping):
                return selector["artifact_id"]
            return getattr(selector, "artifact_id", selector)

        def get_manifest_bytes(self, selector: ArtifactSelector) -> bytes:
            return self._wrapped.get_manifest_bytes(self._default_selector(selector))

        def get_manifest(self, selector: ArtifactSelector) -> object:
            return self._wrapped.get_manifest(self._default_selector(selector))

        def get_bytes(self, selector: ArtifactSelector) -> bytes:
            self.payload_reads += 1
            return self._wrapped.get_bytes(self._default_selector(selector))

    fallback_store = _DefaultViewFallbackStore(store)
    with pytest.raises(ValueError, match="ir_artifact_selected_profile_mismatch"):
        load(fallback_store, second_ref)
    assert fallback_store.payload_reads == 0

    alternate_profile_data = put_json_artifact(
        store,
        payload.model_dump(mode="json"),
        kind=first_ref.kind,
        schema_name=first_manifest.artifact_schema.name,
        schema_version=first_manifest.artifact_schema.version,
        inputs=(second_input,),
        canon_spec=CanonSpec(forbid_floats=False, ensure_ascii=True),
        return_selected_profile=True,
    )
    assert alternate_profile_data["artifact_id"] == str(first_ref.artifact_id)
    assert alternate_profile_data["manifest_profile_sha256"] != second_ref.manifest_profile_sha256
    alternate_profile_ref = ArtifactRefModel.model_validate(alternate_profile_data)
    owner_reader = _PayloadReadRecordingStore(store)
    with pytest.raises(ValueError, match="ir_owned_artifact_profile_refused"):
        load(owner_reader, alternate_profile_ref)
    assert owner_reader.payload_reads == 0


def test_distributional_effect_bundle_round_trip_via_store(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    baseline_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("income")
    )
    counterfactual_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("income")
    )
    quantile_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("quantile_proxy")
    )
    tail_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("tail_proxy")
    )
    ordinal_ref = persist_ordinal_poverty_report(
        _ensure_ir_artifact_store(store),
        OrdinalPovertyReport(
            baseline=_ordinal_poverty_estimate(),
            counterfactual=_ordinal_poverty_estimate().model_copy(
                update={
                    "headcount_h": 0.4,
                    "ordinal_intensity_a": 0.35,
                    "ordinal_adjusted_headcount_q": 0.14,
                    "af_m0_baseline": 0.15,
                    "n_poor": 4,
                }
            ),
            source_simulation_ref="sha256:" + "f" * 64,
        ),
    )

    bundle = DistributionalEffectBundle(
        outcome_name="income",
        justification=DistributionalJustification.SCENARIO,
        baseline_distribution_ref=baseline_ref,
        counterfactual_distribution_ref=counterfactual_ref,
        coupling_ref=None,
        coupling_diagnostics=CouplingDiagnostics(
            mass_conservation_error=0.0,
            support_mismatch_note=None,
            regularization_strength=0.05,
            sinkhorn_iterations=12,
            convergence_delta=1e-8,
            weighting_mode="uniform",
            identifiability_assumptions=["scenario_level_ot_coupling"],
        ),
        wasserstein_distance=0.5,
        quantile_shift_ref=quantile_ref,
        tail_risk_delta_ref=tail_ref,
        ordinal_poverty_ref=ordinal_ref,
        subgroup_distribution_refs=[],
        causal_assumptions=["distributional_estimand_not_proof_kernel_identified"],
        readiness_cap="simulation_ready",
    )

    bundle_ref = persist_distributional_effect_bundle(_ensure_ir_artifact_store(store), bundle)
    loaded = load_distributional_effect_bundle(_ensure_ir_artifact_store(store), bundle_ref)

    assert loaded == bundle
    assert loaded.justification is DistributionalJustification.SCENARIO
    assert loaded.marginal_justification is DistributionalJustification.SCENARIO
    assert loaded.marginal_law_justification is DistributionalJustification.SCENARIO
    assert loaded.coupling_justification is None
    assert loaded.distributional_query_kind == "interventional_law"
    assert loaded.distributional_bounds_refs == []
    assert loaded.marginal_law_proof_ref is None
    assert loaded.ordinal_poverty_ref == ordinal_ref


def test_ordinal_poverty_report_round_trip_via_store(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    baseline = _ordinal_poverty_estimate()
    counterfactual = baseline.model_copy(
        update={
            "headcount_h": 0.3,
            "ordinal_intensity_a": 0.32,
            "ordinal_adjusted_headcount_q": 0.096,
            "af_m0_baseline": 0.12,
            "n_poor": 3,
        }
    )
    report = OrdinalPovertyReport(
        baseline=baseline,
        counterfactual=counterfactual,
        source_simulation_ref="sha256:" + "e" * 64,
        metadata={"run_id": "R_test"},
    )

    ref = persist_ordinal_poverty_report(_ensure_ir_artifact_store(store), report)
    loaded = load_ordinal_poverty_report(_ensure_ir_artifact_store(store), ref)

    assert loaded == report
    assert loaded.deltas["headcount_h"] == pytest.approx(-0.2)
    assert loaded.deltas["ordinal_adjusted_headcount_q"] == pytest.approx(-0.104)


def test_distributional_effect_bundle_uses_weakest_link_semantics(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    baseline_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("income")
    )
    counterfactual_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("income")
    )

    bundle = DistributionalEffectBundle(
        outcome_name="income",
        distributional_query_kind="interventional_law",
        justification=DistributionalJustification.IDENTIFIED,
        marginal_justification=DistributionalJustification.IDENTIFIED,
        marginal_law_justification=DistributionalJustification.IDENTIFIED,
        coupling_justification=DistributionalJustification.SCENARIO,
        baseline_distribution_ref=baseline_ref,
        counterfactual_distribution_ref=counterfactual_ref,
        coupling_ref=baseline_ref,
        coupling_diagnostics=CouplingDiagnostics(
            mass_conservation_error=0.0,
            weighting_mode="uniform",
            identifiability_assumptions=["scenario_level_ot_coupling"],
        ),
        distributional_proof_ref=_artifact_ref("d", kind="ir.distributional_proof_artifact"),
        causal_assumptions=["scenario_level_ot_coupling"],
    )

    assert bundle.justification is DistributionalJustification.SCENARIO
    assert bundle.marginal_justification is DistributionalJustification.IDENTIFIED
    assert bundle.marginal_law_justification is DistributionalJustification.IDENTIFIED
    assert bundle.coupling_justification is DistributionalJustification.SCENARIO


def test_distributional_effect_bundle_rejects_identified_without_proof(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    baseline_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("income")
    )
    counterfactual_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("income")
    )

    with pytest.raises(ValidationError, match="distributional_proof_ref"):
        DistributionalEffectBundle(
            outcome_name="income",
            justification=DistributionalJustification.IDENTIFIED,
            marginal_justification=DistributionalJustification.IDENTIFIED,
            marginal_law_justification=DistributionalJustification.IDENTIFIED,
            baseline_distribution_ref=baseline_ref,
            counterfactual_distribution_ref=counterfactual_ref,
            coupling_diagnostics=CouplingDiagnostics(
                mass_conservation_error=0.0,
                weighting_mode="uniform",
                identifiability_assumptions=[],
            ),
        )


def test_distributional_proof_artifact_round_trip_via_store(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    card = CausalAssumptionCard(
        scope="marginal",
        status="identified_needed",
        theorem_family="id_backdoor",
        assumption_type="consistency",
        description="Consistency links observed and potential outcomes.",
        testable=False,
    )
    card_ref = persist_causal_assumption_card(_ensure_ir_artifact_store(store), card)

    artifact = DistributionalProofArtifact(
        base_proof_ref=ProofBundleRef.model_validate(
            _artifact_ref("a", kind="ir.proof_bundle").model_dump()
        ),
        estimand_ast_ref=EstimandASTRef.model_validate(
            _artifact_ref("b", kind="ir.estimand_ast").model_dump()
        ),
        target=DistributionalProofTarget.CDF,
        bound_uniformity=DistributionalBoundUniformity.IDENTIFIED,
        coupling_status=DistributionalCouplingStatus.NOT_USED,
        theorem_family="id_backdoor",
        assumption_card_refs=[card_ref],
        metadata={"distributional_query_kind": "interventional_law"},
    )

    artifact_ref = persist_distributional_proof_artifact(_ensure_ir_artifact_store(store), artifact)
    loaded_artifact = load_distributional_proof_artifact(
        _ensure_ir_artifact_store(store), artifact_ref
    )
    loaded_card = load_causal_assumption_card(_ensure_ir_artifact_store(store), card_ref)

    assert loaded_artifact == artifact
    assert loaded_artifact.target is DistributionalProofTarget.CDF
    assert loaded_artifact.bound_uniformity is DistributionalBoundUniformity.IDENTIFIED
    assert loaded_card == card


def test_distributional_proof_artifact_rejects_primary_quantile_claim() -> None:
    with pytest.raises(ValidationError, match="derived distributional targets"):
        DistributionalProofArtifact(
            base_proof_ref=ProofBundleRef.model_validate(
                _artifact_ref("a", kind="ir.proof_bundle").model_dump()
            ),
            target=DistributionalProofTarget.QUANTILE,
            bound_uniformity=DistributionalBoundUniformity.IDENTIFIED,
            coupling_status=DistributionalCouplingStatus.NOT_USED,
            theorem_family="id_backdoor",
        )


def test_distributional_proof_artifact_rejects_empty_marginal_claim() -> None:
    with pytest.raises(ValidationError, match="proof or curve refs"):
        DistributionalProofArtifact(
            target=DistributionalProofTarget.CDF,
            bound_uniformity=DistributionalBoundUniformity.NOT_APPLICABLE,
            coupling_status=DistributionalCouplingStatus.NOT_USED,
            theorem_family="distribution_law_scenario",
        )


def test_distributional_proof_artifact_rejects_pointwise_only_derived_bounds() -> None:
    with pytest.raises(ValidationError, match="pointwise-only"):
        DistributionalProofArtifact(
            base_proof_ref=ProofBundleRef.model_validate(
                _artifact_ref("a", kind="ir.proof_bundle").model_dump()
            ),
            target=DistributionalProofTarget.EXPECTED_SHORTFALL,
            derived_from_target=DistributionalProofTarget.CDF,
            bound_uniformity=DistributionalBoundUniformity.POINTWISE_ONLY,
            bounded_curve_ref=_artifact_ref("c", kind="ir.distributional_bounds_bundle"),
            coupling_status=DistributionalCouplingStatus.NOT_USED,
            theorem_family="makarov_bounds",
        )


def test_distributional_effect_bundle_requires_bounds_refs_for_bounded_justification(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    baseline_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("income")
    )
    counterfactual_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("income")
    )

    with pytest.raises(ValidationError, match="distributional_bounds_refs"):
        DistributionalEffectBundle(
            outcome_name="income",
            justification=DistributionalJustification.BOUNDED,
            marginal_justification=DistributionalJustification.BOUNDED,
            marginal_law_justification=DistributionalJustification.BOUNDED,
            baseline_distribution_ref=baseline_ref,
            counterfactual_distribution_ref=counterfactual_ref,
            coupling_diagnostics=CouplingDiagnostics(
                mass_conservation_error=0.0,
                weighting_mode="uniform",
                identifiability_assumptions=[],
            ),
        )


def test_distributional_validation_rejects_non_finite_metrics() -> None:
    with pytest.raises(ValidationError, match="mass_conservation_error"):
        CouplingDiagnostics(
            mass_conservation_error=float("inf"),
            weighting_mode="uniform",
            identifiability_assumptions=[],
        )


def test_distributional_effect_bundle_rejects_nan_wasserstein(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    baseline_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("income")
    )
    counterfactual_ref = persist_discrete_distribution_summary(
        _ensure_ir_artifact_store(store), _distribution_summary("income")
    )

    with pytest.raises(ValidationError, match="wasserstein_distance"):
        DistributionalEffectBundle(
            outcome_name="income",
            justification=DistributionalJustification.SCENARIO,
            baseline_distribution_ref=baseline_ref,
            counterfactual_distribution_ref=counterfactual_ref,
            coupling_ref=None,
            coupling_diagnostics=CouplingDiagnostics(
                mass_conservation_error=0.0,
                weighting_mode="uniform",
                identifiability_assumptions=[],
            ),
            wasserstein_distance=float("nan"),
            quantile_shift_ref=None,
            tail_risk_delta_ref=None,
            subgroup_distribution_refs=[],
            causal_assumptions=[],
        )


def test_legacy_distributional_report_round_trip_unchanged(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    with pytest.raises(ValidationError):
        DistributionalReport(
            breakdowns=[],
            winners_losers=WinnersLosersTable(),
        )

    # Keep the legacy contract strict: one valid breakdown is still required.
    from polisyos.ir.analytics.distributional import CohortImpact, DimensionBreakdown

    valid_report = DistributionalReport(
        breakdowns=[
            DimensionBreakdown(
                dimension=CohortDimension.CUSTOM,
                dimension_label="Custom",
                primary_metric="income_delta",
                primary_metric_unit=MetricUnit.ABSOLUTE,
                cohorts=[
                    CohortImpact(
                        cohort_id="a",
                        cohort_label="A",
                        population_share=0.5,
                        metric_values={"income": 1.0},
                        metric_deltas={"income_delta": 0.2},
                        impact_direction=ImpactDirection.POSITIVE,
                    ),
                    CohortImpact(
                        cohort_id="b",
                        cohort_label="B",
                        population_share=0.5,
                        metric_values={"income": 1.0},
                        metric_deltas={"income_delta": -0.2},
                        impact_direction=ImpactDirection.NEGATIVE,
                    ),
                ],
            )
        ],
        winners_losers=WinnersLosersTable(),
        methodology="agent_aggregation",
    )

    report_ref = persist_distributional_report(_ensure_ir_artifact_store(store), valid_report)
    loaded = load_distributional_report(_ensure_ir_artifact_store(store), report_ref)

    assert loaded == valid_report


def _payoff_table(agent: str) -> FiniteStrategicPayoffTable:
    return FiniteStrategicPayoffTable(
        agent=agent,
        strategic_agents=("leader", "follower"),
        action_spaces={
            "leader": ("invest", "hold"),
            "follower": ("comply", "resist"),
        },
        payoffs={
            "leader=invest|follower=comply": 5.0 if agent == "leader" else 4.0,
            "leader=invest|follower=resist": 1.0 if agent == "leader" else 0.0,
            "leader=hold|follower=comply": 3.0 if agent == "leader" else 1.0,
            "leader=hold|follower=resist": 2.0,
        },
    )


def _finite_state_scm(
    *, macro: bool, mismatch: bool = False, x_one_probability: float = 0.5
) -> StructuralCausalModelSpec:
    x_name = "X" if macro else "X_m"
    y_name = "Y" if macro else "Y_m"
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=[x_name, y_name],
        edges=[CausalEdge(src=x_name, dst=y_name)],
    )
    y_conditional = [
        {"when": {x_name: "0"}, "distribution": {"low": 1.0, "high": 0.0}},
        {
            "when": {x_name: "1"},
            "distribution": {
                "low": 0.0 if not mismatch else 1.0,
                "high": 1.0 if not mismatch else 0.0,
            },
        },
    ]
    return StructuralCausalModelSpec(
        graph=graph,
        mechanisms=[
            NodeMechanism(
                variable=x_name,
                parents=[],
                family=MechanismFamily.EMPIRICAL,
                family_params={
                    "state_space": ["0", "1"],
                    "distribution": {
                        "0": 1.0 - x_one_probability,
                        "1": x_one_probability,
                    },
                },
                source=MechanismSource.DATA_FITTED,
            ),
            NodeMechanism(
                variable=y_name,
                parents=[x_name],
                family=MechanismFamily.EMPIRICAL,
                family_params={
                    "state_space": ["low", "high"],
                    "conditional_distribution": y_conditional,
                },
                source=MechanismSource.DATA_FITTED,
            ),
        ],
    )


def _finite_state_abstraction_map(*, multiple_parents: bool = False) -> FiniteStateAbstractionMap:
    if multiple_parents:
        return FiniteStateAbstractionMap(
            variable_maps=(
                VariableStateAbstraction(
                    micro_variable="X_m", macro_variable="X", state_map={"0": "0", "1": "1"}
                ),
                VariableStateAbstraction(
                    micro_variable="Z_m",
                    macro_variable="Z",
                    state_map={"a": "a", "b": "b", "c": "c"},
                ),
                VariableStateAbstraction(
                    micro_variable="Y_m",
                    macro_variable="Y",
                    state_map={"low": "low", "high": "high"},
                ),
            )
        )
    return FiniteStateAbstractionMap(
        variable_maps=(
            VariableStateAbstraction(
                micro_variable="X_m", macro_variable="X", state_map={"0": "0", "1": "1"}
            ),
            VariableStateAbstraction(
                micro_variable="Y_m",
                macro_variable="Y",
                state_map={"low": "low", "high": "high"},
            ),
        )
    )


def _verify_finite_state_pair(
    micro_scm: StructuralCausalModelSpec,
    macro_scm: StructuralCausalModelSpec,
    abstraction_map: FiniteStateAbstractionMap,
) -> AbstractionCertificate:
    return verify_finite_state_exact_abstraction(
        micro_scm,
        macro_scm,
        abstraction_map,
        micro_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        macro_graph_ref=_artifact_ref("b", kind="ir.causal_graph_model"),
        abstraction_map_ref=FiniteStateAbstractionMapRef(artifact_id=_artifact_id("c")),
    )


def _finite_state_scm_with_conditional_rows(
    scm: StructuralCausalModelSpec,
    *,
    variable: str,
    rows: list[dict[str, object]],
) -> StructuralCausalModelSpec:
    payload = scm.model_dump()
    for mechanism in payload["mechanisms"]:
        if mechanism["variable"] == variable:
            mechanism["family_params"]["conditional_distribution"] = rows
    return StructuralCausalModelSpec.model_validate(payload)


def _finite_state_multi_parent_scm(*, macro: bool) -> StructuralCausalModelSpec:
    x_name = "X" if macro else "X_m"
    z_name = "Z" if macro else "Z_m"
    y_name = "Y" if macro else "Y_m"
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=[x_name, z_name, y_name],
        edges=[CausalEdge(src=x_name, dst=y_name), CausalEdge(src=z_name, dst=y_name)],
    )
    y_conditional = [
        {
            "when": {x_name: x_state, z_name: z_state},
            "distribution": {
                "low": 0.0 if x_state == "1" and z_state == "c" else 1.0,
                "high": 1.0 if x_state == "1" and z_state == "c" else 0.0,
            },
        }
        for x_state in ("0", "1")
        for z_state in ("a", "b", "c")
    ]
    return StructuralCausalModelSpec(
        graph=graph,
        mechanisms=[
            NodeMechanism(
                variable=x_name,
                parents=[],
                family=MechanismFamily.EMPIRICAL,
                family_params={
                    "state_space": ["0", "1"],
                    "distribution": {"0": 0.5, "1": 0.5},
                },
                source=MechanismSource.DATA_FITTED,
            ),
            NodeMechanism(
                variable=z_name,
                parents=[],
                family=MechanismFamily.EMPIRICAL,
                family_params={
                    "state_space": ["a", "b", "c"],
                    "distribution": {"a": 0.2, "b": 0.3, "c": 0.5},
                },
                source=MechanismSource.DATA_FITTED,
            ),
            NodeMechanism(
                variable=y_name,
                parents=[x_name, z_name],
                family=MechanismFamily.EMPIRICAL,
                family_params={
                    "state_space": ["low", "high"],
                    "conditional_distribution": y_conditional,
                },
                source=MechanismSource.DATA_FITTED,
            ),
        ],
    )


def _finite_state_merged_parent_macro_scm() -> StructuralCausalModelSpec:
    return StructuralCausalModelSpec(
        graph=CausalGraphModel(
            graph_type=GraphType.DAG,
            nodes=["X", "Y"],
            edges=[CausalEdge(src="X", dst="Y")],
        ),
        mechanisms=[
            NodeMechanism(
                variable="X",
                parents=[],
                family=MechanismFamily.EMPIRICAL,
                family_params={"state_space": ["all"], "distribution": {"all": 1.0}},
                source=MechanismSource.DATA_FITTED,
            ),
            NodeMechanism(
                variable="Y",
                parents=["X"],
                family=MechanismFamily.EMPIRICAL,
                family_params={
                    "state_space": ["low", "high"],
                    "conditional_distribution": [
                        {
                            "when": {"X": "all"},
                            "distribution": {"low": 1.0, "high": 0.0},
                        }
                    ],
                },
                source=MechanismSource.DATA_FITTED,
            ),
        ],
    )


def test_compute_budget_is_ir_owned_and_scientist_reexports_same_identity() -> None:
    assert getattr(kernel_base, "ComputeBudget", None) is IRComputeBudget
    assert IRComputeBudget.__module__ == "polisyos.ir.kernel.base"
    assert ComputeBudget is IRComputeBudget


def test_scientist_budget_import_does_not_load_strategic_analytics_or_numpy() -> None:
    probe = """
import sys

from polisyos.scientist.orchestration.kernel.budgets import ComputeBudget

unexpected = sorted(
    name
    for name in sys.modules
    if name == "polisyos.ir.analytics.strategic"
    or name == "numpy"
    or name.startswith("numpy.")
)
if unexpected:
    raise SystemExit(f"eager modules: {unexpected}")
assert ComputeBudget.__module__ == "polisyos.ir.kernel.base"
"""

    result = subprocess.run(
        [sys.executable, "-I", "-c", probe],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_compute_budget_json_round_trip_preserves_exact_contract() -> None:
    budget = IRComputeBudget(max_llm_calls=7.5, max_sim_runs=3.0, max_wall_time_s=300.0)

    payload = budget.model_dump_json()

    assert payload == '{"max_llm_calls":7.5,"max_sim_runs":3.0,"max_wall_time_s":300.0}'
    assert IRComputeBudget.model_validate_json(payload) == budget
    assert dict(IRComputeBudget.model_config) == {"extra": "forbid"}


def test_compute_budget_rejects_negative_limit() -> None:
    with pytest.raises(ValidationError):
        IRComputeBudget(max_sim_runs=-0.1)


def test_strategic_solver_consumes_ir_compute_budget() -> None:
    contract = StrategicSCM(
        base_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        strategic_agents=("leader", "follower"),
        utility_refs={
            "leader": _artifact_ref("b", kind="ir.strategic_payoff_table"),
            "follower": _artifact_ref("c", kind="ir.strategic_payoff_table"),
        },
        policy_rule_ref=_artifact_ref("d", kind="ir.policy_recommendation"),
        equilibrium_concept="stackelberg",
        compute_budget=IRComputeBudget(max_llm_calls=0.0, max_sim_runs=0.0, max_wall_time_s=30.0),
    )

    result = solve_strategic_response(
        contract,
        {"leader": _payoff_table("leader"), "follower": _payoff_table("follower")},
        baseline_policy_value=10.0,
    )

    assert isinstance(contract.compute_budget, IRComputeBudget)
    assert result.fallback_mode is StrategicFallbackMode.BLOCKED
    assert result.blocked_reason == "strategic_compute_budget_exhausted"


def test_strategic_ir_contracts_round_trip_via_store(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "strategic")
    leader_table_ref = persist_strategic_payoff_table(
        _ensure_ir_artifact_store(store), _payoff_table("leader")
    )
    follower_table_ref = persist_strategic_payoff_table(
        _ensure_ir_artifact_store(store), _payoff_table("follower")
    )
    contract = StrategicSCM(
        base_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        strategic_agents=("leader", "follower"),
        utility_refs={
            "leader": leader_table_ref,
            "follower": follower_table_ref,
        },
        policy_rule_ref=_artifact_ref("b", kind="ir.policy_recommendation"),
        equilibrium_concept="stackelberg",
        compute_budget=ComputeBudget(max_llm_calls=0.0, max_sim_runs=16.0, max_wall_time_s=30.0),
    )
    contract_ref = persist_strategic_scm(_ensure_ir_artifact_store(store), contract)

    bundle = StrategicResponseBundle(
        causal_component_ref=_artifact_ref("c", kind="ir.causal_effect_report"),
        strategic_closure_ref=_artifact_ref("d", kind="ir.strategic_closure_summary"),
        equilibrium_selection_dependence="deterministic",
        equilibrium_set_ref=_artifact_ref("e", kind="ir.equilibrium_set_summary"),
        selected_equilibrium_ref=_artifact_ref("f", kind="ir.equilibrium_summary"),
        multiplicity_note=None,
        performative_shift_ref=_artifact_ref("1", kind="ir.performative_shift_summary"),
        post_adaptation_policy_value_ref=_artifact_ref(
            "2",
            kind="ir.post_adaptation_policy_value_summary",
        ),
        decomposition_status=StrategicDecompositionStatus.EXACT,
        decomposition_certificate_ref=_artifact_ref(
            "3",
            kind="ir.strategic_decomposition_certificate",
        ),
        anchor_equilibrium_ref=_artifact_ref(
            "4",
            kind="ir.equilibrium_selection_summary",
        ),
        fallback_mode=StrategicFallbackMode.EXACT_EQUILIBRIUM,
    )
    bundle_ref = persist_strategic_response_bundle(_ensure_ir_artifact_store(store), bundle)

    ir_store = ensure_ir_artifact_store(store)
    assert load_strategic_payoff_table(
        _ensure_ir_artifact_store(ir_store), leader_table_ref
    ) == _payoff_table("leader")
    assert load_strategic_scm(_ensure_ir_artifact_store(ir_store), contract_ref) == contract
    assert load_strategic_response_bundle(_ensure_ir_artifact_store(ir_store), bundle_ref) == bundle


def test_mean_field_equilibrium_certificate_round_trip_and_exact_bundle_support(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "mfg")
    perturbation = compile_intervention_spec_to_mean_field_perturbation(
        InterventionSpec(type="stochastic", distribution="eligibility_kernel_v2"),
        source_intervention_ref=_artifact_ref("b", kind="ir.intervention_certificate"),
        baseline_policy_ref=_artifact_ref("a", kind="ir.policy_recommendation"),
    )
    perturbation_ref = persist_mean_field_perturbation_spec(
        _ensure_ir_artifact_store(store), perturbation
    )
    numerics_config = MeanFieldMacroSimulationConfig(
        population_measure_snapshot_ref=_artifact_ref("c", kind="ir.population_measure_snapshot"),
        coefficient_field_ref=_artifact_ref("d", kind="ir.coefficient_field_estimate"),
        policy_kernel_ref=_artifact_ref("e", kind="ir.policy_kernel_estimate"),
        numerics_scheme="semi_implicit_finite_difference",
        fixed_point_method="forward_backward_sweep",
        runtime_mode="replay",
        time_horizon=12.0,
        time_steps=120,
        state_grid_shape=(64, 32),
    )
    numerics_config_ref = persist_mean_field_macro_simulation_config(
        _ensure_ir_artifact_store(store), numerics_config
    )
    certificate = MeanFieldEquilibriumCertificate(
        intervention_kind="distributional",
        baseline_policy_ref=_artifact_ref("a", kind="ir.policy_recommendation"),
        intervention_spec_ref=perturbation_ref,
        mean_field_model_class="second_order",
        well_posedness={
            "scm_solvability_ref": _artifact_ref("f", kind="ir.proof_bundle"),
            "monotonicity_type": "lasry_lions",
            "convexity_verified": True,
            "regularity_scope": "Lipschitz_in_measure",
            "uniqueness_status": "local_stable_branch",
        },
        identification={
            "graph_semantics": "sigma_separation",
            "positivity_status": "verified",
            "selection_rule": "stable_branch",
            "identified_estimands": ("welfare", "fiscal_cost"),
        },
        equilibrium_solution={
            "hjb_solution_ref": _artifact_ref("1", kind="ir.hjb_solution"),
            "fp_solution_ref": _artifact_ref("2", kind="ir.fp_solution"),
            "solver_residual_ref": _artifact_ref("3", kind="ir.solver_residual"),
            "mass_conservation_ref": _artifact_ref("6", kind="ir.mass_conservation_report"),
        },
        stability={
            "bound_type": "ergodic_exponential",
            "constant_C": 1.0,
            "decay_rate": 0.2,
            "metric": "W1",
        },
        provenance={
            "data_snapshot_ref": _artifact_ref("4", kind="ir.data_snapshot"),
            "calibration_bundle_ref": _artifact_ref("5", kind="ir.calibration_bundle"),
            "numerics_config_ref": numerics_config_ref,
        },
    )

    certificate_ref = persist_mean_field_equilibrium_certificate(
        _ensure_ir_artifact_store(store), certificate
    )
    loaded_certificate = load_mean_field_equilibrium_certificate(
        _ensure_ir_artifact_store(store), certificate_ref
    )
    loaded_perturbation = load_mean_field_perturbation_spec(
        _ensure_ir_artifact_store(store), perturbation_ref
    )
    loaded_numerics_config = load_mean_field_macro_simulation_config(
        _ensure_ir_artifact_store(store), numerics_config_ref
    )

    bundle = StrategicResponseBundle(
        causal_component_ref=_artifact_ref("5", kind="ir.causal_effect_report"),
        strategic_closure_ref=_artifact_ref("6", kind="ir.strategic_closure_summary"),
        equilibrium_selection_dependence="mfg_stable_branch",
        equilibrium_set_ref=_artifact_ref("7", kind="ir.equilibrium_set_summary"),
        mfg_equilibrium_ref=certificate_ref,
        post_adaptation_policy_value_ref=_artifact_ref(
            "8",
            kind="ir.post_adaptation_policy_value_summary",
        ),
        decomposition_status=StrategicDecompositionStatus.EXACT,
        decomposition_certificate_ref=_artifact_ref(
            "9",
            kind="ir.strategic_decomposition_certificate",
        ),
        anchor_equilibrium_ref=_artifact_ref("a", kind="ir.equilibrium_selection_summary"),
        fallback_mode=StrategicFallbackMode.EXACT_EQUILIBRIUM,
    )

    bundle_ref = persist_strategic_response_bundle(_ensure_ir_artifact_store(store), bundle)
    loaded_bundle = load_strategic_response_bundle(_ensure_ir_artifact_store(store), bundle_ref)

    assert loaded_certificate.model_dump(mode="json") == certificate.model_dump(mode="json")
    assert loaded_perturbation == perturbation
    assert loaded_numerics_config == numerics_config
    assert loaded_certificate.mean_field_model_class.value == "second_order"
    assert loaded_certificate.identification.selection_rule.value == "stable_branch"
    assert loaded_perturbation.intervention_kind.value == "distributional"
    assert loaded_numerics_config.numerics_scheme.value == "semi_implicit_finite_difference"
    assert loaded_bundle == bundle
    assert loaded_bundle.mfg_equilibrium_ref == certificate_ref


@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("finite", None),
        ("foreign", "strategic_selected_equilibrium_outside_set"),
        ("mean_field", None),
        ("residual", "strategic_solver_residual_outside_tolerance"),
        ("mass", "strategic_mass_conservation_outside_tolerance"),
        ("misreported_mass", "strategic_mass_conservation_outside_tolerance"),
    ],
)
def test_strategic_selection_reconciles_persisted_witnesses(tmp_path, mode, error) -> None:
    store = ensure_ir_artifact_store(FileSystemCAS(tmp_path / "selected"))
    examples = {type(obj): obj for _, _, obj in _strategic_leaf_routes()}
    action = {"agent": "action"}
    finite = mode in {"finite", "foreign"}
    eq_set = strategic_api.EquilibriumSetSummary(
        equilibrium_profiles=(action,) if finite else (),
        equilibrium_count=int(finite),
    )
    selected_ref = None
    mfg_ref = None
    if finite:
        selected = strategic_api.EquilibriumSelectionSummary(
            selected_equilibrium=action if mode == "finite" else {"agent": "other"},
            equilibrium_selection_dependence="deterministic",
        )
        selected_ref = strategic_api.persist_equilibrium_selection_summary(store, selected)
    else:
        residual = examples[strategic_api.MeanFieldSolverResidualReport]
        mass = examples[strategic_api.MeanFieldMassConservationReport]
        if mode == "residual":
            residual = residual.model_copy(update={"converged": False, "within_tolerance": False})
        if mode == "misreported_mass":
            mass = mass.model_copy(update={"mass_sum": 0.5})
        if mode == "mass":
            mass = mass.model_copy(
                update={"mass_sum": 0.5, "mass_sum_error": 0.5, "within_tolerance": False}
            )
        solution = strategic_api.MeanFieldEquilibriumSolutionSummary(
            solver_residual_ref=strategic_api.persist_mean_field_solver_residual_report(
                store, residual
            ),
            mass_conservation_ref=strategic_api.persist_mean_field_mass_conservation_report(
                store, mass
            ),
        )
        perturbation_ref = persist_mean_field_perturbation_spec(
            store, examples[strategic_api.MeanFieldPerturbationSpec]
        )
        cert = examples[MeanFieldEquilibriumCertificate].model_copy(
            update={"equilibrium_solution": solution, "intervention_spec_ref": perturbation_ref}
        )
        mfg_ref = persist_mean_field_equilibrium_certificate(store, cert)
    bundle = StrategicResponseBundle(
        causal_component_ref=_artifact_ref("5", kind="ir.causal_effect_report"),
        strategic_closure_ref=_artifact_ref("6", kind="ir.strategic_closure_summary"),
        equilibrium_selection_dependence="deterministic" if finite else "mfg_stable_branch",
        equilibrium_set_ref=strategic_api.persist_equilibrium_set_summary(store, eq_set),
        selected_equilibrium_ref=selected_ref,
        mfg_equilibrium_ref=mfg_ref,
        post_adaptation_policy_value_ref=_artifact_ref(
            "8", kind="ir.post_adaptation_policy_value_summary"
        ),
        decomposition_status=StrategicDecompositionStatus.EXACT,
        decomposition_certificate_ref=_artifact_ref(
            "9", kind="ir.strategic_decomposition_certificate"
        ),
        anchor_equilibrium_ref=_artifact_ref("a", kind="ir.equilibrium_selection_summary"),
        fallback_mode=StrategicFallbackMode.EXACT_EQUILIBRIUM,
    )
    saved = load_strategic_response_bundle(store, persist_strategic_response_bundle(store, bundle))
    if error is not None:
        with pytest.raises(ValueError, match=error):
            strategic_api.load_strategic_selection_evidence(store, saved)
        return
    observed_set, observed_selection, observed_certificate = (
        strategic_api.load_strategic_selection_evidence(store, saved)
    )
    assert observed_set == eq_set
    assert observed_selection == (selected if finite else None)
    if finite:
        assert observed_certificate is None
    else:
        assert observed_certificate is not None
        assert observed_certificate.model_dump(mode="json") == cert.model_dump(mode="json")


def test_mean_field_perturbation_compiler_maps_policy_interventions() -> None:
    atomic = compile_intervention_spec_to_mean_field_perturbation(
        InterventionSpec(type="atomic", value=65.0)
    )
    truncated = compile_intervention_spec_to_mean_field_perturbation(
        InterventionSpec(type="truncated", bounds=(0.0, 1.0))
    )
    stochastic = compile_intervention_spec_to_mean_field_perturbation(
        InterventionSpec(type="stochastic", distribution="benefit_assignment_kernel")
    )

    assert atomic.intervention_kind.value == "coefficient"
    assert [channel.value for channel in atomic.representative_agent_channels] == [
        "running_cost",
        "terminal_payoff",
    ]
    assert truncated.intervention_kind.value == "mixed"
    assert [channel.value for channel in truncated.population_channels] == [
        "policy_kernel",
        "initial_distribution",
    ]
    assert stochastic.intervention_kind.value == "distributional"
    assert stochastic.policy_kernel_overlap_required is True


def test_strategic_response_bundle_rejects_discrete_and_mfg_equilibria_together() -> None:
    with pytest.raises(ValidationError):
        StrategicResponseBundle(
            causal_component_ref=_artifact_ref("a", kind="ir.causal_effect_report"),
            strategic_closure_ref=_artifact_ref("b", kind="ir.strategic_closure_summary"),
            equilibrium_selection_dependence="deterministic",
            equilibrium_set_ref=_artifact_ref("c", kind="ir.equilibrium_set_summary"),
            selected_equilibrium_ref=_artifact_ref("d", kind="ir.equilibrium_summary"),
            mfg_equilibrium_ref=_artifact_ref("e", kind="ir.mean_field_equilibrium_certificate"),
            post_adaptation_policy_value_ref=_artifact_ref(
                "f", kind="ir.post_adaptation_policy_value_summary"
            ),
            decomposition_status=StrategicDecompositionStatus.EXACT,
            decomposition_certificate_ref=_artifact_ref(
                "1", kind="ir.strategic_decomposition_certificate"
            ),
            fallback_mode=StrategicFallbackMode.EXACT_EQUILIBRIUM,
        )


def test_persist_strategic_solve_artifacts_can_attach_mfg_numerics_config(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "strategic-mfg-bundle")
    leader_table_ref = persist_strategic_payoff_table(
        _ensure_ir_artifact_store(store), _payoff_table("leader")
    )
    follower_table_ref = persist_strategic_payoff_table(
        _ensure_ir_artifact_store(store), _payoff_table("follower")
    )
    contract = StrategicSCM(
        base_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        strategic_agents=("leader", "follower"),
        utility_refs={
            "leader": leader_table_ref,
            "follower": follower_table_ref,
        },
        policy_rule_ref=_artifact_ref("b", kind="ir.policy_recommendation"),
        equilibrium_concept="stackelberg",
        compute_budget=ComputeBudget(max_llm_calls=0.0, max_sim_runs=16.0, max_wall_time_s=30.0),
    )
    result = solve_strategic_response(
        contract,
        {"leader": _payoff_table("leader"), "follower": _payoff_table("follower")},
        baseline_policy_value=10.0,
    )
    perturbation_ref = persist_mean_field_perturbation_spec(
        _ensure_ir_artifact_store(store),
        compile_intervention_spec_to_mean_field_perturbation(
            InterventionSpec(type="shifted", shift=1.0),
            source_intervention_ref=_artifact_ref("c", kind="ir.intervention_certificate"),
            baseline_policy_ref=_artifact_ref("b", kind="ir.policy_recommendation"),
        ),
    )

    bundle, bundle_ref = persist_strategic_solve_artifacts(
        store,
        causal_component_ref=_artifact_ref("d", kind="ir.causal_effect_report"),
        result=result,
        equilibrium_concept=contract.equilibrium_concept,
        equilibrium_descriptor=contract.equilibrium_descriptor,
        baseline_policy_value=10.0,
        mfg_equilibrium_certificate=MeanFieldEquilibriumCertificate(
            intervention_kind="coefficient",
            baseline_policy_ref=_artifact_ref("b", kind="ir.policy_recommendation"),
            intervention_spec_ref=perturbation_ref,
            mean_field_model_class="second_order",
            well_posedness={
                "scm_solvability_ref": _artifact_ref("e", kind="ir.proof_bundle"),
                "monotonicity_type": "lasry_lions",
                "convexity_verified": True,
                "regularity_scope": "Lipschitz_in_measure",
                "uniqueness_status": "unique",
            },
            identification={
                "graph_semantics": "sigma_separation",
                "positivity_status": "verified",
                "selection_rule": "none",
                "identified_estimands": ("welfare",),
            },
            equilibrium_solution={
                "solver_residual_ref": _artifact_ref("f", kind="ir.solver_residual"),
                "mass_conservation_ref": _artifact_ref("1", kind="ir.mass_conservation_report"),
            },
        ),
        mfg_macro_simulation_config=MeanFieldMacroSimulationConfig(
            population_measure_snapshot_ref=_artifact_ref(
                "2", kind="ir.population_measure_snapshot"
            ),
            coefficient_field_ref=_artifact_ref("3", kind="ir.coefficient_field_estimate"),
            numerics_scheme="semi_implicit_finite_difference",
            fixed_point_method="forward_backward_sweep",
            runtime_mode="replay",
            time_horizon=6.0,
            time_steps=48,
            state_grid_shape=(24, 12),
        ),
    )

    loaded_bundle = load_strategic_response_bundle(_ensure_ir_artifact_store(store), bundle_ref)
    assert bundle.mfg_equilibrium_ref is not None
    assert loaded_bundle.mfg_equilibrium_ref is not None
    loaded_certificate = load_mean_field_equilibrium_certificate(
        _ensure_ir_artifact_store(store), loaded_bundle.mfg_equilibrium_ref
    )
    assert loaded_certificate.provenance is not None
    assert loaded_certificate.provenance.numerics_config_ref is not None


def test_persist_strategic_solve_artifacts_keeps_loop_certificate_without_point_shift(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "strategic-loop")
    leader_table_ref = persist_strategic_payoff_table(
        _ensure_ir_artifact_store(store), _payoff_table("leader")
    )
    follower_table_ref = persist_strategic_payoff_table(
        _ensure_ir_artifact_store(store), _payoff_table("follower")
    )
    contract = StrategicSCM(
        base_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        strategic_agents=("leader", "follower"),
        utility_refs={
            "leader": leader_table_ref,
            "follower": follower_table_ref,
        },
        policy_rule_ref=_artifact_ref("b", kind="ir.policy_recommendation"),
        equilibrium_concept="nash",
        compute_budget=ComputeBudget(max_llm_calls=0.0, max_sim_runs=16.0, max_wall_time_s=30.0),
    )
    result = solve_strategic_response(
        contract,
        {"leader": _payoff_table("leader"), "follower": _payoff_table("follower")},
        baseline_policy_value=10.0,
        performative_loop_spec=PerformativeLoopSpec(
            proof_family=PerformativeLoopProofFamily.RRM_PARAMETRIC,
            analysis_scope=PerformativeLoopAnalysisScope.ITERATED_LOOP,
            beta=3.0,
            gamma=2.0,
            epsilon=1.0,
        ),
    )

    bundle, _ = persist_strategic_solve_artifacts(
        store,
        causal_component_ref=_artifact_ref("c", kind="ir.causal_effect_report"),
        result=result,
        equilibrium_concept=contract.equilibrium_concept,
        equilibrium_descriptor=contract.equilibrium_descriptor,
        baseline_policy_value=10.0,
    )

    assert bundle.performative_shift_ref is not None
    shift_summary = load_performative_shift_summary(
        _ensure_ir_artifact_store(store), bundle.performative_shift_ref
    )
    assert shift_summary.performative_shift is None
    assert shift_summary.analysis_scope is PerformativeLoopAnalysisScope.ITERATED_LOOP
    assert shift_summary.stability_status is PerformativeLoopStabilityStatus.UNCERTIFIED


def test_persist_strategic_solve_artifacts_defaults_to_exact_decomposition_artifacts(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "strategic-decomposition")
    leader_table_ref = persist_strategic_payoff_table(
        _ensure_ir_artifact_store(store), _payoff_table("leader")
    )
    follower_table_ref = persist_strategic_payoff_table(
        _ensure_ir_artifact_store(store), _payoff_table("follower")
    )
    contract = StrategicSCM(
        base_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        strategic_agents=("leader", "follower"),
        utility_refs={
            "leader": leader_table_ref,
            "follower": follower_table_ref,
        },
        policy_rule_ref=_artifact_ref("b", kind="ir.policy_recommendation"),
        equilibrium_concept="stackelberg",
        compute_budget=ComputeBudget(max_llm_calls=0.0, max_sim_runs=16.0, max_wall_time_s=30.0),
    )
    result = solve_strategic_response(
        contract,
        {"leader": _payoff_table("leader"), "follower": _payoff_table("follower")},
        baseline_policy_value=10.0,
    )

    bundle, _ = persist_strategic_solve_artifacts(
        store,
        causal_component_ref=_artifact_ref("c", kind="ir.causal_effect_report"),
        result=result,
        equilibrium_concept=contract.equilibrium_concept,
        equilibrium_descriptor=contract.equilibrium_descriptor,
        baseline_policy_value=10.0,
    )

    assert bundle.decomposition_status is StrategicDecompositionStatus.EXACT
    assert bundle.decomposition_certificate_ref is not None
    assert bundle.anchor_equilibrium_ref is not None
    certificate = load_strategic_decomposition_certificate(
        _ensure_ir_artifact_store(store),
        bundle.decomposition_certificate_ref,
    )
    assert certificate.decomposition_status is StrategicDecompositionStatus.EXACT
    assert certificate.cross_world_anchor_defined is True


def test_strategic_scm_marks_nash_as_runtime_blocked() -> None:
    contract = StrategicSCM(
        base_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        strategic_agents=("leader", "follower"),
        utility_refs={
            "leader": _artifact_ref("b", kind="ir.strategic_payoff_table"),
            "follower": _artifact_ref("c", kind="ir.strategic_payoff_table"),
        },
        policy_rule_ref=_artifact_ref("d", kind="ir.policy_recommendation"),
        equilibrium_concept="nash",
        compute_budget=ComputeBudget(max_llm_calls=0.0, max_sim_runs=16.0, max_wall_time_s=30.0),
    )

    assert contract.equilibrium_descriptor == StrategicEquilibriumDescriptor(
        game_class=StrategicGameClass.NORMAL_FORM_GENERAL_SUM,
        solution_concept=StrategicSolutionConcept.MIXED_NASH,
        tractability_class=StrategicTractabilityClass.PPAD,
        existence_theorem="finite_mixed_nash_exists",
        existence_assumptions=("finite_game",),
        uniqueness_assumptions=(),
        approximation_epsilon=None,
        tie_breaking_rule=None,
        default_fallback_mode=StrategicFallbackMode.STRATEGIC_BOUNDS,
    )
    assert contract.runtime_support_status is RuntimeSupportStatus.BLOCKED_RESEARCH
    assert contract.runtime_eligible is False


def test_strategic_scm_normalizes_stackelberg_to_descriptor() -> None:
    contract = StrategicSCM(
        base_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        strategic_agents=("leader", "follower"),
        utility_refs={
            "leader": _artifact_ref("b", kind="ir.strategic_payoff_table"),
            "follower": _artifact_ref("c", kind="ir.strategic_payoff_table"),
        },
        policy_rule_ref=_artifact_ref("d", kind="ir.policy_recommendation"),
        equilibrium_concept="stackelberg",
        compute_budget=ComputeBudget(max_llm_calls=0.0, max_sim_runs=16.0, max_wall_time_s=30.0),
    )

    assert contract.equilibrium_descriptor == StrategicEquilibriumDescriptor(
        game_class=StrategicGameClass.STACKELBERG_SINGLE_FOLLOWER,
        solution_concept=StrategicSolutionConcept.STACKELBERG_OPTIMISTIC,
        tractability_class=StrategicTractabilityClass.P,
        existence_theorem="single_follower_stackelberg_commitment_exists",
        existence_assumptions=("finite_action_space", "single_follower"),
        uniqueness_assumptions=(),
        approximation_epsilon=None,
        tie_breaking_rule="optimistic_leader_favorable",
        default_fallback_mode=StrategicFallbackMode.EXACT_EQUILIBRIUM,
    )
    assert contract.default_fallback_mode is StrategicFallbackMode.EXACT_EQUILIBRIUM
    assert contract.allowed_macro_preservation_types == (AbstractionPreservationType.EXACT,)


def test_strategic_scm_accepts_descriptor_only_for_anonymous_games() -> None:
    contract = StrategicSCM(
        base_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        strategic_agents=("population", "regulator"),
        utility_refs={
            "population": _artifact_ref("b", kind="ir.strategic_payoff_table"),
            "regulator": _artifact_ref("c", kind="ir.strategic_payoff_table"),
        },
        policy_rule_ref=_artifact_ref("d", kind="ir.policy_recommendation"),
        equilibrium_descriptor={
            "game_class": "anonymous_aggregative",
            "solution_concept": "epsilon_nash",
            "existence_assumptions": ("bounded_strategy_space", "compact_population_response"),
            "approximation_epsilon": 0.05,
        },
        compute_budget=ComputeBudget(max_llm_calls=0.0, max_sim_runs=16.0, max_wall_time_s=30.0),
    )

    assert contract.equilibrium_concept is StrategicEquilibriumConcept.EPSILON_NASH_ANONYMOUS
    assert contract.equilibrium_descriptor == StrategicEquilibriumDescriptor(
        game_class=StrategicGameClass.ANONYMOUS_AGGREGATIVE,
        solution_concept=StrategicSolutionConcept.EPSILON_NASH,
        tractability_class=StrategicTractabilityClass.POLY_EPSILON,
        existence_theorem="anonymous_game_ptas_or_macro_limit",
        existence_assumptions=("bounded_strategy_space", "compact_population_response"),
        uniqueness_assumptions=(),
        approximation_epsilon=0.05,
        tie_breaking_rule=None,
        default_fallback_mode=StrategicFallbackMode.MACRO_ABSTRACTED,
    )
    assert contract.runtime_support_status is RuntimeSupportStatus.SUPPORTED
    assert contract.allowed_macro_preservation_types == (
        AbstractionPreservationType.EXACT,
        AbstractionPreservationType.APPROXIMATE,
        AbstractionPreservationType.POLICY_VALUE_ONLY,
    )


def test_strategic_admissibility_registry_exposes_stage_6_1_first_wave() -> None:
    records = strategic_admissibility_records()
    assert records
    assert all(isinstance(record, StrategicAdmissibilityRecord) for record in records)

    aliases = {alias for record in records for alias in record.equilibrium_concept_aliases}
    assert {
        StrategicEquilibriumConcept.MINIMAX_ZERO_SUM,
        StrategicEquilibriumConcept.MIXED_NASH_FINITE_GENERAL_SUM,
        StrategicEquilibriumConcept.STACKELBERG_SINGLE_FOLLOWER_OPTIMISTIC,
        StrategicEquilibriumConcept.STACKELBERG_SINGLE_FOLLOWER_PESSIMISTIC,
        StrategicEquilibriumConcept.PURE_NASH_POTENTIAL,
        StrategicEquilibriumConcept.VARIATIONAL_EQUILIBRIUM_MONOTONE,
        StrategicEquilibriumConcept.GNE_JOINTLY_CONVEX,
        StrategicEquilibriumConcept.EPSILON_NASH_ANONYMOUS,
    }.issubset(aliases)

    mixed = strategic_admissibility_record_for(
        game_class=StrategicGameClass.NORMAL_FORM_GENERAL_SUM,
        solution_concept=StrategicSolutionConcept.MIXED_NASH,
    )
    assert mixed.existence_theorem == "finite_mixed_nash_exists"
    assert mixed.tractability_class is StrategicTractabilityClass.PPAD
    assert mixed.default_fallback_mode is StrategicFallbackMode.STRATEGIC_BOUNDS


def test_strategic_scm_rejects_descriptor_missing_existence_assumptions() -> None:
    with pytest.raises(ValidationError, match="existence_assumptions"):
        StrategicSCM(
            base_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
            strategic_agents=("leader", "follower"),
            utility_refs={
                "leader": _artifact_ref("b", kind="ir.strategic_payoff_table"),
                "follower": _artifact_ref("c", kind="ir.strategic_payoff_table"),
            },
            policy_rule_ref=_artifact_ref("d", kind="ir.policy_recommendation"),
            equilibrium_descriptor={
                "game_class": "zero_sum",
                "solution_concept": "minimax",
            },
        )


def test_abstraction_contracts_round_trip_and_exact_verification(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "abstraction")
    abstraction_map = FiniteStateAbstractionMap(
        variable_maps=(
            VariableStateAbstraction(
                micro_variable="X_m",
                macro_variable="X",
                state_map={"0": "0", "1": "1"},
            ),
            VariableStateAbstraction(
                micro_variable="Y_m",
                macro_variable="Y",
                state_map={"low": "low", "high": "high"},
            ),
        )
    )
    map_ref = persist_finite_state_abstraction_map(
        _ensure_ir_artifact_store(store), abstraction_map
    )
    certificate = AbstractionCertificate(
        micro_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        macro_graph_ref=_artifact_ref("b", kind="ir.causal_graph_model"),
        abstraction_map_ref=map_ref,
        preservation_type=AbstractionPreservationType.EXACT,
        preserved_queries=("observational", "interventional"),
        error_bound=None,
    )
    cert_ref = persist_abstraction_certificate(_ensure_ir_artifact_store(store), certificate)

    assert (
        load_finite_state_abstraction_map(_ensure_ir_artifact_store(store), map_ref)
        == abstraction_map
    )
    assert load_abstraction_certificate(_ensure_ir_artifact_store(store), cert_ref) == certificate

    exact = verify_finite_state_exact_abstraction(
        _finite_state_scm(macro=False),
        _finite_state_scm(macro=True),
        abstraction_map,
        micro_graph_ref=_artifact_ref("c", kind="ir.causal_graph_model"),
        macro_graph_ref=_artifact_ref("d", kind="ir.causal_graph_model"),
        abstraction_map_ref=map_ref,
    )
    invalid = verify_finite_state_exact_abstraction(
        _finite_state_scm(macro=False),
        _finite_state_scm(macro=True, mismatch=True),
        abstraction_map,
        micro_graph_ref=_artifact_ref("e", kind="ir.causal_graph_model"),
        macro_graph_ref=_artifact_ref("f", kind="ir.causal_graph_model"),
        abstraction_map_ref=map_ref,
    )

    assert exact.preservation_type is AbstractionPreservationType.EXACT
    assert invalid.preservation_type is AbstractionPreservationType.INVALID
    assert invalid.error_bound is None


@pytest.mark.parametrize("missing_side", ["micro", "macro"])
def test_finite_state_exact_abstraction_rejects_missing_context_on_either_side(
    missing_side: str,
) -> None:
    micro_scm = _finite_state_scm(macro=False)
    macro_scm = _finite_state_scm(macro=True)
    variable = "Y_m" if missing_side == "micro" else "Y"
    parent = "X_m" if missing_side == "micro" else "X"
    source_scm = micro_scm if missing_side == "micro" else macro_scm
    y_mechanism = next(item for item in source_scm.mechanisms if item.variable == variable)
    rows = [
        row
        for row in y_mechanism.family_params["conditional_distribution"]
        if row["when"][parent] != "1"
    ]
    incomplete_scm = _finite_state_scm_with_conditional_rows(
        source_scm,
        variable=variable,
        rows=rows,
    )
    if missing_side == "micro":
        micro_scm = incomplete_scm
    else:
        macro_scm = incomplete_scm

    invalid = _verify_finite_state_pair(
        micro_scm,
        macro_scm,
        _finite_state_abstraction_map(),
    )

    assert invalid.preservation_type is AbstractionPreservationType.INVALID
    assert (
        f"{missing_side}_conditional_table_missing_contexts:{variable}"
        in (invalid.validation_notes[0])
    )


@pytest.mark.parametrize("invalid_side", ["micro", "macro"])
def test_finite_state_exact_abstraction_rejects_duplicate_context_on_either_side(
    invalid_side: str,
) -> None:
    micro_scm = _finite_state_scm(macro=False)
    macro_scm = _finite_state_scm(macro=True)
    variable = "Y_m" if invalid_side == "micro" else "Y"
    source_scm = micro_scm if invalid_side == "micro" else macro_scm
    y_mechanism = next(item for item in source_scm.mechanisms if item.variable == variable)
    rows = list(y_mechanism.family_params["conditional_distribution"])
    invalid_scm = _finite_state_scm_with_conditional_rows(
        source_scm,
        variable=variable,
        rows=[*rows, rows[0]],
    )
    if invalid_side == "micro":
        micro_scm = invalid_scm
    else:
        macro_scm = invalid_scm

    invalid = _verify_finite_state_pair(
        micro_scm,
        macro_scm,
        _finite_state_abstraction_map(),
    )

    assert invalid.preservation_type is AbstractionPreservationType.INVALID
    assert f"invalid_{invalid_side}_finite_state_table:" in invalid.validation_notes[0]
    assert "duplicate parent assignments" in invalid.validation_notes[0]


@pytest.mark.parametrize("invalid_side", ["micro", "macro"])
def test_finite_state_exact_abstraction_rejects_unknown_parent_states(
    invalid_side: str,
) -> None:
    micro_scm = _finite_state_scm(macro=False)
    macro_scm = _finite_state_scm(macro=True)
    variable = "Y_m" if invalid_side == "micro" else "Y"
    parent = "X_m" if invalid_side == "micro" else "X"
    source_scm = micro_scm if invalid_side == "micro" else macro_scm
    y_mechanism = next(item for item in source_scm.mechanisms if item.variable == variable)
    rows = list(y_mechanism.family_params["conditional_distribution"])
    rows[1] = {**rows[1], "when": {parent: "outside-state-space"}}
    invalid_scm = _finite_state_scm_with_conditional_rows(
        source_scm,
        variable=variable,
        rows=rows,
    )
    if invalid_side == "micro":
        micro_scm = invalid_scm
    else:
        macro_scm = invalid_scm

    invalid = _verify_finite_state_pair(
        micro_scm,
        macro_scm,
        _finite_state_abstraction_map(),
    )

    assert invalid.preservation_type is AbstractionPreservationType.INVALID
    assert (
        f"{invalid_side}_conditional_parent_state_unknown:{variable}:{parent}="
        in (invalid.validation_notes[0])
    )


def test_finite_state_exact_abstraction_preserves_zero_mass_and_requires_two_parent_contexts() -> (
    None
):
    micro_scm = _finite_state_scm(macro=False, x_one_probability=0.0)
    macro_scm = _finite_state_scm(macro=True, x_one_probability=0.0)
    zero_mass_exact = _verify_finite_state_pair(
        micro_scm,
        macro_scm,
        _finite_state_abstraction_map(),
    )
    assert zero_mass_exact.preservation_type is AbstractionPreservationType.EXACT
    assert "interventional" in zero_mass_exact.preserved_queries

    y_mechanism = next(item for item in macro_scm.mechanisms if item.variable == "Y")
    macro_without_x1 = _finite_state_scm_with_conditional_rows(
        macro_scm,
        variable="Y",
        rows=[
            row
            for row in y_mechanism.family_params["conditional_distribution"]
            if row["when"]["X"] != "1"
        ],
    )
    missing_zero_mass_context = _verify_finite_state_pair(
        micro_scm,
        macro_without_x1,
        _finite_state_abstraction_map(),
    )
    assert missing_zero_mass_context.preservation_type is AbstractionPreservationType.INVALID

    micro_multi = _finite_state_multi_parent_scm(macro=False)
    macro_multi = _finite_state_multi_parent_scm(macro=True)
    multi_parent_map = _finite_state_abstraction_map(multiple_parents=True)
    complete_multi = _verify_finite_state_pair(micro_multi, macro_multi, multi_parent_map)
    assert complete_multi.preservation_type is AbstractionPreservationType.EXACT

    for side in ("micro", "macro"):
        source_scm = micro_multi if side == "micro" else macro_multi
        y_name = "Y_m" if side == "micro" else "Y"
        y_mechanism = next(item for item in source_scm.mechanisms if item.variable == y_name)
        rows = [
            row
            for row in y_mechanism.family_params["conditional_distribution"]
            if row["when"]["X_m" if side == "micro" else "X"] != "1"
            or row["when"]["Z_m" if side == "micro" else "Z"] != "c"
        ]
        incomplete_scm = _finite_state_scm_with_conditional_rows(
            source_scm,
            variable=y_name,
            rows=rows,
        )
        incomplete_micro = incomplete_scm if side == "micro" else micro_multi
        incomplete_macro = incomplete_scm if side == "macro" else macro_multi
        incomplete = _verify_finite_state_pair(
            incomplete_micro,
            incomplete_macro,
            multi_parent_map,
        )
        assert incomplete.preservation_type is AbstractionPreservationType.INVALID
        assert (
            f"{side}_conditional_table_missing_contexts:{y_name}:expected=6:actual=5"
            in (incomplete.validation_notes[0])
        )


def test_finite_state_exact_abstraction_validates_all_maps_before_parent_join() -> None:
    child_first_map = FiniteStateAbstractionMap(
        variable_maps=(
            VariableStateAbstraction(
                micro_variable="Y_m",
                macro_variable="Y",
                state_map={"low": "low", "high": "high"},
            ),
            VariableStateAbstraction(
                micro_variable="X_m",
                macro_variable="X",
                state_map={"0": "0"},
            ),
        )
    )

    invalid = _verify_finite_state_pair(
        _finite_state_scm(macro=False),
        _finite_state_scm(macro=True),
        child_first_map,
    )

    assert invalid.preservation_type is AbstractionPreservationType.INVALID
    assert "state_map_must_cover_micro_state_space:X_m" in invalid.validation_notes


def test_finite_state_exact_abstraction_preserves_and_rejects_merged_parent_conditionals() -> None:
    micro_scm = _finite_state_scm(macro=False)
    y_mechanism = next(item for item in micro_scm.mechanisms if item.variable == "Y_m")
    lumpable_rows = list(y_mechanism.family_params["conditional_distribution"])
    lumpable_rows[1] = {
        "when": {"X_m": "1"},
        "distribution": {"low": 1.0, "high": 0.0},
    }
    lumpable_micro_scm = _finite_state_scm_with_conditional_rows(
        micro_scm,
        variable="Y_m",
        rows=lumpable_rows,
    )
    merged_parent_map = FiniteStateAbstractionMap(
        variable_maps=(
            VariableStateAbstraction(
                micro_variable="X_m",
                macro_variable="X",
                state_map={"0": "all", "1": "all"},
            ),
            VariableStateAbstraction(
                micro_variable="Y_m",
                macro_variable="Y",
                state_map={"low": "low", "high": "high"},
            ),
        )
    )
    macro_scm = _finite_state_merged_parent_macro_scm()

    lumpable = _verify_finite_state_pair(lumpable_micro_scm, macro_scm, merged_parent_map)
    non_lumpable = _verify_finite_state_pair(micro_scm, macro_scm, merged_parent_map)

    assert lumpable.preservation_type is AbstractionPreservationType.EXACT
    assert non_lumpable.preservation_type is AbstractionPreservationType.INVALID
    assert "micro_conditionals_not_lumpable:Y_m->Y" in non_lumpable.validation_notes


def test_abstraction_certificate_accepts_approximate_type_mean_transport_contract(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "abstraction-approximate")
    map_ref = persist_finite_state_abstraction_map(
        _ensure_ir_artifact_store(store),
        FiniteStateAbstractionMap(
            variable_maps=(
                VariableStateAbstraction(
                    micro_variable="Y_m",
                    macro_variable="Y_bar",
                    state_map={"low": "low", "high": "high"},
                ),
            )
        ),
    )

    certificate = AbstractionCertificate(
        micro_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        macro_graph_ref=_artifact_ref("b", kind="ir.causal_graph_model"),
        abstraction_map_ref=map_ref,
        preservation_type=AbstractionPreservationType.APPROXIMATE,
        preserved_queries=(
            "mean_potential_outcome:type_mean",
            "ate:type_mean",
            "policy_value:weighted_type_mean",
        ),
        error_bound=0.05,
        metadata={
            "abstraction_family": "type_mean_affine",
            "allowed_intervention_family": "type_symmetric",
            "intervention_family_verified": True,
            "proof_obligations_satisfied": [
                "within_type_exchangeability",
                "mean_closure",
                "admissible_omega_map",
                "controlled_mean_residual",
            ],
            "estimand_error_bounds": {
                "mean_potential_outcome:type_mean": 0.03,
                "ate:type_mean": 0.05,
                "policy_value:weighted_type_mean": 0.02,
            },
            "diagnostics": {
                "within_type_dispersion": {"max": 0.1},
                "partition_residual": None,
            },
            "non_preserved_queries": [
                "unit_level_potential_outcome",
                "within_type_quantile_effect",
                "tail_risk",
            ],
        },
    )

    assert certificate.preservation_type is AbstractionPreservationType.APPROXIMATE
    assert certificate.error_bound == 0.05


def test_abstraction_certificate_rejects_approximate_without_query_bounds(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "abstraction-approximate-invalid")
    map_ref = persist_finite_state_abstraction_map(
        _ensure_ir_artifact_store(store),
        FiniteStateAbstractionMap(
            variable_maps=(
                VariableStateAbstraction(
                    micro_variable="Y_m",
                    macro_variable="Y_bar",
                    state_map={"low": "low", "high": "high"},
                ),
            )
        ),
    )

    with pytest.raises(ValidationError, match="estimand_error_bounds"):
        AbstractionCertificate(
            micro_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
            macro_graph_ref=_artifact_ref("b", kind="ir.causal_graph_model"),
            abstraction_map_ref=map_ref,
            preservation_type=AbstractionPreservationType.APPROXIMATE,
            preserved_queries=(
                "mean_potential_outcome:type_mean",
                "ate:type_mean",
            ),
            error_bound=0.05,
            metadata={
                "abstraction_family": "type_mean_affine",
                "allowed_intervention_family": "type_symmetric",
                "intervention_family_verified": True,
                "proof_obligations_satisfied": ["mean_closure"],
                "estimand_error_bounds": {
                    "mean_potential_outcome:type_mean": 0.03,
                },
                "diagnostics": {"within_type_dispersion": {"max": 0.1}},
                "non_preserved_queries": ["unit_level_potential_outcome"],
            },
        )


def test_abstraction_certificate_policy_value_only_is_single_query_contract(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "abstraction-policy-value")
    map_ref = persist_finite_state_abstraction_map(
        _ensure_ir_artifact_store(store),
        FiniteStateAbstractionMap(
            variable_maps=(
                VariableStateAbstraction(
                    micro_variable="Y_m",
                    macro_variable="Y_bar",
                    state_map={"low": "low", "high": "high"},
                ),
            )
        ),
    )

    certificate = AbstractionCertificate(
        micro_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        macro_graph_ref=_artifact_ref("b", kind="ir.causal_graph_model"),
        abstraction_map_ref=map_ref,
        preservation_type=AbstractionPreservationType.POLICY_VALUE_ONLY,
        preserved_queries=("policy_value:weighted_type_mean",),
        error_bound=0.02,
    )

    assert certificate.preserved_queries == ("policy_value:weighted_type_mean",)

    with pytest.raises(ValidationError, match="exactly one preserved policy-value query"):
        AbstractionCertificate(
            micro_graph_ref=_artifact_ref("c", kind="ir.causal_graph_model"),
            macro_graph_ref=_artifact_ref("d", kind="ir.causal_graph_model"),
            abstraction_map_ref=map_ref,
            preservation_type=AbstractionPreservationType.POLICY_VALUE_ONLY,
            preserved_queries=("policy_value:weighted_type_mean", "ate:type_mean"),
            error_bound=0.02,
        )


def test_abstraction_certificate_rejects_unverified_intervention_family(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "abstraction-intervention-family")
    map_ref = persist_finite_state_abstraction_map(
        _ensure_ir_artifact_store(store),
        FiniteStateAbstractionMap(
            variable_maps=(
                VariableStateAbstraction(
                    micro_variable="Y_m",
                    macro_variable="Y_bar",
                    state_map={"low": "low", "high": "high"},
                ),
            )
        ),
    )

    with pytest.raises(ValidationError, match="intervention_family_verified"):
        AbstractionCertificate(
            micro_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
            macro_graph_ref=_artifact_ref("b", kind="ir.causal_graph_model"),
            abstraction_map_ref=map_ref,
            preservation_type=AbstractionPreservationType.APPROXIMATE,
            preserved_queries=(
                "mean_potential_outcome:type_mean",
                "ate:type_mean",
            ),
            error_bound=0.05,
            metadata={
                "abstraction_family": "type_mean_affine",
                "allowed_intervention_family": "type_symmetric",
                "proof_obligations_satisfied": ["mean_closure"],
                "estimand_error_bounds": {
                    "mean_potential_outcome:type_mean": 0.03,
                    "ate:type_mean": 0.05,
                },
                "diagnostics": {"within_type_dispersion": {"max": 0.1}},
                "non_preserved_queries": ["unit_level_potential_outcome"],
            },
        )


def test_abstraction_certificate_accepts_continuous_linear_gaussian_error_bound_spec(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "abstraction-continuous-linear-gaussian")
    map_ref = persist_finite_state_abstraction_map(
        _ensure_ir_artifact_store(store),
        FiniteStateAbstractionMap(
            variable_maps=(
                VariableStateAbstraction(
                    micro_variable="X_m",
                    macro_variable="Z",
                    state_map={"low": "low", "high": "high"},
                ),
            )
        ),
    )

    certificate = AbstractionCertificate(
        micro_graph_ref=_artifact_ref("a", kind="ir.causal_graph_model"),
        macro_graph_ref=_artifact_ref("b", kind="ir.causal_graph_model"),
        abstraction_map_ref=map_ref,
        preservation_type=AbstractionPreservationType.APPROXIMATE,
        preserved_queries=("policy_value:planner_welfare", "policy_rank:top2"),
        error_bound=0.12,
        metadata={
            "abstraction_family": "continuous_linear_gaussian",
            "allowed_intervention_family": "hard_or_soft_declared_scope",
            "intervention_family_verified": True,
            "proof_obligations_satisfied": [
                "local_defect_certified",
                "gain_matrix_contracting",
                "value_lipschitz_bound",
            ],
            "estimand_error_bounds": {
                "policy_value:planner_welfare": 0.12,
                "policy_rank:top2": 0.12,
            },
            "diagnostics": {
                "global_state_bound": 0.08,
                "wasserstein_bound": 0.06,
            },
            "non_preserved_queries": ["unit_level_counterfactual"],
            "error_bound_spec": {
                "scope": {
                    "query_family": "policy_value",
                    "interventions": "hard_or_soft_declared_scope",
                    "action_domain": "compact_box",
                },
                "state_metric": "weighted_l1",
                "distribution_metric": "wasserstein_1",
                "value_lipschitz_constant": 1.5,
                "global_state_bound": 0.08,
                "recommendation_margin_required": 0.24,
                "gain_matrix_spectral_radius": 0.35,
                "tightness_status": "exact_on_linear_gaussian",
                "computation_artifact_ref": "sha256:continuous-proof",
                "local_defect_artifact_ref": "sha256:defect-proof",
            },
        },
    )

    assert abstraction_error_bound_spec(certificate) == {
        "scope": {
            "query_family": "policy_value",
            "interventions": "hard_or_soft_declared_scope",
            "action_domain": "compact_box",
        },
        "state_metric": "weighted_l1",
        "distribution_metric": "wasserstein_1",
        "value_lipschitz_constant": 1.5,
        "global_state_bound": 0.08,
        "recommendation_margin_required": 0.24,
        "gain_matrix_spectral_radius": 0.35,
        "tightness_status": "exact_on_linear_gaussian",
        "computation_artifact_ref": "sha256:continuous-proof",
        "local_defect_artifact_ref": "sha256:defect-proof",
    }
    assert abstraction_recommendation_margin_required(certificate) == 0.24


def test_abstraction_certificate_rejects_continuous_error_bound_spec_below_margin(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "abstraction-continuous-invalid")
    map_ref = persist_finite_state_abstraction_map(
        _ensure_ir_artifact_store(store),
        FiniteStateAbstractionMap(
            variable_maps=(
                VariableStateAbstraction(
                    micro_variable="X_m",
                    macro_variable="Z",
                    state_map={"low": "low", "high": "high"},
                ),
            )
        ),
    )

    with pytest.raises(ValidationError, match="recommendation_margin_required"):
        AbstractionCertificate(
            micro_graph_ref=_artifact_ref("c", kind="ir.causal_graph_model"),
            macro_graph_ref=_artifact_ref("d", kind="ir.causal_graph_model"),
            abstraction_map_ref=map_ref,
            preservation_type=AbstractionPreservationType.APPROXIMATE,
            preserved_queries=("policy_value:planner_welfare", "policy_rank:top2"),
            error_bound=0.12,
            metadata={
                "abstraction_family": "continuous_lipschitz_dag",
                "allowed_intervention_family": "hard_or_soft_declared_scope",
                "intervention_family_verified": True,
                "proof_obligations_satisfied": [
                    "local_defect_certified",
                    "gain_matrix_contracting",
                    "value_lipschitz_bound",
                ],
                "estimand_error_bounds": {
                    "policy_value:planner_welfare": 0.12,
                    "policy_rank:top2": 0.12,
                },
                "diagnostics": {"global_state_bound": 0.08},
                "non_preserved_queries": ["unit_level_counterfactual"],
                "error_bound_spec": {
                    "scope": {
                        "query_family": "policy_value",
                        "interventions": "hard_or_soft_declared_scope",
                        "action_domain": "compact_box",
                    },
                    "state_metric": "weighted_l1",
                    "distribution_metric": "wasserstein_1",
                    "value_lipschitz_constant": 1.5,
                    "global_state_bound": 0.08,
                    "recommendation_margin_required": 0.20,
                    "gain_matrix_spectral_radius": 0.35,
                    "tightness_status": "upper_bound_only",
                },
            },
        )


def test_abstraction_certificate_rejects_continuous_policy_value_only_without_spec(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "abstraction-continuous-policy-only-invalid")
    map_ref = persist_finite_state_abstraction_map(
        _ensure_ir_artifact_store(store),
        FiniteStateAbstractionMap(
            variable_maps=(
                VariableStateAbstraction(
                    micro_variable="X_m",
                    macro_variable="Z",
                    state_map={"low": "low", "high": "high"},
                ),
            )
        ),
    )

    with pytest.raises(ValidationError, match="continuous policy_value_only"):
        AbstractionCertificate(
            micro_graph_ref=_artifact_ref("e", kind="ir.causal_graph_model"),
            macro_graph_ref=_artifact_ref("f", kind="ir.causal_graph_model"),
            abstraction_map_ref=map_ref,
            preservation_type=AbstractionPreservationType.POLICY_VALUE_ONLY,
            preserved_queries=("policy_value:planner_welfare",),
            error_bound=0.08,
            metadata={"abstraction_family": "continuous_linear_gaussian"},
        )


@pytest.mark.parametrize(
    "declaration",
    [
        {"mode": "macro_abstracted"},
        {"metadata_mode": "macro_abstracted"},
        {"metadata": {"fallback_mode": "macro_abstracted"}},
        {"closure_summary": {"metadata": {"mode": "macro_abstracted"}}},
        {"macro_game_diagnostic": {"scope": "macro_game_only"}},
    ],
)
def test_scope_strategic_diagnostics_preserves_only_diagnostic_values(
    declaration: dict[str, object],
) -> None:
    exact = {
        "fallback_mode": "exact",
        "post_adaptation_policy_value": 32,
        "abstraction_transfer_status": "verified",
        "rejected_choice": {"mode": "macro_abstracted"},
    }
    assert strategic_api.scope_strategic_diagnostics(exact) == exact
    summary = {**exact, **declaration}
    metadata = dict(summary.get("metadata", {}))
    metadata.update(post_adaptation_policy_value=32, abstraction_transfer_status="verified")
    summary["metadata"] = metadata
    scoped = strategic_api.scope_strategic_diagnostics(summary)
    for section in (scoped, scoped["metadata"]):
        assert section["abstraction_transfer_status"] == "not_established"
        assert "post_adaptation_policy_value" not in section
    assert scoped["macro_game_diagnostic"]["post_adaptation_policy_value"] == 32
    assert scoped["fallback_mode"] == "macro_abstracted"
    assert strategic_api.scope_strategic_diagnostics(scoped) == scoped
    assert metadata["abstraction_transfer_status"] == "verified"
