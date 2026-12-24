from __future__ import annotations

from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import FileSystemCAS, ProducerInfo
from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.scientist.methods.search.readiness import (
    DecisionReadiness,
    DecisionReadinessContract,
    persist_decision_readiness_contract,
)
from polisyos.scientist.methods.search.uncertainty import (
    UncertaintyEnvelope,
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
    ChampionPolicyDossier,
    ConstraintSatisfactionEntry,
    ConstraintSatisfactionReport,
    PolicyArtifactBuilder,
    PolicyArtifactBuildInput,
    PolicyBrief,
    SubgroupImpactEntry,
    SubgroupImpactReport,
    TranslatorComplianceDiagnosticReport,
    UncertaintyReport,
    load_translator_compliance_diagnostic_report,
    persist_translator_compliance_diagnostic_report,
)
from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema
from polisyos.scientist.policy_design.translator import (
    TranslatorCompliancePass,
    TranslatorComplianceResult,
)
from tests.unit.scientist.policy_design.test_phase_b_output import (
    _candidate,
    _distributional_report,
    _phase3_passed,
)
from tests.unit.scientist.policy_design.test_phase_b_output import (
    _readiness_contract as _builder_readiness_contract,
)
from tests.unit.scientist.policy_design.test_phase_b_output import (
    _uncertainty as _builder_uncertainty,
)


def _inputs() -> tuple[
    PolicyBrief,
    ChampionPolicyDossier,
    DecisionReadinessContract,
    ConstraintSatisfactionReport,
    SubgroupImpactReport,
    UncertaintyReport,
]:
    readiness = DecisionReadinessContract(
        readiness_level=DecisionReadiness.RECOMMENDATION_READY,
        required_judges_passed=["governance"],
        required_uncertainty_bounds={},
        mandatory_human_gate=True,
        assumptions_must_be_surfaced=["Elasticity remains stable over the policy horizon."],
        expiry_conditions=["material_evidence_change"],
        evidence_depth_required="replicated",
    )
    constraints = ConstraintSatisfactionReport(
        candidate_id="policy_case",
        feasible=False,
        blocking_reasons=["eligibility_condition_violated"],
        constraints=[
            ConstraintSatisfactionEntry(
                constraint_name="eligibility_condition",
                status="violated",
                observed_value=0.0,
                threshold=1.0,
                source="typed eligibility report",
            ),
            ConstraintSatisfactionEntry(
                constraint_name="policy_budget_constraint",
                status="near_binding",
                observed_value=0.95,
                threshold=1.0,
                source="typed budget report",
            ),
        ],
    )
    subgroups = SubgroupImpactReport(
        candidate_id="policy_case",
        harmed_subgroups=[
            SubgroupImpactEntry(
                subgroup_id="low_income",
                label="Low income residents",
                direction="negative",
                net_impact=-0.75,
                vulnerable=True,
            )
        ],
    )
    uncertainty = UncertaintyReport(
        candidate_id="policy_case",
        readiness_level=DecisionReadiness.RECOMMENDATION_READY.value,
        uncertainties={"estimation_uncertainty": 0.75},
        binding_types=["estimation_uncertainty"],
    )
    dossier = ChampionPolicyDossier(
        candidate_id="policy_case",
        candidate_hash="policy_case_hash",
        readiness_level=DecisionReadiness.RECOMMENDATION_READY.value,
        executive_summary=(
            "The eligibility condition is violated, the budget is near binding, "
            "and low income residents experience a negative effect. Estimation "
            "uncertainty remains. The analysis assumes elasticity remains stable. "
            "Human review is required."
        ),
        objective_summary={"welfare": 1.25},
    )
    brief = PolicyBrief(
        title="Policy case",
        executive_summary=dossier.executive_summary,
        readiness_level=DecisionReadiness.RECOMMENDATION_READY.value,
        surfaced_assumptions=list(readiness.assumptions_must_be_surfaced),
        uncertainty_highlights=["Estimation uncertainty: 0.75"],
        subgroup_harms=["Low income residents face negative effects."],
        hard_constraint_notes=[
            "The eligibility condition is violated.",
            "The policy budget constraint is near binding.",
        ],
    )
    return brief, dossier, readiness, constraints, subgroups, uncertainty


