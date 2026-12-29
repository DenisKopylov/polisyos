from __future__ import annotations

import pytest

from polisyos.core.artifacts import ArtifactRef, PutOptions, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import CanonSpec
from polisyos.scholar.search.models import SourceMetadata
from polisyos.scientist.evidence.claims import read_source_quality_report_claims
from polisyos.scientist.evidence.claims.models import (
    ClaimPublishability,
    ClaimSupportStatus,
    ClaimType,
)
from polisyos.scientist.evidence.claims.projections import (
    has_decision_bearing_content,
    project_causal_effect_claims,
    project_causal_validity_bundle_claims,
    project_decision_packet_claims,
    project_frontier_runtime_claims,
    project_governance_report_claims,
    project_policy_artifact_bundle_claims,
    project_source_quality_report_claims,
)
from polisyos.scientist.evidence.claims.validators import (
    legacy_claim_ledger_status,
    validate_naked_decision_claims,
    validate_state_claim_projection,
)
from polisyos.scientist.evidence.source_quality import build_source_quality_report
from polisyos.scientist.methods.search.readiness import DecisionReadiness


def _ref(suffix: str = "1", *, kind: str = "scientist.evidence") -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + suffix * 64,
        kind=kind,
        media_type="application/json",
    )


def test_decision_packet_projection_creates_claims_ref_ready_ledger() -> None:
    payload = {
        "policy_summary": "Policy with 1 intervention(s)",
        "governance": {"verdict": "approve", "issues": []},
        "causal": {
            "status": "success",
            "estimand": "ATE(treatment -> outcome)",
            "point_estimate": 0.2,
            "refutation_robust": True,
            "decision_readiness_level": "analyst_advisory",
        },
    }

    ledger = project_decision_packet_claims(
        payload,
        run_id="run_packet",
        source_artifact_refs=[_ref(kind="scientist.causal_effect_report")],
    )

    assert has_decision_bearing_content(payload)
    assert {claim.claim_type for claim in ledger.claims} >= {
        ClaimType.CAUSAL,
        ClaimType.IMPLEMENTATION,
    }
    assert all(claim.evidence_refs for claim in ledger.claims)


def test_policy_bundle_projection_tracks_candidate_and_phase_gate() -> None:
    ledger = project_policy_artifact_bundle_claims(
        {
            "candidate_id": "candidate_1",
            "phase3_gate": {"gate_passed": False},
            "decision_readiness_contract_ref": _ref("2").model_dump(mode="json"),
        },
        run_id="run_policy",
        source_artifact_refs=[_ref("1")],
        readiness_level=DecisionReadiness.ANALYST_ADVISORY,
    )

    assert len(ledger.claims) == 3
    phase3_claim = next(claim for claim in ledger.claims if "Phase 3 gate" in claim.text)
    assert phase3_claim.support_status is ClaimSupportStatus.SUPPORTED
    assert phase3_claim.counterevidence_refs == []


def test_causal_effect_projection_marks_failed_refutations_as_review_required() -> None:
    ledger = project_causal_effect_claims(
        {
            "status": "success",
            "estimand": "ATE",
            "point_estimate": 1.0,
            "refutation_results": [{"passed": False}],
        },
        run_id="run_causal",
        source_artifact_refs=[_ref("1")],
        readiness_level=DecisionReadiness.ANALYST_ADVISORY,
    )

    assert ledger.claims[0].claim_type is ClaimType.CAUSAL
    assert ledger.claims[0].support_status is ClaimSupportStatus.WEAKLY_SUPPORTED
    assert ledger.claims[0].counterevidence_refs == []
    assert (
        ledger.claims[0].metadata["support_status_reason"]
        == "current_refutation_evidence_not_established"
    )
    assert ledger.claims[0].publishability is ClaimPublishability.REVIEW_REQUIRED


