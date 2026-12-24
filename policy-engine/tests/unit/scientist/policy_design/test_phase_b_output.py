from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.ir.analytics.cross_graph import (
    CrossGraphEvidenceProfile,
    CrossGraphEvidenceSummary,
    EvidenceNeed,
    EvidenceNeedAssessment,
    EvidenceNeedType,
    EvidenceSourceKind,
    EvidenceSourceState,
    EvidenceSourceStatus,
    EvidenceStatus,
    LegalStatus,
    ObservabilityStatus,
    TransportStatus,
)
from polisyos.ir.analytics.decision_layer import (
    SocialWeightManifestArtifact,
    build_optimization_ambiguity_certificate,
    persist_optimization_ambiguity_certificate,
    persist_social_weight_manifest,
)
from polisyos.ir.analytics.distributional import (
    CohortDimension,
    CohortImpact,
    DimensionBreakdown,
    DistributionalReport,
    ImpactDirection,
    MetricUnit,
    WinnersLosersEntry,
    WinnersLosersTable,
)
from polisyos.ir.analytics.welfare import (
    GEUncertaintyBundle,
    GEUncertaintyRepresentation,
    WelfareBundle,
    WelfareIntervalSemantics,
    WelfareMethod,
    WelfareStatus,
    persist_ge_uncertainty_bundle,
    persist_welfare_bundle,
)
from polisyos.ir.governance.policy_spec import InterventionSpec, ParameterSpec, PolicySpec
from polisyos.ir.governance.problem_frame import (
    ConstraintSpec,
    ConstraintType,
    ObjectiveSpec,
    ProblemDomain,
    ProblemFrame,
)
from polisyos.ir.kernel.values import MoneyValue
from polisyos.ir.model_layer.model_spec import AssumptionSpec, AssumptionType, ModelSpec
from polisyos.ir.model_layer.types import OptimizationDirection, SelectorOperator
from polisyos.ir.registry.refs import ArtifactRefModel
from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.evidence.claims.head_index import build_default_claim_ledger_owner
from polisyos.scientist.methods.search.frontier import policy_candidate_hash
from polisyos.scientist.methods.search.judge_stack import JudgeVerdict
from polisyos.scientist.methods.search.pareto_registry import (
    ParetoBasisScope,
    ParetoRegistry,
    ParetoRegistryEntry,
    ParetoRegistrySnapshot,
    ParetoView,
    ParetoViewAssessment,
    ParetoViewProjection,
)
from polisyos.scientist.methods.search.readiness import (
    DecisionReadiness,
    DecisionReadinessContract,
    persist_decision_readiness_contract,
)
from polisyos.scientist.methods.search.transfer_context import TransferContext
from polisyos.scientist.methods.search.uncertainty import (
    UncertaintyEnvelope,
    UncertaintyEstimate,
    UncertaintyType,
)
from polisyos.scientist.policy_design.objectives import (
    ConstraintStatus,
    ObjectiveChannelValue,
    ObjectiveDirection,
    ObjectiveKind,
    PolicyEvaluationVector,
)
from polisyos.scientist.policy_design.output import (
    PolicyArtifactBuilder,
    PolicyArtifactBuildInput,
    PolicyBrief,
    PolicyFrontierReport,
    RejectedAlternativesSummary,
    TranslatorComplianceDiagnosticReport,
    UncertaintyReport,
    load_champion_policy_dossier,
    load_policy_artifact_bundle,
    load_policy_brief,
    load_policy_frontier_report,
    load_rejected_alternatives_summary,
    load_replayable_audit_bundle,
    load_uncertainty_report,
    persist_policy_frontier_report,
    persist_rejected_alternatives_summary,
    persist_translator_compliance_diagnostic_report,
)
from polisyos.scientist.policy_design.phase3 import Phase3CertificateStatus
from polisyos.scientist.policy_design.schema import (
    BudgetAllocationEntry,
    MonitoringSignalSpec,
    ParameterScheduleEntry,
    PolicyCandidateSchema,
    RolloutStep,
    TargetPopulationSpec,
    persist_policy_candidate_schema,
)
from polisyos.scientist.policy_design.translator import (
    TranslatorCompliancePass,
    TranslatorComplianceResult,
)


def _bundle() -> TrinityBundle:
    return TrinityBundle(
        problem_frame=ProblemFrame(
            problem_id="problem_policy",
            domain=ProblemDomain.FISCAL,
            objectives=[
                ObjectiveSpec(
                    objective_id="welfare",
                    metric_id="welfare_metric",
                    direction=OptimizationDirection.MAXIMIZE,
                )
            ],
            hard_constraints=[
                ConstraintSpec(
                    constraint_id="budget_cap",
                    constraint_type=ConstraintType.HARD,
                    value=MoneyValue(amount=Decimal("100"), currency="USD"),
                    operator="<=",
                    notes=["budget ceiling"],
                )
            ],
        ),
        policy_spec=PolicySpec(
            policy_id="policy_policy",
            interventions=[
                InterventionSpec(
                    intervention_id="tax_cut",
                    kind="tax_policy",
                    target={
                        "kind": "predicate",
                        "field": "id",
                        "operator": SelectorOperator.EQUALS,
                        "value": "all",
                    },
                    schedule={"start_step": 0, "duration_steps": 2},
                    params={"rate": Decimal("0.1")},
                ),
                InterventionSpec(
                    intervention_id="wage_credit",
                    kind="transfer_policy",
                    target={
                        "kind": "predicate",
                        "field": "id",
                        "operator": SelectorOperator.EQUALS,
                        "value": "all",
                    },
                    schedule={"start_step": 0, "duration_steps": 2},
                    params={"credit": Decimal("10")},
                ),
            ],
            parameters=[
                ParameterSpec(
                    param_id="tax_rate",
                    intervention_id="tax_cut",
                    param_path="rate",
                    default_value=Decimal("0.1"),
                    min_value=Decimal("0.05"),
                    max_value=Decimal("0.2"),
                )
            ],
        ),
        model_spec=ModelSpec(
            model_id="model_policy",
            data_snapshot_ref="sha256:" + "1" * 64,
            assumptions=[
                AssumptionSpec(
                    assumption_id="elasticity",
                    assumption_type=AssumptionType.PARAMETRIC,
                    description="Elasticity remains stable in the policy horizon.",
                )
            ],
        ),
    )