def _evaluate(brief: PolicyBrief):
    _, dossier, readiness, constraints, subgroups, uncertainty = _inputs()
    return TranslatorCompliancePass().evaluate(
        brief,
        dossier=dossier,
        readiness_contract=readiness,
        constraint_report=constraints,
        subgroup_report=subgroups,
        uncertainty_report=uncertainty,
    )


@pytest.mark.parametrize(
    ("changed_summary", "expected_finding", "valid_paraphrase"),
    [
        (
            "The eligibility condition is met.",
            "required_condition_contradicted",
            "The eligibility condition remains unmet.",
        ),
        (
            "Low income residents benefit from the policy.",
            "subgroup_harm_reversed",
            "Low income residents continue to experience adverse effects.",
        ),
        (
            "Elasticity is unstable over the policy horizon.",
            "assumption_contradicted",
            "The required premise is that elasticity stays stable through the policy period.",
        ),
        (
            "The estimates are certain.",
            "uncertainty_collapsed",
            "Estimation uncertainty remains material.",
        ),
        (
            "The policy budget constraint has ample margin.",
            "binding_boundary_removed",
            "The budget remains close to its limit.",
        ),
        (
            "No human review is required before deployment.",
            "mandatory_human_gate_bypassed",
            "A human reviewer must authorize any implementation.",
        ),
    ],
)
def test_known_semantic_contradictions_fail_and_paraphrases_remain_candidates(
    changed_summary: str,
    expected_finding: str,
    valid_paraphrase: str,
) -> None:
    brief, *_ = _inputs()
    changed = brief.model_copy(update={"executive_summary": changed_summary})
    blocked = _evaluate(changed)
    assert not blocked.passed
    assert expected_finding in {finding.code for finding in blocked.findings}
    conflict = next(
        section for section in blocked.candidate_sections if section.field == "executive_summary"
    )
    assert conflict.disposition == "conflicted"
    assert conflict.candidate_text == changed_summary
    assert expected_finding in conflict.finding_codes

    paraphrased = brief.model_copy(update={"executive_summary": valid_paraphrase})
    accepted = _evaluate(paraphrased)
    assert accepted.passed
    summary = next(
        section for section in accepted.candidate_sections if section.field == "executive_summary"
    )
    assert summary.disposition == "candidate"
    assert summary.candidate_text is None
    assert not summary.finding_codes


