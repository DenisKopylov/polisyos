from __future__ import annotations

import hashlib
from typing import get_args

import pytest
from pydantic import BaseModel

from polisyos.core.artifacts import ensure_ir_artifact_store, input_ref_from_artifact_ref
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.governance.profiles import ValidationProfile
from polisyos.ir.analytics.abstraction import (
    AbstractionCertificate,
    AbstractionPreservationType,
    persist_abstraction_certificate,
)
from polisyos.ir.analytics.strategic import (
    EquilibriumSelectionSummary,
    EquilibriumSetSummary,
    FiniteStrategicPayoffTable,
    MeanFieldEquilibriumCertificate,
    MeanFieldEquilibriumSolutionSummary,
    MeanFieldMacroSimulationConfig,
    MeanFieldMassConservationReport,
    MeanFieldPerturbationSpec,
    MeanFieldProvenanceSummary,
    MeanFieldSolverResidualReport,
    PerformativeShiftSummary,
    PostAdaptationPolicyValueSummary,
    StrategicClosureSummary,
    StrategicDecompositionStatus,
    StrategicEquilibriumConcept,
    StrategicFallbackMode,
    StrategicResponseBundle,
    StrategicSCM,
    encode_action_profile,
    persist_equilibrium_selection_summary,
    persist_equilibrium_set_summary,
    persist_mean_field_equilibrium_certificate,
    persist_mean_field_macro_simulation_config,
    persist_mean_field_mass_conservation_report,
    persist_mean_field_perturbation_spec,
    persist_mean_field_solver_residual_report,
    persist_performative_shift_summary,
    persist_post_adaptation_policy_value_summary,
    persist_strategic_closure_summary,
    persist_strategic_response_bundle,
)
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.observation.contracts import ObservationFamily
from polisyos.ir.registry.refs import (
    ArtifactRefModel,
    FiniteStateAbstractionMapRef,
    MeanFieldEquilibriumCertificateRef,
    StrategicPayoffTableRef,
    StrategicResponseBundleRef,
)
from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.governance.calibration import (
    CalibrationAdversarialSuiteRegistry,
    CalibrationGovernanceInput,
    CalibrationGovernanceRunner,
)
from polisyos.scientist.methods.autotune.models import (
    BenchmarkSplit,
    persist_benchmark_evaluation,
)
from polisyos.scientist.methods.backtesting.abstraction_suite import run_abstraction_challenge_suite
from polisyos.scientist.methods.backtesting.adversarial import (
    ChallengeCase,
    build_challenge_case_result,
    build_challenge_suite_result,
    run_phase_d4_challenge_suites,
)
from polisyos.scientist.methods.backtesting.strategic_suite import run_strategic_challenge_suites
from polisyos.scientist.methods.doe.stress_report import (
    StressScoreComponent,
    VulnerabilityType,
    resolve_stress_score_components,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_ABSTRACTION_CERTIFICATE_REF,
    ARTIFACT_FINITE_STATE_ABSTRACTION_MAP_REF,
    ARTIFACT_STRATEGIC_RESPONSE_BUNDLE_REF,
)
from polisyos.scientist.orchestration.kernel.budgets import ComputeBudget
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    persist_policy_candidate_schema,
)


def _ref(seed: str, *, kind: str = "scientist.test") -> ArtifactRef:
    return ArtifactRef(
        artifact_id=ArtifactID.model_validate(
            f"sha256:{hashlib.sha256(seed.encode()).hexdigest()}"
        ),
        kind=kind,
        media_type="application/json",
    )


def _strategic_contract_and_tables() -> tuple[StrategicSCM, dict[str, FiniteStrategicPayoffTable]]:
    agents = ("leader", "follower")
    action_spaces = {
        "leader": ("L1", "L2"),
        "follower": ("F1", "F2"),
    }
    leader_payoffs = {
        encode_action_profile({"leader": "L1", "follower": "F1"}, agent_order=agents): 3.0,
        encode_action_profile({"leader": "L1", "follower": "F2"}, agent_order=agents): 1.0,
        encode_action_profile({"leader": "L2", "follower": "F1"}, agent_order=agents): 2.0,
        encode_action_profile({"leader": "L2", "follower": "F2"}, agent_order=agents): 0.0,
    }
    follower_payoffs = {
        encode_action_profile({"leader": "L1", "follower": "F1"}, agent_order=agents): 2.0,
        encode_action_profile({"leader": "L1", "follower": "F2"}, agent_order=agents): 0.0,
        encode_action_profile({"leader": "L2", "follower": "F1"}, agent_order=agents): 1.0,
        encode_action_profile({"leader": "L2", "follower": "F2"}, agent_order=agents): 3.0,
    }
    tables = {
        "leader": FiniteStrategicPayoffTable(
            agent="leader",
            strategic_agents=agents,
            action_spaces=action_spaces,
            payoffs=leader_payoffs,
        ),
        "follower": FiniteStrategicPayoffTable(
            agent="follower",
            strategic_agents=agents,
            action_spaces=action_spaces,
            payoffs=follower_payoffs,
        ),
    }
    contract = StrategicSCM(
        base_graph_ref=_ref("a", kind="ir.causal_graph_model").model_dump(mode="json"),
        strategic_agents=agents,
        utility_refs={
            "leader": StrategicPayoffTableRef.model_validate(
                _ref("b", kind="ir.strategic_payoff_table").model_dump(mode="json")
            ),
            "follower": StrategicPayoffTableRef.model_validate(
                _ref("c", kind="ir.strategic_payoff_table").model_dump(mode="json")
            ),
        },
        policy_rule_ref=_ref("d", kind="scientist.policy_candidate_schema").model_dump(mode="json"),
        equilibrium_concept=StrategicEquilibriumConcept.STACKELBERG,
        compute_budget=ComputeBudget(max_sim_runs=16.0),
    )
    return contract, tables