def _candidate() -> PolicyCandidateSchema:
    bundle = _bundle()
    return PolicyCandidateSchema(
        candidate_id="candidate_policy",
        trinity_bundle=bundle,
        target_population=TargetPopulationSpec(
            population_id="population_policy",
            description="General population",
            geography="national",
        ),
        rollout_plan=[
            RolloutStep(
                step_id="step_tax",
                intervention_id="tax_cut",
                order=0,
                schedule={"start_step": 0, "duration_steps": 2},
            ),
            RolloutStep(
                step_id="step_credit",
                intervention_id="wage_credit",
                order=1,
                schedule={"start_step": 0, "duration_steps": 2},
            ),
        ],
        budget_allocation=[
            BudgetAllocationEntry(
                allocation_id="alloc_policy",
                intervention_id="tax_cut",
                amount=MoneyValue(amount=Decimal("90"), currency="USD"),
            )
        ],
        parameter_schedule=[
            ParameterScheduleEntry(
                entry_id="schedule_tax_rate",
                param_id="tax_rate",
                scheduled_value=Decimal("0.1"),
            )
        ],
        monitoring_plan=[
            MonitoringSignalSpec(
                monitoring_id="monitor_1",
                metric_id="welfare_metric",
                intervention_id="tax_cut",
            )
        ],
        metadata={"policy_family": "core_family", "evidence_depth": "replicated"},
    )


def _distributional_report() -> DistributionalReport:
    return DistributionalReport(
        breakdowns=[
            DimensionBreakdown(
                dimension=CohortDimension.INCOME_QUINTILE,
                dimension_label="Income quintiles",
                primary_metric="income",
                primary_metric_unit=MetricUnit.PERCENT,
                cohorts=[
                    CohortImpact(
                        cohort_id="low_income",
                        cohort_label="Low income",
                        population_share=0.5,
                        metric_deltas={"income": -1.0},
                        impact_direction=ImpactDirection.NEGATIVE,
                        is_vulnerable=True,
                    ),
                    CohortImpact(
                        cohort_id="high_income",
                        cohort_label="High income",
                        population_share=0.5,
                        metric_deltas={"income": 2.0},
                        impact_direction=ImpactDirection.POSITIVE,
                    ),
                ],
                gini_before=0.3,
                gini_after=0.32,
            )
        ],
        winners_losers=WinnersLosersTable(
            winners=[
                WinnersLosersEntry(
                    cohort_id="high_income",
                    cohort_label="High income",
                    dimension=CohortDimension.INCOME_QUINTILE,
                    net_impact=2.0,
                    impact_direction=ImpactDirection.POSITIVE,
                    population_share=0.5,
                    key_metric="income",
                    key_metric_delta=2.0,
                )
            ],
            losers=[
                WinnersLosersEntry(
                    cohort_id="low_income",
                    cohort_label="Low income",
                    dimension=CohortDimension.INCOME_QUINTILE,
                    net_impact=-1.0,
                    impact_direction=ImpactDirection.NEGATIVE,
                    population_share=0.5,
                    key_metric="income",
                    key_metric_delta=-1.0,
                    is_vulnerable=True,
                )
            ],
        ),
        overall_gini_before=0.3,
        overall_gini_after=0.32,
    )


def _cross_graph_profile() -> CrossGraphEvidenceProfile:
    return CrossGraphEvidenceProfile(
        summary=CrossGraphEvidenceSummary(total_needs=1),
        needs=[
            EvidenceNeedAssessment(
                need=EvidenceNeed(
                    need_id="need_1",
                    need_type=EvidenceNeedType.OBJECTIVE_METRIC,
                    source_path="problem_frame.objectives[0]",
                    metric_id="welfare_metric",
                ),
                legal_status=LegalStatus.ALLOWED,
                observability_status=ObservabilityStatus.DIRECT,
                evidence_status=EvidenceStatus.SUPPORTED,
                transport_status=TransportStatus.PARTIALLY_IDENTIFIED,
                confidence=0.8,
            )
        ],
    )


def _degraded_cross_graph_profile() -> CrossGraphEvidenceProfile:
    return CrossGraphEvidenceProfile(
        summary=CrossGraphEvidenceSummary(total_needs=1),
        needs=[
            EvidenceNeedAssessment(
                need=EvidenceNeed(
                    need_id="need_1",
                    need_type=EvidenceNeedType.OBJECTIVE_METRIC,
                    source_path="problem_frame.objectives[0]",
                    metric_id="welfare_metric",
                ),
                legal_status=LegalStatus.ALLOWED,
                observability_status=ObservabilityStatus.UNKNOWN,
                evidence_status=EvidenceStatus.SUPPORTED,
                transport_status=TransportStatus.PARTIALLY_IDENTIFIED,
                confidence=0.8,
            )
        ],
        source_statuses={
            "academic": EvidenceSourceStatus(
                source=EvidenceSourceKind.ACADEMIC,
                configured=False,
                status=EvidenceSourceState.MISSING_CONFIG,
            ),
            "datasets": EvidenceSourceStatus(
                source=EvidenceSourceKind.DATASETS,
                configured=False,
                status=EvidenceSourceState.MISSING_PATH,
            ),
        },
    )


def _evaluation_vector(candidate: PolicyCandidateSchema) -> PolicyEvaluationVector:
    return PolicyEvaluationVector(
        candidate_id=candidate.candidate_id,
        primary={
            "policy_value": ObjectiveChannelValue(
                name="policy_value",
                kind=ObjectiveKind.PRIMARY,
                value=1.2,
                direction=ObjectiveDirection.MAXIMIZE,
            )
        },
        hard_constraints={
            "policy_budget_constraint": ObjectiveChannelValue(
                name="policy_budget_constraint",
                kind=ObjectiveKind.HARD_CONSTRAINT,
                value=0.95,
                direction=ObjectiveDirection.MINIMIZE,
                threshold=1.0,
                status=ConstraintStatus.NEAR_BINDING,
            )
        },
        secondary={},
        penalties={},
        feasible=True,
        blocking_reasons=[],
        metadata={"policy_family": "core_family", "candidate_hash": candidate.candidate_hash()},
    )