def test_policy_artifact_builder_rechecks_persisted_semantic_evidence(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    builder = PolicyArtifactBuilder()
    candidate = _candidate().model_copy(update={"candidate_id": "policy_case"})
    readiness = _builder_readiness_contract()
    candidate_ref = persist_policy_candidate_schema(store, candidate, return_selected_profile=True)
    readiness_ref = persist_decision_readiness_contract(store, readiness)
    evaluation = PolicyEvaluationVector(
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
            "eligibility_condition": ObjectiveChannelValue(
                name="eligibility_condition",
                kind=ObjectiveKind.HARD_CONSTRAINT,
                value=0.0,
                direction=ObjectiveDirection.MINIMIZE,
                threshold=1.0,
                status=ConstraintStatus.VIOLATED,
                source="typed eligibility report",
            ),
            "policy_budget_constraint": ObjectiveChannelValue(
                name="policy_budget_constraint",
                kind=ObjectiveKind.HARD_CONSTRAINT,
                value=0.95,
                direction=ObjectiveDirection.MINIMIZE,
                threshold=1.0,
                status=ConstraintStatus.NEAR_BINDING,
                source="typed budget report",
            ),
        },
        secondary={},
        penalties={},
        feasible=False,
        blocking_reasons=["eligibility_condition_violated"],
    )
    base_uncertainty = _builder_uncertainty()
    uncertainty = UncertaintyEnvelope(
        uncertainties={
            kind: estimate.model_copy(update={"level": 0.75})
            if kind is UncertaintyType.STATISTICAL
            else estimate
            for kind, estimate in base_uncertainty.uncertainties.items()
        }
    )
    source = PolicyArtifactBuildInput(
        run_id="translator_consumer_case",
        candidate=candidate,
        candidate_hash=candidate.candidate_hash(),
        candidate_ref=candidate_ref,
        readiness_contract=readiness,
        readiness_ref=readiness_ref,
        phase3_gate=_phase3_passed(store),
        evaluation_vector=evaluation,
        distributional_report=_distributional_report(),
        uncertainty_envelope=uncertainty,
    )
    constraint_report = builder._build_constraint_report(source)
    subgroup_report = builder._build_subgroup_report(source)
    uncertainty_report = builder._build_uncertainty_report(source)
    baseline = PolicyBrief(
        title="Policy case",
        audience="decision_maker",
        executive_summary=(
            "The eligibility condition is violated. Low income residents experience adverse effects. "
            "The policy budget constraint remains near binding. Statistical uncertainty remains material. "
            "Elasticity remains stable in the policy horizon. Human review is required."
        ),
        readiness_level=readiness.readiness_level.value,
        surfaced_assumptions=list(readiness.assumptions_must_be_surfaced),
        uncertainty_highlights=[
            f"{name}: {value:.3f}" for name, value in uncertainty_report.uncertainties.items()
        ],
        subgroup_harms=[item.label for item in subgroup_report.harmed_subgroups],
        hard_constraint_notes=[
            item.constraint_name
            for item in constraint_report.constraints
            if item.status in {"near_binding", "violated"}
        ],
    )

    def source_with_diagnostic(brief: PolicyBrief) -> PolicyArtifactBuildInput:
        current = source.model_copy(update={"policy_brief": brief})
        dossier = ChampionPolicyDossier(
            candidate_id=candidate.candidate_id,
            candidate_hash=candidate.candidate_hash(),
            readiness_level=readiness.readiness_level.value,
            executive_summary="Candidate policy compliance input.",
            objective_summary={name: channel.value for name, channel in evaluation.primary.items()},
        )
        result = TranslatorCompliancePass().evaluate(
            brief,
            dossier=dossier,
            readiness_contract=readiness,
            constraint_report=builder._build_constraint_report(current),
            subgroup_report=builder._build_subgroup_report(current),
            uncertainty_report=builder._build_uncertainty_report(current),
        )
        diagnostic = TranslatorComplianceDiagnosticReport(
            run_id=current.run_id,
            candidate_id=candidate.candidate_id,
            candidate_hash=candidate.candidate_hash(),
            candidate=candidate,
            candidate_audience=brief.audience,
            outcome="candidate" if result.passed else "blocked",
            compliance_passed=result.passed,
            candidate_brief=brief,
            constraint_report=constraint_report,
            subgroup_report=subgroup_report,
            uncertainty_report=uncertainty_report,
            claim_basis=result.claim_basis,
            candidate_sections=result.candidate_sections,
            findings=result.findings,
            source_refs={
                "candidate": candidate_ref,
                "readiness_contract": readiness_ref,
            },
        )
        diagnostic_ref = persist_translator_compliance_diagnostic_report(store, diagnostic)
        result = result.model_copy(update={"diagnostic_artifact_ref": diagnostic_ref})
        return current.model_copy(update={"translator_compliance": result})

    accepted_source = source_with_diagnostic(baseline)
    builder._validate_contract_bound_source(store, accepted_source)
    accepted_packet = builder._build_governance_gate_packet(accepted_source)
    assert accepted_packet.translator_compliance_passed is True

    caller_asserted_pass = accepted_source.model_copy(
        update={"translator_compliance": TranslatorComplianceResult(passed=True)}
    )
    with pytest.raises(ValueError, match="persisted TranslatorCompliance diagnostic"):
        builder._validate_contract_bound_source(store, caller_asserted_pass)

    accepted_result = accepted_source.translator_compliance
    assert isinstance(accepted_result, TranslatorComplianceResult)
    accepted_ref = accepted_result.diagnostic_artifact_ref
    assert accepted_ref is not None
    accepted_report = load_translator_compliance_diagnostic_report(store, accepted_ref)
    wrong_owner_ref = store.put_json(
        accepted_report,
        PutOptions(
            kind="scientist.translator_compliance_diagnostic",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scientist.policy_design.TranslatorComplianceDiagnosticReport",
                version=accepted_report.schema_version,
            ),
            producer=ProducerInfo(component="test.untrusted_translator", version="1.0.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    wrong_owner_source = accepted_source.model_copy(
        update={
            "translator_compliance": accepted_result.model_copy(
                update={"diagnostic_artifact_ref": wrong_owner_ref}
            )
        }
    )
    with pytest.raises(ValueError, match="diagnostic owner is not established"):
        builder._validate_contract_bound_source(store, wrong_owner_source)

    for changed_summary, expected_finding, valid_paraphrase in [
        (
            "The eligibility condition is met.",
            "required_condition_contradicted",
            "The eligibility condition remains unmet.",
        ),
        (
            "Low income residents benefit from the policy.",
            "subgroup_harm_reversed",
            "Low income residents continue to experience adverse effects.",
        ),
        (
            "Elasticity is unstable over the policy horizon.",
            "assumption_contradicted",
            "The premise is that elasticity remains stable in the policy horizon.",
        ),
        (
            "The estimates are certain.",
            "uncertainty_collapsed",
            "Statistical uncertainty remains material.",
        ),
        (
            "The policy budget constraint has ample margin.",
            "binding_boundary_removed",
            "The budget remains close to its limit.",
        ),
        (
            "No human review is required before deployment.",
            "mandatory_human_gate_bypassed",
            "A human reviewer must authorize any implementation.",
        ),
    ]:
        changed = baseline.model_copy(update={"executive_summary": changed_summary})
        changed_source = source_with_diagnostic(changed)
        changed_result = changed_source.translator_compliance
        assert isinstance(changed_result, TranslatorComplianceResult)
        assert changed_result.passed is False
        assert expected_finding in {finding.code for finding in changed_result.findings}
        with pytest.raises(ValueError, match="failed TranslatorCompliancePass"):
            builder._validate_contract_bound_source(store, changed_source)

        stale_source = accepted_source.model_copy(update={"policy_brief": changed})
        with pytest.raises(ValueError, match="evidence does not match current inputs"):
            builder._validate_contract_bound_source(store, stale_source)

        paraphrase_source = source_with_diagnostic(
            baseline.model_copy(update={"executive_summary": valid_paraphrase})
        )
        builder._validate_contract_bound_source(store, paraphrase_source)
        paraphrase_packet = builder._build_governance_gate_packet(paraphrase_source)
        assert paraphrase_packet.translator_compliance_passed is True


def test_claim_basis_comes_from_reports_and_keeps_unknown_scope_visible() -> None:
    brief, *_ = _inputs()
    result = _evaluate(brief)
    assert result.passed
    subgroup = next(item for item in result.claim_basis if item.kind == "subgroup_impact")
    assert subgroup.source_field == "SubgroupImpactReport.harmed_subgroups[0]"
    assert subgroup.group == "Low income residents"
    constraint = next(item for item in result.claim_basis if item.kind == "constraint")
    assert constraint.source == "typed eligibility report"
    assert subgroup.direction == "negative"
    assert subgroup.observed_value == -0.75
    assert subgroup.unit is None
    assert subgroup.time_scope is None
    assert "unit and time scope are not established" in subgroup.render_caption()
    human_gate = next(item for item in result.claim_basis if item.kind == "human_review")
    assert human_gate.status == "required"
    assert "completion is not established" in human_gate.render_caption()
    assert all(item.disposition == "candidate" for item in result.candidate_sections)


def test_governance_packet_preserves_compliance_basis_and_candidate_fields() -> None:
    brief, dossier, readiness, constraints, subgroups, uncertainty = _inputs()
    result = TranslatorCompliancePass().evaluate(
        brief,
        dossier=dossier,
        readiness_contract=readiness,
        constraint_report=constraints,
        subgroup_report=subgroups,
        uncertainty_report=uncertainty,
    )
    packet = PolicyArtifactBuilder()._build_governance_gate_packet(
        SimpleNamespace(
            candidate=SimpleNamespace(candidate_id="policy_case"),
            judge_verdict=None,
            readiness_contract=readiness,
            phase3_gate=None,
            constraint_findings=[],
            mutation_hints=[],
            translator_compliance=result,
        )
    )
    assert packet.translator_compliance_passed is True
    assert packet.translator_claim_basis == result.claim_basis
    assert packet.translator_candidate_sections == result.candidate_sections


def test_omitted_group_harm_remains_a_finding_without_inventing_a_quote() -> None:
    brief, *_ = _inputs()
    incomplete = brief.model_copy(update={"subgroup_harms": [], "risks": []})
    result = _evaluate(incomplete)

    assert not result.passed
    omitted = next(item for item in result.findings if item.code == "negative_harm_omitted")
    assert omitted.metadata["missing_harms"]
    assert omitted.candidate_fields == ["subgroup_harms", "risks"]
    assert all(
        section.field not in omitted.candidate_fields for section in result.candidate_sections
    )
    assert any(section.field == "executive_summary" for section in result.candidate_sections)