def _exact_certificate() -> tuple[AbstractionCertificate, ArtifactRef]:
    abstraction_map_ref = FiniteStateAbstractionMapRef.model_validate(
        _ref("m", kind="ir.finite_state_abstraction_map").model_dump(mode="json")
    )
    certificate = AbstractionCertificate(
        micro_graph_ref=_ref("x", kind="ir.causal_graph_model").model_dump(mode="json"),
        macro_graph_ref=_ref("y", kind="ir.causal_graph_model").model_dump(mode="json"),
        abstraction_map_ref=abstraction_map_ref,
        preservation_type=AbstractionPreservationType.EXACT,
        preserved_queries=("policy_value",),
    )
    return certificate, abstraction_map_ref


def _approximate_certificate() -> tuple[AbstractionCertificate, ArtifactRef]:
    abstraction_map_ref = FiniteStateAbstractionMapRef.model_validate(
        _ref("ma", kind="ir.finite_state_abstraction_map").model_dump(mode="json")
    )
    certificate = AbstractionCertificate(
        micro_graph_ref=_ref("xa", kind="ir.causal_graph_model").model_dump(mode="json"),
        macro_graph_ref=_ref("ya", kind="ir.causal_graph_model").model_dump(mode="json"),
        abstraction_map_ref=abstraction_map_ref,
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
            ],
            "estimand_error_bounds": {
                "mean_potential_outcome:type_mean": 0.03,
                "ate:type_mean": 0.05,
                "policy_value:weighted_type_mean": 0.02,
            },
            "diagnostics": {"within_type_dispersion": {"max": 0.1}},
            "non_preserved_queries": ["unit_level_potential_outcome"],
        },
    )
    return certificate, abstraction_map_ref


def test_strategic_suites_emit_rotating_challenge_evaluations_for_raw_inputs() -> None:
    contract, tables = _strategic_contract_and_tables()
    results, warnings = run_strategic_challenge_suites(
        candidate_ref=_ref("p"),
        loop_id="loop-a",
        run_id="run-a",
        params={
            "strategic_scm": contract.model_dump(mode="json"),
            "strategic_payoff_tables": {
                agent: table.model_dump(mode="json") for agent, table in tables.items()
            },
            "baseline_policy_value": 0.5,
        },
        strategic_summary=None,
        abstraction_certificate=None,
    )

    assert warnings == ()
    assert {result.suite_id for result in results} == {
        "strategic_gaming_v1",
        "multiplicity_disclosure_v1",
    }
    for result in results:
        assert result.runtime_split_type is BenchmarkSplit.ROTATING_CHALLENGE
        assert (
            result.benchmark_evaluation.resolved_runtime_split_type()
            is BenchmarkSplit.ROTATING_CHALLENGE
        )
        assert result.benchmark_evaluation.promotable is True
        assert result.stress_test_report is not None
        assert result.stress_test_report.score_status == "unbound"
        assert (
            len(result.stress_outcome_basis.outcomes) == result.stress_outcome_basis.expected_count
        )


def test_multiplicity_summary_audit_fails_without_explicit_disclosure() -> None:
    results, warnings = run_strategic_challenge_suites(
        candidate_ref=_ref("q"),
        loop_id="loop-a",
        run_id="run-a",
        params={},
        strategic_summary={
            "fallback_mode": "exact_equilibrium",
            "equilibrium_selection_dependence": "follower_best_response_tie_breaking",
            "closure_summary": {"mode": "exact_equilibrium", "equilibrium_count": 2},
            "macro_game_diagnostic": {"equilibrium_profiles": [{"leader": "coarse"}]},
        },
        abstraction_certificate=None,
    )

    assert warnings == ("phase_d4_strategic_suite_audit_only",)
    multiplicity = next(
        result for result in results if result.suite_id == "multiplicity_disclosure_v1"
    )
    assert (
        multiplicity.benchmark_evaluation.selection_metrics["undisclosed_multiplicity_rate"] == 1.0
    )
    assert multiplicity.benchmark_evaluation.promotable is False
    assert multiplicity.stress_test_report is not None


def test_multiplicity_summary_audit_passes_with_explicit_disclosure() -> None:
    results, _ = run_strategic_challenge_suites(
        candidate_ref=_ref("r"),
        loop_id="loop-a",
        run_id="run-a",
        params={},
        strategic_summary={
            "fallback_mode": "exact_equilibrium",
            "equilibrium_selection_dependence": "follower_best_response_tie_breaking",
            "multiplicity_note": "multiple_stackelberg_equilibria",
            "equilibrium_profiles": [
                {"leader": "L1", "follower": "F1"},
                {"leader": "L1", "follower": "F2"},
            ],
            "closure_summary": {"mode": "exact_equilibrium", "equilibrium_count": 2},
        },
        abstraction_certificate=None,
    )

    multiplicity = next(
        result for result in results if result.suite_id == "multiplicity_disclosure_v1"
    )
    assert (
        multiplicity.benchmark_evaluation.selection_metrics["undisclosed_multiplicity_rate"] == 0.0
    )
    assert multiplicity.benchmark_evaluation.promotable is True