def _readiness_contract() -> DecisionReadinessContract:
    return DecisionReadinessContract(
        readiness_level=DecisionReadiness.RECOMMENDATION_READY,
        required_judges_passed=["structural", "statistical"],
        required_uncertainty_bounds={},
        mandatory_human_gate=True,
        assumptions_must_be_surfaced=[
            "Elasticity remains stable in the policy horizon.",
            "Hard constraint near binding: policy_budget_constraint",
        ],
        expiry_conditions=["freshness_violation"],
        evidence_depth_required="replicated",
    )


def _policy_brief() -> PolicyBrief:
    return PolicyBrief(
        title="Policy brief for candidate_policy",
        executive_summary=(
            "Candidate_policy improves the welfare objective, but low-income households "
            "remain exposed to measurable harm and the budget constraint is near binding. "
            "Elasticity remains stable in the policy horizon. Human review is required."
        ),
        readiness_level=DecisionReadiness.RECOMMENDATION_READY.value,
        surfaced_assumptions=[
            "Elasticity remains stable in the policy horizon.",
            "Hard constraint near binding: policy_budget_constraint",
        ],
        uncertainty_highlights=[
            f"{kind.value}: {estimate.level:.3f}"
            for kind, estimate in _uncertainty().uncertainties.items()
        ],
        subgroup_harms=["Low income"],
        hard_constraint_notes=["policy_budget_constraint"],
    )


def _translator_compliance(
    store: FileSystemCAS,
    source: PolicyArtifactBuildInput,
) -> TranslatorComplianceResult:
    builder = PolicyArtifactBuilder()
    constraint_report = builder._build_constraint_report(source)
    subgroup_report = builder._build_subgroup_report(source)
    uncertainty_report = builder._build_uncertainty_report(source)
    gate_packet = builder._build_governance_gate_packet(source)
    dossier = builder._build_dossier(
        source=source,
        constraint_report=constraint_report,
        subgroup_report=subgroup_report,
        uncertainty_report=uncertainty_report,
        transport_report=builder._build_transportability_report(source),
        gate_packet=gate_packet,
        implementation_plan=builder._build_implementation_plan(source),
    )
    result = TranslatorCompliancePass().evaluate(
        source.policy_brief,
        dossier=dossier,
        readiness_contract=source.readiness_contract,
        constraint_report=constraint_report,
        subgroup_report=subgroup_report,
        uncertainty_report=uncertainty_report,
    )
    assert result.passed, [finding.model_dump(mode="json") for finding in result.findings]
    diagnostic = TranslatorComplianceDiagnosticReport(
        run_id=source.run_id,
        candidate_id=source.candidate.candidate_id,
        candidate_hash=source.candidate_hash,
        candidate=source.candidate,
        candidate_audience=source.policy_brief.audience,
        outcome="candidate" if result.passed else "blocked",
        compliance_passed=result.passed,
        candidate_brief=source.policy_brief,
        constraint_report=constraint_report,
        subgroup_report=subgroup_report,
        uncertainty_report=uncertainty_report,
        claim_basis=result.claim_basis,
        candidate_sections=result.candidate_sections,
        findings=result.findings,
        source_refs={
            **({"candidate": source.candidate_ref} if source.candidate_ref else {}),
            **({"readiness_contract": source.readiness_ref} if source.readiness_ref else {}),
        },
    )
    diagnostic_ref = persist_translator_compliance_diagnostic_report(store, diagnostic)
    return result.model_copy(update={"diagnostic_artifact_ref": diagnostic_ref})


def _phase3_passed(store: FileSystemCAS) -> Phase3CertificateStatus:
    matrix_ref = store.put_json(
        {"matrix": [[1]]},
        PutOptions(kind="ir.welfare_multiplier_matrix", media_type="application/json"),
    )
    social_weight_ref = persist_social_weight_manifest(
        _ensure_ir_artifact_store(store),
        SocialWeightManifestArtifact(
            manifest_ref="swr://phase-b-output/test@1.0.0#weights",
            method_fqn="policy.welfare.state_dependent_inverse_social_weights@1.0.0",
            normalization="mean_one",
            income_grid=(0.0, 1.0),
            weights_on_grid=(1.0, 1.0),
            state_keys=("income",),
        ),
    )
    ge_ref = persist_ge_uncertainty_bundle(
        _ensure_ir_artifact_store(store),
        GEUncertaintyBundle(
            model_class="linearized_ge_io",
            representation=GEUncertaintyRepresentation.MULTIPLIER_INTERVALS,
            multiplier_shape=(1, 1),
            point_multiplier_ref=ArtifactRefModel.model_validate(
                matrix_ref.model_dump(mode="json")
            ),
            lower_multiplier_ref=ArtifactRefModel.model_validate(
                matrix_ref.model_dump(mode="json")
            ),
            upper_multiplier_ref=ArtifactRefModel.model_validate(
                matrix_ref.model_dump(mode="json")
            ),
        ),
    )
    welfare_ref = persist_welfare_bundle(
        _ensure_ir_artifact_store(store),
        WelfareBundle(
            welfare_measure="net_social_welfare",
            model_class="linearized_ge_io",
            ge_multiplier_semantics="leontief_inverse",
            social_weight_ref=social_weight_ref,
            ge_uncertainty_ref=ge_ref,
            point_estimate=1.0,
            credible_interval=(0.9, 1.1),
            robust_interval=(0.8, 1.2),
            interval_semantics=WelfareIntervalSemantics.MIXED_NESTED,
            method_used=WelfareMethod.MIXED_NESTED,
            status=WelfareStatus.OK,
        ),
    )
    ambiguity_ref = persist_optimization_ambiguity_certificate(
        _ensure_ir_artifact_store(store),
        build_optimization_ambiguity_certificate(
            {"mode": "not_applicable"},
            mode="not_applicable",
            source_kind="test",
            overall_status="pass",
        ),
    )
    return Phase3CertificateStatus(
        welfare_bundle_ref=welfare_ref,
        ambiguity_certificate_ref=ambiguity_ref,
        gate_passed=True,
    )


