from __future__ import annotations

from types import SimpleNamespace

import pytest

from polisyos.scientist.methods.search.readiness import (
    DecisionReadiness,
    DecisionReadinessContract,
)
from polisyos.scientist.policy_design.output import (
    ChampionPolicyDossier,
    ConstraintSatisfactionEntry,
    ConstraintSatisfactionReport,
    PolicyArtifactBuilder,
    PolicyBrief,
    SubgroupImpactEntry,
    SubgroupImpactReport,
    UncertaintyReport,
)
from polisyos.scientist.policy_design.translator import TranslatorCompliancePass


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