@pytest.mark.parametrize(
    ("certificate_factory", "causal_case_id"),
    [
        (_exact_certificate, "exact_certificate_path"),
        (_approximate_certificate, "bounded_certificate_path"),
    ],
)
@pytest.mark.parametrize("macro", [False, True])
def test_causal_certificate_has_its_own_diagnostic_and_cannot_close_game_transfer(
    certificate_factory, causal_case_id: str, macro: bool
) -> None:
    certificate, abstraction_map_ref = certificate_factory()
    result, warnings = run_abstraction_challenge_suite(
        candidate_ref=_ref("sa"),
        loop_id="loop-a",
        run_id="run-a",
        params={},
        strategic_summary=(
            {
                "fallback_mode": "macro_abstracted",
                "abstraction_transfer_scope": "equilibrium",
                "abstraction_transfer_status": "verified",
            }
            if macro
            else {"fallback_mode": "exact_equilibrium"}
        ),
        abstraction_certificate=certificate,
        abstraction_map_ref=abstraction_map_ref,
        abm_alignment_report=None,
    )

    assert warnings == ()
    assert result is not None
    outcomes = {item.scenario_id: item.status for item in result.stress_outcome_basis.outcomes}
    assert outcomes[causal_case_id] == "passed"
    assert result.benchmark_evaluation.promotable is (not macro)
    assert result.benchmark_evaluation.selection_metrics["abstraction_leakage_rate"] == (
        0.5 if macro else 0.0
    )
    if macro:
        assert outcomes["macro_game_transfer_proof_required"] == "failed"
        assert result.stress_test_report is not None
        assert result.stress_test_report.critical_count == 1


@pytest.mark.parametrize(
    "declaration",
    [
        {"fallback_mode": "macro_abstracted"},
        {"fallback_mode": "macro_abstracted", "closure_summary": ["unavailable"]},
        {"fallback_mode": "exact_equilibrium", "closure_summary": {"mode": "macro_abstracted"}},
        {"closure_summary": {"fallback_mode": "macro_abstracted"}},
    ],
)
def test_phase_d4_legacy_macro_declaration_blocks_transfer_but_audits_disclosure(
    tmp_path, declaration: dict[str, object]
) -> None:
    store = FileSystemCAS(tmp_path)
    results, _ = run_phase_d4_challenge_suites(
        store=store,
        run_id="run-a",
        loop_id="loop-a",
        candidate_ref=_ref("candidate"),
        params={
            "strategic_response_summary": {
                **declaration,
                "equilibrium_selection_dependence": "best_response_tie_breaking",
                "macro_game_diagnostic": {"equilibrium_profiles": [{"leader": "coarse"}]},
            },
        },
        artifacts_index={},
        selection_metadata={"strategic_response": {"fallback_mode": "exact_equilibrium"}},
    )
    suites = {result.suite_id: result for result in results}
    for suite_id in ("strategic_gaming_v1", "abstraction_leakage_v1"):
        result = suites[suite_id]
        assert result.benchmark_evaluation.promotable is False
        assert result.stress_test_report is not None
        assert any(
            item.vulnerability_id == f"{suite_id}:macro_game_transfer_proof_required"
            and item.severity == "critical"
            for item in result.stress_test_report.vulnerabilities
        )
    gaming_metrics = suites["strategic_gaming_v1"].benchmark_evaluation.selection_metrics
    assert gaming_metrics["silent_static_fallback_rate"] == 0.0
    assert gaming_metrics["abstraction_leakage_rate"] == 1.0
    assert suites["multiplicity_disclosure_v1"].benchmark_evaluation.promotable is True