def test_governance_projection_tracks_verdict_and_issue_claims() -> None:
    ledger = project_governance_report_claims(
        {
            "verdict": "human_gate",
            "issues": [{"message": "Legal basis requires expert review."}],
        },
        run_id="run_governance",
        source_artifact_refs=[_ref("1")],
    )

    assert {claim.claim_type for claim in ledger.claims} >= {
        ClaimType.IMPLEMENTATION,
        ClaimType.LEGAL,
    }
    assert all(claim.support_status is ClaimSupportStatus.SUPPORTED for claim in ledger.claims)
    assert all(claim.counterevidence_refs == [] for claim in ledger.claims)


def test_causal_validity_report_is_positive_evidence_of_its_failed_checks() -> None:
    ledger = project_causal_validity_bundle_claims(
        {"checks": {"transportability": {"status": "failed"}}},
        run_id="run_validity",
        source_artifact_refs=[_ref("1")],
        readiness_level=DecisionReadiness.ANALYST_ADVISORY,
    )

    assert ledger.claims[0].claim_type is ClaimType.CAUSAL
    assert ledger.claims[0].counterevidence_refs == []
    assert ledger.claims[0].support_status is ClaimSupportStatus.SUPPORTED
    assert ledger.metadata["failed_checks"] == ["transportability"]


def test_frontier_runtime_projection_tracks_capability_status_claims() -> None:
    ledger = project_frontier_runtime_claims(
        {"capabilities": [{"capability_id": "deep_research", "status": "gated"}]},
        run_id="run_frontier",
        source_artifact_refs=[_ref("1")],
    )

    assert len(ledger.claims) == 1
    assert ledger.claims[0].claim_type is ClaimType.SOURCE_QUALITY
    assert ledger.claims[0].normalized_subject == "deep_research"