def _uncertainty() -> UncertaintyEnvelope:
    return UncertaintyEnvelope.from_partial(
        {
            UncertaintyType.STATISTICAL: UncertaintyEstimate(
                level=0.2,
                source="test",
                quantification_method="bootstrap",
                is_reducible=True,
            ),
            UncertaintyType.STRUCTURAL: UncertaintyEstimate(
                level=0.3,
                source="test",
                quantification_method="expert_bound",
                is_reducible=False,
            ),
        }
    )


def test_policy_artifact_builder_round_trip(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    candidate = _candidate()
    candidate_ref = persist_policy_candidate_schema(store, candidate)
    evaluation = _evaluation_vector(candidate)
    readiness = _readiness_contract()
    readiness_ref = persist_decision_readiness_contract(store, readiness)

    snapshot = ParetoRegistrySnapshot(
        loop_id="loop_policy",
        entries={
            candidate.candidate_hash(): ParetoRegistryEntry(
                candidate_hash=candidate.candidate_hash(),
                candidate_id=candidate.candidate_id,
                evaluation=evaluation,
                policy_family="core_family",
            )
        },
        frontiers={"global_feasible": [candidate.candidate_hash()]},
    )

    build_input = PolicyArtifactBuildInput(
        loop_id="loop_policy",
        run_id="run_policy",
        candidate=candidate,
        candidate_hash=candidate.candidate_hash(),
        candidate_ref=candidate_ref,
        evaluation_vector=evaluation,
        pareto_snapshot=snapshot,
        judge_verdict=JudgeVerdict(per_judge={}, composite_decision="promote"),
        readiness_contract=readiness,
        readiness_ref=readiness_ref,
        phase3_gate=_phase3_passed(store),
        policy_brief=_policy_brief(),
        translator_compliance=None,
        distributional_report=_distributional_report(),
        cross_graph_profile=_cross_graph_profile(),
        uncertainty_envelope=_uncertainty(),
        constraint_findings=["budget_driver"],
        mutation_hints=["Reduce allocation size or add cheaper fallback variant."],
    )
    build_input = build_input.model_copy(
        update={"translator_compliance": _translator_compliance(store, build_input)}
    )
    bundle_ref = PolicyArtifactBuilder().build(
        store,
        build_input,
        claim_owner=build_default_claim_ledger_owner(store=store),
    )
    changed_candidate = candidate.model_copy(
        update={"metadata": {**candidate.metadata, "semantic_change": "new source basis"}}
    )
    mismatched_source = build_input.model_copy(
        update={
            "candidate": changed_candidate,
            "candidate_hash": changed_candidate.candidate_hash(),
        }
    )
    with pytest.raises(ValueError, match="policy_output_candidate_binding_mismatch"):
        PolicyArtifactBuilder().build(
            store,
            mismatched_source,
            claim_owner=build_default_claim_ledger_owner(store=store),
        )

    bundle = load_policy_artifact_bundle(store, bundle_ref)
    dossier = load_champion_policy_dossier(store, bundle.champion_policy_dossier_ref)
    brief = load_policy_brief(store, bundle.policy_brief_ref)
    audit = load_replayable_audit_bundle(store, bundle.replayable_audit_bundle_ref)

    assert bundle.policy_brief_ref is not None
    uncertainty = load_uncertainty_report(store, bundle.uncertainty_report_ref)
    assert uncertainty.schema_version == "1.1"
    assert uncertainty.candidate_id == candidate.candidate_id
    assert uncertainty.source_envelope == build_input.uncertainty_envelope
    assert uncertainty.source_envelope is not None
    statistical = uncertainty.source_envelope.uncertainties[UncertaintyType.STATISTICAL]
    assert statistical.source == "test"
    assert statistical.quantification_method == "bootstrap"
    uncertainty_manifest = store.get_manifest(bundle.uncertainty_report_ref)
    assert any(
        edge.role == "candidate"
        and edge.artifact_id == candidate_ref.artifact_id
        and edge.manifest_profile_sha256 == candidate_ref.manifest_profile_sha256
        for edge in uncertainty_manifest.inputs
    )

    mismatched_payload = uncertainty.model_dump(mode="json", exclude_none=True)
    mismatched_payload["source_envelope"]["uncertainties"]["statistical"]["level"] = 0.9
    with pytest.raises(ValueError, match="uncertainty_report_projection_mismatch"):
        UncertaintyReport.model_validate(mismatched_payload)

    assert bundle.welfare_bundle_ref == bundle.phase3_gate.welfare_bundle_ref
    assert bundle.ambiguity_certificate_ref == bundle.phase3_gate.ambiguity_certificate_ref
    assert dossier.readiness_level == DecisionReadiness.RECOMMENDATION_READY.value
    assert "Low income" in brief.subgroup_harms
    assert audit.readiness_ref is not None
    assert "policy_brief_ref" in audit.artifact_refs


def test_policy_artifact_builder_refuses_forged_phase3_gate(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    candidate = _candidate()

    with pytest.raises(ValueError, match="Phase 3 certificate"):
        PolicyArtifactBuilder().build(
            store,
            PolicyArtifactBuildInput(
                loop_id="loop_policy",
                run_id="run_policy",
                candidate=candidate,
                candidate_hash=candidate.candidate_hash(),
                phase3_gate=Phase3CertificateStatus(gate_passed=True),
            ),
            claim_owner=build_default_claim_ledger_owner(store=store),
        )


def test_policy_artifact_builder_surfaces_degraded_evidence_channels(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    candidate = _candidate()
    candidate_ref = persist_policy_candidate_schema(store, candidate)
    evaluation = _evaluation_vector(candidate)
    readiness = _readiness_contract()
    readiness_ref = persist_decision_readiness_contract(store, readiness)

    snapshot = ParetoRegistrySnapshot(
        loop_id="loop_policy",
        entries={
            candidate.candidate_hash(): ParetoRegistryEntry(
                candidate_hash=candidate.candidate_hash(),
                candidate_id=candidate.candidate_id,
                evaluation=evaluation,
                policy_family="core_family",
            )
        },
        frontiers={"global_feasible": [candidate.candidate_hash()]},
    )

    build_input = PolicyArtifactBuildInput(
        loop_id="loop_policy",
        run_id="run_policy",
        candidate=candidate,
        candidate_hash=candidate.candidate_hash(),
        candidate_ref=candidate_ref,
        evaluation_vector=evaluation,
        pareto_snapshot=snapshot,
        judge_verdict=JudgeVerdict(per_judge={}, composite_decision="promote"),
        readiness_contract=readiness,
        readiness_ref=readiness_ref,
        phase3_gate=_phase3_passed(store),
        policy_brief=_policy_brief(),
        translator_compliance=None,
        distributional_report=_distributional_report(),
        cross_graph_profile=_degraded_cross_graph_profile(),
        uncertainty_envelope=_uncertainty(),
        constraint_findings=["budget_driver"],
        mutation_hints=["Reduce allocation size or add cheaper fallback variant."],
    )
    build_input = build_input.model_copy(
        update={"translator_compliance": _translator_compliance(store, build_input)}
    )
    bundle_ref = PolicyArtifactBuilder().build(
        store,
        build_input,
        claim_owner=build_default_claim_ledger_owner(store=store),
    )

    bundle = load_policy_artifact_bundle(store, bundle_ref)
    dossier = load_champion_policy_dossier(store, bundle.champion_policy_dossier_ref)

    caveats = dossier.transport_summary["caveats"]
    assert any("academic (missing_config)" in item for item in caveats)
    assert any("datasets (missing_path)" in item for item in caveats)


def test_registry_report_keeps_candidate_only_partial_coverage(tmp_path) -> None:
    from tests.unit.scientist.search.test_objective_availability import _runtime_vector

    store = FileSystemCAS(tmp_path / "cas")
    root = tmp_path / "registry"
    scope = TransferContext(task_family="policy", domain="fiscal", run_id="candidate-partial")
    registry = ParetoRegistry(root, source_store=store)
    basis = ParetoBasisScope(
        scope="declared",
        coordinate_ids=["policy_value", "employment"],
        basis_ref="test:comparative-policy-objectives",
    )
    candidate_hashes = {}
    candidate_refs = set()

    def record(candidate_id: str, values: dict[str, float]) -> None:
        subject = {"candidate_id": candidate_id}
        candidate_hash = policy_candidate_hash(subject)
        candidate_hashes[candidate_id] = candidate_hash
        vector, evidence = _runtime_vector(values=values)
        assert vector.frontier_objectives("global_feasible", evidence) == values
        vector = vector.model_copy(
            update={
                "candidate_id": candidate_id,
                "metadata": {**vector.metadata, "candidate_hash": candidate_hash},
            }
        )
        ref = store.put_json(
            subject,
            PutOptions(
                kind="test.pareto_subject",
                media_type="application/json",
                schema=SchemaInfo(name="test.ParetoSubject", version="1.0"),
            ),
            return_selected_profile=True,
        )
        candidate_refs.add(str(ref.artifact_id))
        registry.update(
            scope.run_id,
            candidate_hash=candidate_hash,
            candidate_ref=ref,
            seed_payload=subject,
            evaluation=vector,
            transfer_context=scope,
            objective_basis_by_view={"global_feasible": basis},
        )

    record("impact-a", {"policy_value": 2.0, "employment": 4.0})
    record("impact-b", {"policy_value": 2.0, "employment": 4.0})
    record("missing-employment", {"policy_value": 3.0})
    assert len(candidate_refs) == 3

    fresh_store = FileSystemCAS(tmp_path / "cas")
    fresh_registry = ParetoRegistry(root, source_store=fresh_store)
    snapshot_path = fresh_registry._snapshot_path(scope.run_id)
    persisted = fresh_registry._load_snapshot(snapshot_path)
    selected = _candidate()

    def reopen_report() -> PolicyFrontierReport:
        snapshot = fresh_registry.get_snapshot(scope.run_id, transfer_context=scope)
        report = PolicyArtifactBuilder()._build_frontier_report(
            PolicyArtifactBuildInput(
                loop_id=scope.run_id,
                run_id=scope.run_id,
                candidate=selected,
                candidate_hash=selected.candidate_hash(),
                pareto_snapshot=snapshot,
            )
        )
        report_ref = persist_policy_frontier_report(store, report)
        reopened = load_policy_frontier_report(fresh_store, report_ref)
        manifest = fresh_store.get_manifest(report_ref)
        assert manifest.artifact_schema is not None
        assert manifest.artifact_schema.version == reopened.schema_version == "3.1"
        return reopened

    reopened = reopen_report()
    projection = reopened.view_projections["global_feasible"]

    winners = {candidate_hashes["impact-a"], candidate_hashes["impact-b"]}
    omitted = candidate_hashes["missing-employment"]
    assert {item.candidate_hash for item in reopened.candidate_frontier} == winners
    assert not reopened.global_frontier
    assert projection.assessment.status == "no_usable_inputs"
    assert projection.ranked_frontier_hashes == ()
    assert fresh_registry.get_frontier(scope.run_id, transfer_context=scope) == []

    analysis = projection.candidate_assessment
    assert analysis is not None and analysis.coverage_status == "partial"
    assert analysis.basis_scope == basis
    assert (analysis.input_count, analysis.assessed_count) == (3, 2)
    assert analysis.unassessed_candidate_hashes == [omitted]
    employment_coordinate = json.dumps(
        {
            "direction": "maximize",
            "metric": "employment",
            "split": "holdout",
            "unit": None,
            "unit_state": "absent",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    expected_axis = (
        "pareto-coordinate.v1:" + hashlib.sha256(employment_coordinate.encode("utf-8")).hexdigest()
    )
    assert analysis.missing_coordinate_ids_by_candidate_hash == {omitted: [expected_axis]}
    assert not analysis.non_finite_coordinate_ids_by_candidate_hash
    assert persisted.candidate_assessments_by_view["global_feasible"] == analysis
    assert "global_feasible" not in reopened.candidate_hypervolume_by_view

    invalid = projection.model_dump(mode="python")
    invalid["candidate_assessment"]["unassessed_candidate_hashes"] = [candidate_hashes["impact-a"]]
    invalid["candidate_assessment"]["missing_coordinate_ids_by_candidate_hash"] = {
        candidate_hashes["impact-a"]: analysis.missing_coordinate_ids_by_candidate_hash[omitted],
    }
    with pytest.raises(ValidationError, match="candidate frontier contains an unassessed"):
        ParetoViewProjection.model_validate(invalid)

    # A later measured row covers the omitted axis and supplies the origin.
    # A fresh consumer reads the exact tied area without receiving any rank.
    record("missing-employment", {"policy_value": 0.0, "employment": 0.0})
    complete_report = reopen_report()
    indicator = complete_report.candidate_hypervolume_by_view["global_feasible"]
    assert indicator.algorithm == "rectangle_union_2d.v1"
    assert indicator.reference_source == "observed_minimum"
    assert indicator.coordinate_reference_point[expected_axis] == 0.0
    assert indicator.value == 8.0
    assert complete_report.metadata["hypervolume_by_view"] == {}
    assert not complete_report.global_frontier
    assert {item.candidate_hash for item in complete_report.candidate_frontier} == winners
    assert (
        fresh_registry._load_snapshot(snapshot_path).candidate_hypervolume_by_view[
            "global_feasible"
        ]
        == indicator
    )

    # Neither the legacy payload version nor a foreign manifest version can
    # rename modern candidate diagnostics into the old governed projection.
    legacy = complete_report.model_dump(mode="python")
    legacy["schema_version"] = "3.0"
    with pytest.raises(ValidationError, match="require a v3.1 frontier report"):
        PolicyFrontierReport.model_validate(legacy)
    mislabelled = store.put_json(
        complete_report,
        PutOptions(
            kind="scientist.policy_frontier_report",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scientist.policy_design.PolicyFrontierReport", version="3.0"
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="manifest schema mismatch"):
        load_policy_frontier_report(fresh_store, mislabelled)


def test_partial_pareto_view_is_not_promoted_to_global_frontier(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    candidate = _candidate()
    template = _evaluation_vector(candidate)
    runtime_invocation = {
        "evaluation_attempt_id": "partial-view-attempt-01",
        "requested_draw_count": 0,
        "requested_draw_source": "effective_estimation_config",
        "effective_estimation_config_sha256": "a" * 64,
    }

    def bind_runtime_source(evaluation: PolicyEvaluationVector) -> PolicyEvaluationVector:
        primary = {
            name: channel.model_copy(update={"expected_unit": "fixture-unit"})
            for name, channel in evaluation.primary.items()
        }
        selected = evaluation.model_copy(update={"primary": primary})
        source = {
            "objective_channels": {
                channel.name: channel.value for channel in selected.all_channels().values()
            },
            "metric_units": {
                f"channel:primary:{name}": channel.expected_unit
                for name, channel in selected.primary.items()
            },
            "feasible": selected.feasible,
            "blocking_reasons": selected.blocking_reasons,
            "bootstrap": runtime_invocation,
        }
        return selected.with_runtime_score_assessment(runtime_invocation).with_score_source_results(
            source
        )

    def entry(evaluation: PolicyEvaluationVector) -> ParetoRegistryEntry:
        subject = {"candidate_id": evaluation.candidate_id}
        candidate_hash = policy_candidate_hash(subject)
        return ParetoRegistryEntry(
            candidate_hash=candidate_hash,
            candidate_id=evaluation.candidate_id,
            identity_origin="payload",
            seed_payload=subject,
            evaluation=evaluation.model_copy(
                update={"metadata": {**evaluation.metadata, "candidate_hash": candidate_hash}}
            ),
        )

    selected_hash = candidate.candidate_hash()
    declared_basis = ParetoBasisScope(
        scope="declared",
        coordinate_ids=["policy_value", "employment"],
        basis_ref="test:b111.objective-basis.v1",
    )
    employment = ObjectiveChannelValue(
        name="employment",
        kind=ObjectiveKind.PRIMARY,
        value=0.9,
        direction=ObjectiveDirection.MAXIMIZE,
    )
    complete_evaluation = template.model_copy(
        update={
            "candidate_id": "complete",
            "primary": {**template.primary, "employment": employment},
        }
    )
    omitted_evaluation = template.model_copy(
        update={
            "candidate_id": "omitted",
            "primary": {"policy_value": template.primary["policy_value"]},
        }
    )
    complete_evaluation = bind_runtime_source(complete_evaluation)
    omitted_evaluation = bind_runtime_source(omitted_evaluation)
    nonfinite_evaluation = template.model_copy(
        update={
            "candidate_id": "nonfinite",
            "primary": {
                **template.primary,
                "employment": employment.model_copy(update={"value": math.inf}),
            },
        }
    )
    with pytest.raises(ValueError, match="Out of range float"):
        bind_runtime_source(nonfinite_evaluation)
    complete = entry(complete_evaluation)
    omitted = entry(omitted_evaluation)
    nonfinite = entry(nonfinite_evaluation)
    complete_hash, omitted_hash, nonfinite_hash = (
        complete.candidate_hash,
        omitted.candidate_hash,
        nonfinite.candidate_hash,
    )
    registry = ParetoRegistry(root=tmp_path / "registry")
    snapshot = registry._recompute(
        ParetoRegistrySnapshot(
            loop_id="b111-partial",
            entries={item.candidate_hash: item for item in (complete, omitted, nonfinite)},
            objective_basis_by_view={"global_feasible": declared_basis},
        )
    )
    registry_assessment = snapshot.candidate_assessments_by_view["global_feasible"]
    assert registry_assessment.status == "partial"
    assert (registry_assessment.input_count, registry_assessment.assessed_count) == (3, 1)
    missing = registry_assessment.missing_coordinate_ids_by_candidate_hash
    assert set(missing) == {omitted_hash, nonfinite_hash}
    assert len(missing[omitted_hash]) == 1
    # The invalid vector could not acquire a JSON source binding. Both
    # coordinates are unavailable, including the one with a finite raw value.
    assert len(missing[nonfinite_hash]) == 2
    assert set(missing[omitted_hash]) < set(missing[nonfinite_hash])
    assert registry_assessment.non_finite_coordinate_ids_by_candidate_hash == {}
    source = PolicyArtifactBuildInput(
        loop_id="b111-partial",
        run_id="b111-partial",
        candidate=candidate,
        candidate_hash=selected_hash,
        evaluation_vector=template,
        pareto_snapshot=snapshot,
    )
    builder = PolicyArtifactBuilder()

    report = builder._build_frontier_report(source)
    summary = builder._build_rejected_alternatives(source)

    assert report.global_frontier == []
    projection = report.view_projections["global_feasible"]
    assert projection.assessment.status == "no_usable_inputs"
    assert projection.candidate_assessment == registry_assessment
    assert not projection.ranked_frontier_hashes
    assert projection.candidate_frontier_hashes == (complete_hash,)
    assert set(projection.eligible_candidate_hashes) == {
        complete_hash,
        omitted_hash,
        nonfinite_hash,
    }
    assert {item.candidate_hash: item.disposition for item in summary.alternatives} == {
        complete_hash: "unassessed",
        omitted_hash: "unassessed",
        nonfinite_hash: "unassessed",
    }
    assert summary.view_projection.assessment == projection.assessment

    report_ref = persist_policy_frontier_report(store, report)
    summary_ref = persist_rejected_alternatives_summary(store, summary)
    replayed_report = load_policy_frontier_report(store, report_ref)
    replayed_summary = load_rejected_alternatives_summary(store, summary_ref)
    assert replayed_report.global_frontier == []
    assert [item.candidate_hash for item in replayed_report.candidate_frontier] == [complete_hash]
    assert replayed_report.view_projections["global_feasible"] == projection
    # The v3.0 rejection summary has no candidate diagnostics. Its governed
    # disposition must agree with the v3.1 report without elevating coverage.
    assert replayed_summary.view_projection.candidate_assessment is None
    assert replayed_summary.view_projection.assessment == projection.assessment
    assert {item.candidate_hash: item.disposition for item in replayed_summary.alternatives} == {
        complete_hash: "unassessed",
        omitted_hash: "unassessed",
        nonfinite_hash: "unassessed",
    }
    assert replayed_report.view_projections["global_feasible"].candidate_assessment == (
        registry_assessment
    )
    assert store.get_manifest(report_ref.artifact_id).artifact_schema.version == "3.1"
    assert store.get_manifest(summary_ref.artifact_id).artifact_schema.version == "3.0"

    finite_low = template.model_copy(
        update={
            "candidate_id": "finite_low",
            "primary": {
                "policy_value": template.primary["policy_value"].model_copy(update={"value": 0.5}),
                "employment": employment.model_copy(update={"value": 0.5}),
            },
        }
    )
    finite_low = bind_runtime_source(finite_low)
    low = entry(finite_low)
    finite_snapshot = registry._recompute(
        ParetoRegistrySnapshot(
            loop_id="b111-finite-control",
            entries={complete_hash: complete, low.candidate_hash: low},
            objective_basis_by_view={"global_feasible": declared_basis},
        )
    )
    finite_projection = finite_snapshot.project_view(ParetoView.GLOBAL_FEASIBLE)
    finite_report = builder._build_frontier_report(
        source.model_copy(
            update={
                "loop_id": "b111-finite-control",
                "pareto_snapshot": finite_snapshot,
            }
        )
    )
    assert finite_projection.candidate_assessment is not None
    assert finite_projection.candidate_assessment.status == "complete"
    assert finite_projection.candidate_frontier_hashes == (complete_hash,)
    assert finite_snapshot.candidate_hypervolume_by_view["global_feasible"].value == pytest.approx(
        0.28
    )
    assert [item.candidate_hash for item in finite_report.candidate_frontier] == [complete_hash]
    # Complete numerical coverage does not grant an execution witness.
    assert finite_projection.assessment.status == "no_usable_inputs"
    assert finite_projection.ranked_frontier_hashes == ()
    assert "global_feasible" not in finite_snapshot.hypervolume_by_view
    assert finite_report.global_frontier == []


def test_rejected_summary_rejects_partial_projection_that_drops_assessment_identity() -> None:
    finite_hash = "sha256:" + "a" * 64
    omitted_hash = "sha256:" + "b" * 64
    assessment = ParetoViewAssessment(
        status="partial",
        coverage_status="partial",
        basis_scope=ParetoBasisScope(
            scope="declared",
            coordinate_ids=["policy_value", "employment"],
            basis_ref="test:b111.objective-basis.v1",
        ),
        input_count=2,
        assessed_count=1,
        unassessed_candidate_hashes=[omitted_hash],
        missing_coordinate_ids_by_candidate_hash={omitted_hash: ["employment"]},
    )
    summary_payload = {
        "loop_id": "contradictory-partial-projection",
        "alternatives": [
            {
                "candidate_hash": omitted_hash,
                "candidate_id": "omitted",
                "reason": "candidate_only",
                "disposition": "candidate_only",
            }
        ],
        "view_projection": {
            "view": "global_feasible",
            "assessment": assessment.model_dump(mode="json"),
            "eligible_candidate_hashes": [finite_hash, omitted_hash],
            "candidate_frontier_hashes": [finite_hash],
            "ranked_frontier_hashes": [],
            "unassessed_candidate_hashes": [],
        },
    }

    with pytest.raises(ValidationError, match="unassessed candidate identities"):
        RejectedAlternativesSummary.model_validate(summary_payload)


def test_v3_frontier_requires_global_projection_and_source_denominator() -> None:
    """A v3 report cannot skip reconciliation while retaining the schema marker."""
    limited_projection = ParetoViewProjection(
        view="global_feasible",
        assessment=ParetoViewAssessment(
            status="basis_limited",
            coverage_status="no_usable_inputs",
            basis_scope=ParetoBasisScope(scope="not_established"),
            input_count=0,
            assessed_count=0,
        ),
        eligible_candidate_hashes=(),
    )

    with pytest.raises(ValidationError, match="global_feasible"):
        PolicyFrontierReport(loop_id="unbound-v3")
    with pytest.raises(ValidationError, match="source feasible denominator"):
        PolicyFrontierReport(
            loop_id="missing-source-denominator",
            view_projections={"global_feasible": limited_projection},
        )
    with pytest.raises(ValidationError, match="view projection"):
        RejectedAlternativesSummary(loop_id="unbound-summary-v3")
    with pytest.raises(ValidationError, match="view membership"):
        PolicyFrontierReport(
            loop_id="stale-membership-v3",
            source_feasible_candidate_hashes=(),
            view_membership={"global_feasible": ["stale-rank"]},
            view_projections={"global_feasible": limited_projection},
        )

    foreign_projection = ParetoViewProjection(
        view="low_risk",
        assessment=ParetoViewAssessment(
            status="basis_limited",
            coverage_status="no_usable_inputs",
            basis_scope=ParetoBasisScope(scope="not_established"),
            input_count=1,
            assessed_count=0,
            unassessed_candidate_hashes=["foreign-candidate"],
        ),
        eligible_candidate_hashes=("foreign-candidate",),
        unassessed_candidate_hashes=("foreign-candidate",),
    )
    with pytest.raises(ValidationError, match="source feasible denominator"):
        PolicyFrontierReport(
            loop_id="foreign-view-v3",
            source_feasible_candidate_hashes=(),
            view_membership={"global_feasible": [], "low_risk": []},
            view_projections={
                "global_feasible": limited_projection,
                "low_risk": foreign_projection,
            },
        )

    complete = PolicyFrontierReport(
        loop_id="bounded-v3",
        source_feasible_candidate_hashes=(),
        view_membership={"global_feasible": []},
        view_projections={"global_feasible": limited_projection},
    )
    assert complete.view_projections["global_feasible"].eligible_candidate_hashes == ()
    assert (
        RejectedAlternativesSummary(
            loop_id="bounded-summary-v3", view_projection=limited_projection
        ).view_projection
        == limited_projection
    )
    assert PolicyFrontierReport(schema_version="1.0", loop_id="historical-v1")
    assert RejectedAlternativesSummary(schema_version="1.0", loop_id="historical-v1")


def test_unissued_v2_frontier_and_summary_are_rejected() -> None:
    # The integrated producer advances directly from the standing v1 format to
    # v3. A draft v2 projection lacked the eligible-identity denominator.
    for model_cls in (PolicyFrontierReport, RejectedAlternativesSummary):
        with pytest.raises(ValidationError):
            model_cls.model_validate({"schema_version": "2.0", "loop_id": "unissued-v2"})


def test_v3_rejected_summary_cannot_call_unassessed_candidate_dominated() -> None:
    projection = ParetoViewProjection(
        view="global_feasible",
        assessment=ParetoViewAssessment(
            status="basis_limited",
            coverage_status="no_usable_inputs",
            basis_scope=ParetoBasisScope(scope="not_established"),
            input_count=1,
            assessed_count=0,
            unassessed_candidate_hashes=["candidate-1"],
        ),
        eligible_candidate_hashes=("candidate-1",),
        unassessed_candidate_hashes=("candidate-1",),
    )
    payload = {
        "loop_id": "limited-summary",
        "view_projection": projection.model_dump(mode="python"),
        "alternatives": [
            {"candidate_hash": "candidate-1", "reason": "dominated", "disposition": "dominated"}
        ],
    }

    with pytest.raises(ValidationError, match="dominated.*complete"):
        RejectedAlternativesSummary.model_validate(payload)

    payload["alternatives"][0].update(reason="unassessed", disposition="unassessed")
    result = RejectedAlternativesSummary.model_validate(payload)
    assert result.alternatives[0].disposition == "unassessed"


def test_policy_frontier_report_v1_serialization_is_byte_exact(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    report = PolicyFrontierReport(
        schema_version="1.0",
        loop_id="legacy-v1",
        generated_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
    )
    expected = (
        b'{"artifact_functions":["cross_run_learning","routing"],'
        b'"generated_at":{"_type":"datetime","iso_utc":"2026-01-02T03:04:05Z"},'
        b'"global_frontier":[],"loop_id":"legacy-v1","metadata":{},'
        b'"schema_version":"1.0","view_membership":{}}'
    )

    historical_payload = report.historical_v1_payload()
    ref = persist_policy_frontier_report(store, report)

    assert to_canonical_bytes(historical_payload, CanonSpec(forbid_floats=False)) == expected
    assert store.get_bytes(ref.artifact_id) == expected
    replayed = load_policy_frontier_report(store, ref)
    assert replayed.schema_version == "1.0"
    assert (
        to_canonical_bytes(replayed.historical_v1_payload(), CanonSpec(forbid_floats=False))
        == expected
    )
    manifest = store.get_manifest(ref.artifact_id)
    assert manifest.artifact_schema == SchemaInfo(
        name="polisyos.scientist.policy_design.PolicyFrontierReport",
        version="1.0",
    )


def test_rejected_alternatives_v1_serialization_is_byte_exact(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    summary = RejectedAlternativesSummary(schema_version="1.0", loop_id="legacy-v1")
    expected = (
        b'{"alternatives":[],"artifact_functions":["cross_run_learning"],'
        b'"dominant_rejection_reasons":[],"loop_id":"legacy-v1","schema_version":"1.0"}'
    )

    historical_payload = summary.historical_v1_payload()
    ref = persist_rejected_alternatives_summary(store, summary)

    assert to_canonical_bytes(historical_payload, CanonSpec(forbid_floats=False)) == expected
    assert store.get_bytes(ref.artifact_id) == expected
    replayed = load_rejected_alternatives_summary(store, ref)
    assert replayed.schema_version == "1.0"
    assert (
        to_canonical_bytes(replayed.historical_v1_payload(), CanonSpec(forbid_floats=False))
        == expected
    )
    manifest = store.get_manifest(ref.artifact_id)
    assert manifest.artifact_schema == SchemaInfo(
        name="polisyos.scientist.policy_design.RejectedAlternativesSummary",
        version="1.0",
    )