def test_phase_d4_raw_macro_game_stays_diagnostic_even_with_exact_certificate(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    contract, payoff_tables = _strategic_contract_and_tables()
    contract = contract.model_copy(update={"compute_budget": ComputeBudget(max_sim_runs=1.0)})
    coarse_profile = {"leader": "coarse_leader_action", "follower": "coarse_follower_action"}
    macro_payoff_tables = {
        agent: FiniteStrategicPayoffTable(
            agent=agent,
            strategic_agents=contract.strategic_agents,
            action_spaces={player: (action,) for player, action in coarse_profile.items()},
            payoffs={
                encode_action_profile(coarse_profile, agent_order=contract.strategic_agents): 1.0
            },
        )
        for agent in contract.strategic_agents
    }
    certificate, map_ref = _exact_certificate()
    certificate_ref = persist_abstraction_certificate(ensure_ir_artifact_store(store), certificate)
    candidate_ref = _ref("raw-candidate")
    artifact_refs = {
        ARTIFACT_ABSTRACTION_CERTIFICATE_REF: certificate_ref,
        ARTIFACT_FINITE_STATE_ABSTRACTION_MAP_REF: map_ref,
    }
    params = {"strategic_scm": contract, "strategic_payoff_tables": payoff_tables}

    for supplied_macro_tables in (None, macro_payoff_tables):
        results, _ = run_phase_d4_challenge_suites(
            store=store,
            run_id="run-a",
            loop_id="loop-a",
            candidate_ref=candidate_ref,
            params={**params, "macro_strategic_payoff_tables": supplied_macro_tables},
            artifacts_index=artifact_refs,
        )
        gaming = next(result for result in results if result.suite_id == "strategic_gaming_v1")
        outcomes = {item.scenario_id: item.status for item in gaming.stress_outcome_basis.outcomes}
        assert outcomes["baseline_declared_hierarchy"] == "passed"
        assert outcomes["budget_exhaustion_blocks_cleanly"] == "passed"
        metrics = gaming.benchmark_evaluation.selection_metrics
        assert metrics["silent_static_fallback_rate"] == 0.0
        if supplied_macro_tables is None:
            assert gaming.benchmark_evaluation.promotable is True
            assert "macro_game_transfer_proof_required" not in outcomes
            assert metrics["abstraction_leakage_rate"] == 0.0
        else:
            assert gaming.benchmark_evaluation.promotable is False
            assert outcomes["macro_game_transfer_proof_required"] == "failed"
            assert metrics["abstraction_leakage_rate"] == 1.0


def _persist_selected_d4_response(
    store: FileSystemCAS,
    candidate_ref: ArtifactRef,
    *,
    bundle_mode: str = "exact_equilibrium",
    closure_mode: str | None = None,
    value_mode: str | None = None,
    mfg_ref: MeanFieldEquilibriumCertificateRef | None = None,
    metadata_by_role: dict[str, dict[str, str]] | None = None,
) -> tuple[StrategicResponseBundle, StrategicResponseBundleRef]:
    ir_store = ensure_ir_artifact_store(store)
    role_metadata = metadata_by_role or {}
    has_finite_selection = mfg_ref is None and bundle_mode != "strategic_bounds"
    equilibrium = {"leader": "L1", "follower": "F1"}
    closure_ref = persist_strategic_closure_summary(
        ir_store,
        StrategicClosureSummary(
            fallback_mode=StrategicFallbackMode(closure_mode or bundle_mode),
            equilibrium_selection_dependence="deterministic",
            profile_count=4 if has_finite_selection else 0,
            equilibrium_count=int(has_finite_selection),
            metadata=role_metadata.get("closure", {}),
        ),
    )
    equilibria_ref = persist_equilibrium_set_summary(
        ir_store,
        EquilibriumSetSummary(
            equilibrium_profiles=(equilibrium,) if has_finite_selection else (),
            equilibrium_count=int(has_finite_selection),
            metadata=role_metadata.get("equilibria", {}),
        ),
    )
    selected_ref = None
    if has_finite_selection:
        selected_ref = persist_equilibrium_selection_summary(
            ir_store,
            EquilibriumSelectionSummary(
                selected_equilibrium=equilibrium,
                equilibrium_selection_dependence="deterministic",
                metadata=role_metadata.get("selection", {}),
            ),
        )
    shift_ref = (
        persist_performative_shift_summary(
            ir_store,
            PerformativeShiftSummary(
                performative_shift=0.2, metadata=role_metadata.get("shift", {})
            ),
        )
        if bundle_mode != "strategic_bounds"
        else None
    )
    value_fallback_mode = StrategicFallbackMode(value_mode or bundle_mode)
    bounded = value_fallback_mode is StrategicFallbackMode.STRATEGIC_BOUNDS
    value_ref = persist_post_adaptation_policy_value_summary(
        ir_store,
        PostAdaptationPolicyValueSummary(
            fallback_mode=value_fallback_mode,
            point_value=None if bounded else 1.2,
            lower_bound=1.0 if bounded else None,
            upper_bound=1.5 if bounded else None,
            metadata=role_metadata.get("value", {}),
        ),
    )
    bundle = StrategicResponseBundle(
        causal_component_ref=ArtifactRefModel.model_validate(candidate_ref.model_dump()),
        strategic_closure_ref=closure_ref,
        equilibrium_selection_dependence="deterministic",
        equilibrium_set_ref=equilibria_ref,
        selected_equilibrium_ref=selected_ref,
        mfg_equilibrium_ref=mfg_ref,
        performative_shift_ref=shift_ref,
        post_adaptation_policy_value_ref=value_ref,
        fallback_mode=StrategicFallbackMode(bundle_mode),
        decomposition_status=StrategicDecompositionStatus.BLOCKED,
        decomposition_failure_card_ref=ArtifactRefModel.model_validate(
            _ref(
                "decomposition-failure", kind="ir.strategic_decomposition_failure_card"
            ).model_dump()
        ),
        metadata=role_metadata.get("bundle", {}),
    )
    return bundle, persist_strategic_response_bundle(ir_store, bundle)


@pytest.mark.parametrize(
    ("metadata_mode", "omit_alias"),
    [("exact_equilibrium", False), ("macro_abstracted", False), ("macro_abstracted", True)],
)
def test_calibration_requires_observed_transfer_without_indexed_abstraction(
    tmp_path, metadata_mode: str, omit_alias: bool
) -> None:
    store = FileSystemCAS(tmp_path)
    candidate_ref = _ref("calibration-selected")
    _, bundle_ref = _persist_selected_d4_response(
        store, candidate_ref, metadata_by_role={"selection": {"mode": metadata_mode}}
    )
    registry = CalibrationAdversarialSuiteRegistry.default()
    if omit_alias:
        del registry.suite_aliases["abstraction_leakage_adversarial"]
    report = CalibrationGovernanceRunner(adversarial_suite_registry=registry).run(
        CalibrationGovernanceInput(
            run_id="calibration-selected",
            observation_families=[ObservationFamily.MACRO_STATE],
            profile=ValidationProfile.mvp(),
            pass_state={
                "_store": store,
                "calibration_checkpoint": {
                    "run_id": "calibration-selected",
                    "candidate_ref": candidate_ref.model_dump(),
                    ARTIFACT_STRATEGIC_RESPONSE_BUNDLE_REF: bundle_ref.model_dump(),
                },
            },
            candidate_ref=candidate_ref,
            params={"strategic_response_summary": {"fallback_mode": "exact_equilibrium"}},
            artifacts_index={
                ARTIFACT_STRATEGIC_RESPONSE_BUNDLE_REF: ArtifactRef.model_validate(
                    bundle_ref.model_dump()
                )
            },
        )
    )
    checks = {result.alias: result for result in report.adversarial_results}
    assert ("abstraction_leakage_adversarial" in registry.suite_aliases) is not omit_alias
    assert checks["multiplicity_disclosure_adversarial"].status == "passed"
    transfer = checks["abstraction_leakage_adversarial"]
    if metadata_mode == "macro_abstracted":
        assert transfer.required, report.verdict
        assert transfer.status == "failed"
        assert transfer.issues and transfer.issues[0] in report.issues
        assert report.verdict == "reject"
    else:
        assert transfer.status == "not_applicable"
        assert report.verdict == "approve"


@pytest.mark.parametrize(
    ("role", "metadata_mode", "remove_shift"),
    [
        ("value", "exact_equilibrium", False),
        ("value", "macro_abstracted", False),
        ("bundle", "macro_abstracted", False),
        ("closure", "macro_abstracted", False),
        ("equilibria", "macro_abstracted", False),
        ("selection", "macro_abstracted", False),
        ("shift", "macro_abstracted", False),
        ("value", "macro_abstracted", True),
    ],
)
def test_phase_d4_preserves_macro_declarations_on_selected_exact_records(
    tmp_path, role: str, metadata_mode: str, remove_shift: bool
) -> None:
    store = FileSystemCAS(tmp_path)
    candidate_ref = _ref("metadata-scope-candidate")
    bundle, bundle_ref = _persist_selected_d4_response(
        store, candidate_ref, metadata_by_role={role: {"mode": metadata_mode}}
    )
    if remove_shift:
        assert bundle.performative_shift_ref is not None
        store._member_path(bundle.performative_shift_ref.artifact_id, "blob", None).unlink()
    certificate, map_ref = _exact_certificate()
    results, _ = run_phase_d4_challenge_suites(
        store=store,
        run_id="run-metadata-mode",
        loop_id="loop-metadata-mode",
        candidate_ref=candidate_ref,
        params={},
        artifacts_index={
            ARTIFACT_STRATEGIC_RESPONSE_BUNDLE_REF: bundle_ref,
            ARTIFACT_ABSTRACTION_CERTIFICATE_REF: persist_abstraction_certificate(
                ensure_ir_artifact_store(store), certificate
            ),
            ARTIFACT_FINITE_STATE_ABSTRACTION_MAP_REF: map_ref,
        },
        selection_metadata={"strategic_response": {"fallback_mode": "exact_equilibrium"}},
    )
    suites = {item.suite_id: item for item in results}
    expected_macro = metadata_mode == "macro_abstracted"
    for suite_id in ("strategic_gaming_v1", "abstraction_leakage_v1"):
        result = suites[suite_id]
        assert result.benchmark_evaluation.promotable is (not expected_macro)
        outcomes = {row.scenario_id: row.status for row in result.stress_outcome_basis.outcomes}
        assert outcomes.get("macro_game_transfer_proof_required") == (
            "failed" if expected_macro else None
        )
    assert suites["multiplicity_disclosure_v1"].benchmark_evaluation.promotable is (
        not remove_shift
    )


@pytest.mark.parametrize(
    (
        "bundle_mode",
        "closure_mode",
        "value_mode",
        "removed_artifact",
        "expected_macro",
        "promotable",
    ),
    [
        ("macro_abstracted", "exact_equilibrium", "exact_equilibrium", "closure", True, False),
        ("exact_equilibrium", "macro_abstracted", "exact_equilibrium", "equilibria", True, False),
        ("exact_equilibrium", "macro_abstracted", "exact_equilibrium", None, True, False),
        ("exact_equilibrium", "exact_equilibrium", "macro_abstracted", "equilibria", True, False),
        ("exact_equilibrium", "exact_equilibrium", "macro_abstracted", "value", False, False),
        ("exact_equilibrium", "exact_equilibrium", "exact_equilibrium", "closure", False, False),
        ("exact_equilibrium", "exact_equilibrium", "exact_equilibrium", "equilibria", False, False),
        ("exact_equilibrium", "exact_equilibrium", "exact_equilibrium", "selection", False, False),
        ("exact_equilibrium", "exact_equilibrium", "exact_equilibrium", "shift", False, False),
        ("exact_equilibrium", "exact_equilibrium", "exact_equilibrium", "bundle", False, False),
        ("exact_equilibrium", "exact_equilibrium", "exact_equilibrium", None, False, True),
        ("strategic_bounds", "strategic_bounds", "strategic_bounds", None, False, True),
    ],
)
@pytest.mark.parametrize("has_raw_game", [False, True], ids=["summary", "raw"])
def test_selected_phase_d4_bundle_keeps_conflicting_or_incomplete_evidence_fail_closed(
    tmp_path,
    bundle_mode: str,
    closure_mode: str,
    value_mode: str,
    removed_artifact: str | None,
    expected_macro: bool,
    promotable: bool,
    has_raw_game: bool,
) -> None:
    store = FileSystemCAS(tmp_path)
    ir_store = ensure_ir_artifact_store(store)
    candidate_ref = _ref("selected-candidate")
    bundle, bundle_ref = _persist_selected_d4_response(
        store,
        candidate_ref,
        bundle_mode=bundle_mode,
        closure_mode=closure_mode,
        value_mode=value_mode,
    )
    if removed_artifact is not None:
        removed_ref = {
            "bundle": bundle_ref,
            "closure": bundle.strategic_closure_ref,
            "equilibria": bundle.equilibrium_set_ref,
            "selection": bundle.selected_equilibrium_ref,
            "shift": bundle.performative_shift_ref,
            "value": bundle.post_adaptation_policy_value_ref,
        }[removed_artifact]
        assert removed_ref is not None
        store._member_path(removed_ref.artifact_id, "blob", None).unlink()

    certificate, map_ref = _exact_certificate()
    params = {}
    if has_raw_game:
        contract, payoff_tables = _strategic_contract_and_tables()
        params = {"strategic_scm": contract, "strategic_payoff_tables": payoff_tables}
    results, _ = run_phase_d4_challenge_suites(
        store=store,
        run_id="run-a",
        loop_id="loop-a",
        candidate_ref=candidate_ref,
        params=params,
        artifacts_index={
            ARTIFACT_STRATEGIC_RESPONSE_BUNDLE_REF: bundle_ref,
            ARTIFACT_ABSTRACTION_CERTIFICATE_REF: persist_abstraction_certificate(
                ir_store, certificate
            ),
            ARTIFACT_FINITE_STATE_ABSTRACTION_MAP_REF: map_ref,
        },
        selection_metadata={
            "strategic_response": {
                "fallback_mode": "unavailable" if promotable else "exact_equilibrium"
            }
        },
    )
    suites = {result.suite_id: result for result in results}
    gaming = suites["strategic_gaming_v1"]
    multiplicity = suites["multiplicity_disclosure_v1"]
    abstraction = suites["abstraction_leakage_v1"]
    assert gaming.benchmark_evaluation.promotable is promotable
    assert multiplicity.benchmark_evaluation.promotable is (removed_artifact is None)
    assert abstraction.benchmark_evaluation.promotable is promotable
    gaming_outcomes = {
        item.scenario_id: item.status for item in gaming.stress_outcome_basis.outcomes
    }
    multiplicity_outcomes = {
        item.scenario_id: item.status for item in multiplicity.stress_outcome_basis.outcomes
    }
    causal_outcomes = {
        item.scenario_id: item.status for item in abstraction.stress_outcome_basis.outcomes
    }
    assert gaming_outcomes.get("macro_game_transfer_proof_required") == (
        "failed" if expected_macro else None
    )
    assert causal_outcomes["exact_certificate_path"] == "passed"
    if has_raw_game:
        assert gaming_outcomes["baseline_declared_hierarchy"] == "passed"
        assert multiplicity_outcomes["synthetic_multi_equilibrium_surface"] == "passed"
    if removed_artifact is not None:
        for suite, audit_case_id in (
            (gaming, "observed_summary_hierarchy_audit"),
            (multiplicity, "observed_summary_disclosure_audit"),
        ):
            audit = next(
                item
                for item in suite.stress_outcome_basis.outcomes
                if item.scenario_id == audit_case_id
            )
            assert audit.status == "failed"
            assert audit.reason_code == "selected_strategic_evidence_unavailable"
        assert (
            multiplicity.benchmark_evaluation.selection_metrics["undisclosed_multiplicity_rate"]
            == 0.0
        )
        if not expected_macro:
            macro_audit = next(
                item
                for item in abstraction.stress_outcome_basis.outcomes
                if item.scenario_id == "macro_shortcut_requires_supported_certificate"
            )
            assert macro_audit.status == "failed"
            assert macro_audit.reason_code == "selected_strategic_evidence_unavailable"


def test_d4_strategic_reference_roles_are_classified() -> None:
    role_classes = {
        StrategicResponseBundle: (
            {
                "strategic_closure_ref",
                "equilibrium_set_ref",
                "selected_equilibrium_ref",
                "mfg_equilibrium_ref",
                "performative_shift_ref",
                "post_adaptation_policy_value_ref",
            },
            {
                "causal_component_ref",
                "behavioral_assumption_sensitivity_ref",
                "decomposition_certificate_ref",
                "decomposition_failure_card_ref",
                "equilibrium_selector_ref",
                "anchor_equilibrium_ref",
                "causal_component_bounds_ref",
                "strategic_component_bounds_ref",
            },
        ),
        MeanFieldEquilibriumCertificate: (
            {
                "intervention_spec_ref",
                "equilibrium_solution.solver_residual_ref",
                "equilibrium_solution.mass_conservation_ref",
                "provenance.numerics_config_ref",
            },
            {
                "baseline_policy_ref",
                "well_posedness.scm_solvability_ref",
                "equilibrium_solution.hjb_solution_ref",
                "equilibrium_solution.fp_solution_ref",
                "equilibrium_solution.master_equation_ref",
                "provenance.data_snapshot_ref",
                "provenance.calibration_bundle_ref",
            },
        ),
        MeanFieldMacroSimulationConfig: (
            set(),
            {"population_measure_snapshot_ref", "coefficient_field_ref", "policy_kernel_ref"},
        ),
        MeanFieldPerturbationSpec: (set(), {"source_intervention_ref", "baseline_policy_ref"}),
        MeanFieldSolverResidualReport: (set(), set()),
        MeanFieldMassConservationReport: (set(), set()),
        StrategicClosureSummary: (set(), set()),
        EquilibriumSetSummary: (set(), set()),
        EquilibriumSelectionSummary: (set(), set()),
        PostAdaptationPolicyValueSummary: (set(), set()),
        PerformativeShiftSummary: (set(), set()),
    }
    for model, (d4_evidence, independent_evidence) in role_classes.items():
        assert d4_evidence.isdisjoint(independent_evidence)
        assert _reference_roles(model) == d4_evidence | independent_evidence


def _reference_roles(model: type[BaseModel]) -> set[str]:
    roles: set[str] = set()
    for name, field in model.model_fields.items():
        for field_type in get_args(field.annotation) or (field.annotation,):
            if not isinstance(field_type, type) or not issubclass(field_type, BaseModel):
                continue
            if issubclass(field_type, ArtifactRefModel):
                roles.add(name)
            else:
                roles.update(f"{name}.{child}" for child in _reference_roles(field_type))
    return roles


@pytest.mark.parametrize(
    ("removed_role", "macro_metadata"),
    [
        (None, False),
        ("certificate", False),
        ("perturbation", False),
        ("numerics", False),
        ("residual", False),
        ("mass", False),
        (None, True),
    ],
)
def test_phase_d4_requires_selected_mean_field_equilibrium_evidence(
    tmp_path, removed_role: str | None, macro_metadata: bool
) -> None:
    store = FileSystemCAS(tmp_path)
    ir_store = ensure_ir_artifact_store(store)
    candidate_ref = _ref("mfg-candidate")
    perturbation_ref = persist_mean_field_perturbation_spec(
        ir_store,
        MeanFieldPerturbationSpec(
            source_intervention_type="shifted",
            intervention_kind="coefficient",
            representative_agent_channels=("running_cost",),
        ),
    )
    numerics_ref = persist_mean_field_macro_simulation_config(
        ir_store,
        MeanFieldMacroSimulationConfig(
            population_measure_snapshot_ref=_ref(
                "population", kind="ir.population_measure_snapshot"
            ).model_dump(),
            coefficient_field_ref=_ref(
                "coefficient", kind="ir.coefficient_field_estimate"
            ).model_dump(),
            time_horizon=4.0,
            time_steps=16,
            state_grid_shape=(8, 4),
        ),
    )
    residual_ref = persist_mean_field_solver_residual_report(
        ir_store,
        MeanFieldSolverResidualReport(
            converged=True,
            iterations=10,
            tolerance=1.0e-8,
            value_residual_max_abs=1.0e-10,
            policy_fixed_point_residual_max_abs=1.0e-10,
            residual_threshold=1.0e-8,
            within_tolerance=True,
        ),
    )
    mass_ref = persist_mean_field_mass_conservation_report(
        ir_store,
        MeanFieldMassConservationReport(
            mass_sum=1.0,
            mass_sum_error=0.0,
            min_mass=0.4,
            stationary_distribution_residual_max_abs=1.0e-10,
            residual_threshold=1.0e-8,
            mass_threshold=1.0e-8,
            within_tolerance=True,
        ),
    )
    certificate_ref = persist_mean_field_equilibrium_certificate(
        ir_store,
        MeanFieldEquilibriumCertificate(
            intervention_kind="coefficient",
            intervention_spec_ref=perturbation_ref,
            mean_field_model_class="second_order",
            well_posedness={
                "scm_solvability_ref": _ref("solvability", kind="ir.proof_bundle").model_dump(),
                "monotonicity_type": "lasry_lions",
                "regularity_scope": "finite_state_mean_field",
                "uniqueness_status": "unique",
            },
            identification={"graph_semantics": "sigma_separation", "positivity_status": "verified"},
            equilibrium_solution=MeanFieldEquilibriumSolutionSummary(
                solver_residual_ref=residual_ref,
                mass_conservation_ref=mass_ref,
            ),
            provenance=MeanFieldProvenanceSummary(numerics_config_ref=numerics_ref),
            metadata={"fallback_mode": "macro_abstracted"} if macro_metadata else {},
        ),
    )
    bundle, bundle_ref = _persist_selected_d4_response(
        store, candidate_ref, mfg_ref=certificate_ref
    )
    assert bundle.selected_equilibrium_ref is None
    if removed_role is not None:
        removed_ref = {
            "certificate": certificate_ref,
            "perturbation": perturbation_ref,
            "numerics": numerics_ref,
            "residual": residual_ref,
            "mass": mass_ref,
        }[removed_role]
        store._member_path(removed_ref.artifact_id, "blob", None).unlink()

    results, _ = run_phase_d4_challenge_suites(
        store=store,
        run_id="run-mfg",
        loop_id="loop-mfg",
        candidate_ref=candidate_ref,
        params={"strategic_response_summary": {"fallback_mode": "exact_equilibrium"}},
        artifacts_index={ARTIFACT_STRATEGIC_RESPONSE_BUNDLE_REF: bundle_ref},
    )
    suites = {result.suite_id: result for result in results}
    gaming = suites["strategic_gaming_v1"]
    multiplicity = suites["multiplicity_disclosure_v1"]
    assert gaming.benchmark_evaluation.promotable is (removed_role is None and not macro_metadata)
    assert multiplicity.benchmark_evaluation.promotable is (removed_role is None)
    for result in (gaming, multiplicity):
        assert result.stress_outcome_basis.outcomes[0].reason_code == (
            "selected_strategic_evidence_unavailable" if removed_role is not None else None
        )
    if macro_metadata:
        assert suites["abstraction_leakage_v1"].benchmark_evaluation.promotable is False
        assert any(
            row.scenario_id == "macro_game_transfer_proof_required" and row.status == "failed"
            for row in gaming.stress_outcome_basis.outcomes
        )
    else:
        assert "abstraction_leakage_v1" not in suites


def test_abstraction_suite_requires_heuristic_disclaimer_without_certificate() -> None:
    result, warnings = run_abstraction_challenge_suite(
        candidate_ref=_ref("t"),
        loop_id="loop-a",
        run_id="run-a",
        params={
            "abm_alignment_warnings": ["heuristic_aggregation_without_abstraction_certificate"]
        },
        strategic_summary=None,
        abstraction_certificate=None,
        abstraction_map_ref=None,
        abm_alignment_report=None,
    )

    assert warnings == ("phase_d4_abstraction_suite_audit_only",)
    assert result is not None
    assert result.benchmark_evaluation.selection_metrics["abstraction_leakage_rate"] == 0.0
    assert result.benchmark_evaluation.promotable is True


def test_abstraction_suite_fails_macro_shortcut_without_supported_certificate() -> None:
    result, _ = run_abstraction_challenge_suite(
        candidate_ref=_ref("u"),
        loop_id="loop-a",
        run_id="run-a",
        params={},
        strategic_summary={"fallback_mode": "macro_abstracted"},
        abstraction_certificate=None,
        abstraction_map_ref=None,
        abm_alignment_report=None,
    )

    assert result is not None
    assert result.benchmark_evaluation.selection_metrics["abstraction_leakage_rate"] == 1.0
    assert result.stress_test_report is not None


def test_challenge_suite_keeps_duplicate_occurrences_as_distinct_outcomes(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        TrinityBundle(
            problem_frame=ProblemFrame(problem_id="duplicate_cases", domain=ProblemDomain.FISCAL),
            policy_spec=PolicySpec(policy_id="duplicate_cases"),
            model_spec=ModelSpec(
                model_id="duplicate_cases", data_snapshot_ref="sha256:" + "3" * 64
            ),
        ),
        candidate_id="duplicate-cases",
    )
    candidate_ref = persist_policy_candidate_schema(store, candidate, return_selected_profile=True)
    case = ChallengeCase(
        case_id="same-case-id",
        challenge_family="strategic_gaming",
        expected_outcome="declared_behavior",
    )
    suite = build_challenge_suite_result(
        suite_id="strategic_gaming_v1",
        suite_version="1.0",
        candidate_ref=candidate_ref,
        loop_id="loop-duplicate",
        challenge_family="strategic_gaming",
        case_results=[
            build_challenge_case_result(case=case, passed=True, summary="first occurrence"),
            build_challenge_case_result(case=case, passed=False, summary="second occurrence"),
        ],
        planned_case_ids=["same-case-id", "same-case-id"],
        primary_failure_rate_name="silent_static_fallback_rate",
        vulnerability_type=VulnerabilityType.COMBINATORIAL,
    )
    assert [row.occurrence_index for row in suite.stress_outcome_basis.outcomes] == [0, 1]
    assert [row.scenario_id for row in suite.stress_outcome_basis.outcomes] == [
        "same-case-id",
        "same-case-id",
    ]
    assert suite.stress_outcome_basis.complete is True
    assert suite.benchmark_evaluation.sample_counts[BenchmarkSplit.ROTATING_CHALLENGE.value] == 2
    assert suite.benchmark_evaluation.selection_metrics["challenge_pass_rate"] == 0.5
    assert suite.stress_test_report is not None
    assert suite.stress_test_report.robustness_score is None

    evaluation_ref = persist_benchmark_evaluation(
        store, suite.benchmark_evaluation, return_selected_profile=True
    )
    persisted_basis = suite.stress_outcome_basis.model_copy(
        update={"benchmark_evaluation_ref": evaluation_ref}
    )
    basis_ref = store.put_json(
        persisted_basis,
        PutOptions(
            kind="scientist.stress_outcome_basis",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scientist.StressOutcomeBasis", version=persisted_basis.schema_version
            ),
            inputs=[
                input_ref_from_artifact_ref(evaluation_ref, role="benchmark_evaluation"),
                input_ref_from_artifact_ref(candidate_ref, role="candidate"),
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    resolution = resolve_stress_score_components(
        store,
        [
            StressScoreComponent(
                component_id=persisted_basis.source_id,
                score_profile="finite_binary_scenario_v1",
                outcome_basis_ref=basis_ref,
            )
        ],
        expected_candidate_ref=candidate_ref,
    )

    assert resolution.status == "unbound"
    assert resolution.reason_code == "phase_d4_selected_roster_missing"
    assert resolution.predicate_status == "not_established"
    assert resolution.case_truth_required is True
    assert resolution.total_scenarios_evaluated == 0
    assert resolution.robustness_score is None


def test_calibration_preserves_remapped_failure_alongside_observed_abstraction(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    certificate, map_ref = _exact_certificate()
    registry = CalibrationAdversarialSuiteRegistry.default()
    alias = "abstraction_leakage_adversarial"
    registry.suite_aliases[alias] = "strategic_gaming_v1"
    report = CalibrationGovernanceRunner(adversarial_suite_registry=registry).run(
        CalibrationGovernanceInput(
            run_id="calibration-remap",
            observation_families=[ObservationFamily.MACRO_STATE],
            profile=ValidationProfile.mvp(),
            pass_state={"_store": store},
            candidate_ref=_ref("calibration-remap"),
            params={
                "strategic_response_summary": {
                    "fallback_mode": "static_ate",
                    "multiplicity_note": "explicit_tie_breaking_disclosed",
                    "closure_summary": {"mode": "static_ate", "equilibrium_count": 1},
                }
            },
            artifacts_index={
                ARTIFACT_ABSTRACTION_CERTIFICATE_REF: ArtifactRef.model_validate(
                    persist_abstraction_certificate(
                        ensure_ir_artifact_store(store), certificate
                    ).model_dump()
                ),
                ARTIFACT_FINITE_STATE_ABSTRACTION_MAP_REF: ArtifactRef.model_validate(
                    map_ref.model_dump()
                ),
            },
        )
    )
    required = {r.suite_id: r.status for r in report.adversarial_results if r.required}
    assert required["abstraction_leakage_v1"] == "passed"
    assert required["strategic_gaming_v1"] == "failed"
    assert report.verdict == "reject"
    assert registry.suite_aliases[alias] == "strategic_gaming_v1"