def test_source_quality_projection_preserves_factors_and_unassessed_population_fit(
    tmp_path,
) -> None:
    report = build_source_quality_report(
        sources=[
            SourceMetadata(
                source_id="source.projection-example",
                url="https://publisher.example/report",
                domain="publisher.example",
                source_type="web",
                page_age_days=60,
            )
        ],
        claim_families=["empirical", "forecast"],
    )
    store = FileSystemCAS(tmp_path / "quality")
    report_ref = store.put_json(
        report,
        PutOptions(
            kind="scientist.source_quality_report",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.SourceQualityReport", version="3.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    reader = FileSystemCAS.open_existing_read_only(tmp_path / "quality")
    ledger = read_source_quality_report_claims(reader, report_ref, run_id="run_source_quality")
    with pytest.raises(ValueError, match="source_quality_selected_report_required"):
        read_source_quality_report_claims(
            reader,
            report_ref.model_copy(update={"manifest_profile_sha256": None}),
            run_id="run_source_quality",
        )

    assert len(ledger.claims) == 3
    assert all(claim.claim_type is ClaimType.SOURCE_QUALITY for claim in ledger.claims)
    assert all(claim.publishability is ClaimPublishability.DRAFT for claim in ledger.claims)
    assert all(report_ref in claim.evidence_refs for claim in ledger.claims)
    family_claims = [
        claim for claim in ledger.claims if claim.normalized_subject == "source.projection-example"
    ]
    assert len(family_claims) == 2
    assert any("empirical" in claim.text and "authority" in claim.text for claim in family_claims)
    assert any("forecast" in claim.text and "stale" in claim.text for claim in family_claims)
    [scope_claim] = [
        claim for claim in ledger.claims if claim.normalized_subject == "source_quality_report"
    ]
    assert "advisory" in scope_claim.text
    assert "not_established" in scope_claim.text
    assert ledger.metadata["target_population_fit_status"] == "not_established"


def test_source_quality_readiness_and_family_removal_cannot_elevate_a_source() -> None:
    report = build_source_quality_report(
        sources=[
            SourceMetadata(
                source_id="quality-01",
                url="https://publisher.example/first",
                domain="publisher.example",
                source_type="web",
                page_age_days=10,
            )
        ],
        claim_families=["empirical", "forecast"],
    )
    ledger = project_source_quality_report_claims(
        report,
        run_id="quality-01",
        readiness_level=DecisionReadiness.ANALYST_ADVISORY,
        source_artifact_refs=[_ref("a", kind="scientist.source_quality_report")],
    )
    assert all(item.publishability is ClaimPublishability.DRAFT for item in ledger.claims)
    assert all(item.support_status is ClaimSupportStatus.NOT_EVALUABLE for item in ledger.claims)
    report["summary"]["target_population_fit_status"] = "verified"
    with pytest.raises(ValueError, match="source_quality_population_basis_missing"):
        project_source_quality_report_claims(report, run_id="quality-01")
    report["summary"]["target_population_fit_status"] = "not_established"
    report["claim_family_assessments"]["forecast"].clear()
    report["summary"]["source_claim_family_assessment_count"] = 1
    with pytest.raises(ValueError, match="source_quality_family_coverage_mismatch"):
        project_source_quality_report_claims(report, run_id="quality-01")


def test_naked_decision_claim_validator_blocks_selected_workflow_when_flag_enabled() -> None:
    result = validate_naked_decision_claims(
        {"policy_answer": {"executive_summary": "Adopt the policy."}},
        claims_ref=None,
        workflow_id="scientist_policy_design",
        fail_on_naked_claims=True,
    )

    assert result.passed is False
    assert result.status == "blocked"
    assert result.claim_ledger_status == "legacy_missing"
    assert legacy_claim_ledger_status(None) == "legacy_missing"


def test_state_claim_projection_validator_blocks_decision_artifact_without_claims_ref() -> None:
    result = validate_state_claim_projection(
        workflow_id="scientist_policy_design",
        artifacts_index={"policy_output_bundle_ref": _ref("1")},
        fail_on_naked_claims=True,
    )

    assert result.passed is False
    assert result.violations == ["missing_claims_ref_for_decision_bearing_state"]


def test_refutation_evidence_has_the_same_meaning_in_both_claim_ledgers() -> None:
    from polisyos.ir.analytics.causal import CausalMethod, RefutationTestType

    base = {
        "status": "success",
        "method": CausalMethod.DOWHY_BACKDOOR.value,
        "estimand": "ATE",
        "point_estimate": 1.0,
        "refutation_robust": True,
    }
    current = []
    for kind in sorted(RefutationTestType.required_for_dowhy(), key=lambda item: item.value):
        target = 0.0 if kind is RefutationTestType.PLACEBO_TREATMENT else 1.0
        current.append(
            {
                "test_type": kind.value,
                "original_estimate": 1.0,
                "passed": True,
                "effect_ratio": target,
                "refuted_estimate": target,
                "p_value": 0.5,
                "details": {
                    "rule": "refuter_target.v2",
                    "reference_effect": target,
                    "effect_tolerance": 0.2,
                    "p_value_threshold": 0.05,
                },
            }
        )
    weak = ClaimSupportStatus.WEAKLY_SUPPORTED
    missing = "current_refutation_evidence_not_established"
    for rows, patch, support, reason in (
        (current, {}, ClaimSupportStatus.SUPPORTED, None),
        ([], {}, weak, missing),
        (current[:1], {}, weak, missing),
        ([*current, current[0]], {}, weak, missing),
        ([dict(row, details={}) for row in current], {}, weak, missing),
        (current, {"point_estimate": 2.0}, weak, missing),
        (
            [dict(current[0], p_value=0.01, passed=False), *current[1:]],
            {},
            weak,
            "failed_refutation_limits_support_without_materialized_conflict",
        ),
        (
            current,
            {"status": "failed"},
            ClaimSupportStatus.NOT_EVALUABLE,
            "causal_estimation_not_successful",
        ),
    ):
        report = {**base, "refutation_results": rows, **patch}
        for project, payload in (
            (project_causal_effect_claims, report),
            (project_decision_packet_claims, {"causal": report}),
        ):
            ledger = project(payload, run_id="run_causal", source_artifact_refs=[_ref("1")])
            (claim,) = [item for item in ledger.claims if item.claim_type is ClaimType.CAUSAL]
            assert claim.support_status is support
            assert claim.metadata.get("support_status_reason") == reason
            assert not claim.counterevidence_refs
