from __future__ import annotations

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.scientist.evidence.claims.export import _claim_publication_ready
from polisyos.scientist.evidence.claims.models import (
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
)
from polisyos.scientist.evidence.claims.readiness import (
    normalize_claim_readiness,
    readiness_at_least,
    summarize_ledger_readiness,
)
from polisyos.scientist.methods.search.readiness import DecisionReadiness


def _ref() -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + "a" * 64,
        kind="scientist.evidence",
        media_type="application/json",
    )


def test_legal_claim_without_evidence_requires_review() -> None:
    claim = ClaimRecord(
        claim_id="claim_legal",
        run_id="run_1",
        claim_type=ClaimType.LEGAL,
        text="The policy has a legal basis.",
        support_status=ClaimSupportStatus.UNSUPPORTED,
        publishability=ClaimPublishability.DRAFT,
        readiness_level=DecisionReadiness.EXTERNAL_BRIEFING,
    )

    normalized = normalize_claim_readiness(claim)

    assert normalized.publishability is ClaimPublishability.REVIEW_REQUIRED
    assert "review_required:high_stakes_claim_missing_evidence" in normalized.blocked_reasons


def test_supported_claim_with_evidence_becomes_publishable() -> None:
    claim = ClaimRecord(
        claim_id="claim_supported",
        run_id="run_1",
        claim_type=ClaimType.FACTUAL,
        text="The validation report passed.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.DRAFT,
        readiness_level=DecisionReadiness.ANALYST_ADVISORY,
        evidence_refs=[_ref()],
        source_attribution=["validation_report"],
    )

    normalized = normalize_claim_readiness(claim)

    assert normalized.publishability is ClaimPublishability.PUBLISHABLE


def test_recomputed_review_reasons_clear_after_the_claim_is_resolved() -> None:
    unresolved = normalize_claim_readiness(
        ClaimRecord(
            claim_id="claim_legal_review",
            run_id="run_1",
            claim_type=ClaimType.LEGAL,
            text="The authority remains in force.",
            support_status=ClaimSupportStatus.UNSUPPORTED,
            publishability=ClaimPublishability.DRAFT,
            readiness_level=DecisionReadiness.EXTERNAL_BRIEFING,
            counterevidence_refs=[_ref()],
        )
    )
    assert unresolved.publishability is ClaimPublishability.REVIEW_REQUIRED
    assert any(reason.startswith("review_required:") for reason in unresolved.blocked_reasons)

    resolved = normalize_claim_readiness(
        unresolved.model_copy(
            update={
                "support_status": ClaimSupportStatus.SUPPORTED,
                "evidence_refs": [_ref()],
                "counterevidence_refs": [],
            }
        )
    )

    assert resolved.publishability is ClaimPublishability.PUBLISHABLE
    assert resolved.blocked_reasons == []
    assert normalize_claim_readiness(resolved) == resolved


def test_recomputed_review_reasons_do_not_clear_owner_blockers() -> None:
    claim = ClaimRecord(
        claim_id="claim_legal_blocked",
        run_id="run_1",
        claim_type=ClaimType.LEGAL,
        text="The authority remains in force.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.DRAFT,
        readiness_level=DecisionReadiness.EXTERNAL_BRIEFING,
        evidence_refs=[_ref()],
        blocked_reasons=["owner_mandate_not_established"],
    )

    normalized = normalize_claim_readiness(claim)

    assert normalized.publishability is ClaimPublishability.BLOCKED
    assert normalized.blocked_reasons == ["owner_mandate_not_established"]


def test_unknown_review_reason_remains_a_blocker() -> None:
    claim = ClaimRecord(
        claim_id="claim_unknown_review_reason",
        run_id="run_1",
        claim_type=ClaimType.FACTUAL,
        text="The result has an owner-defined review condition.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.DRAFT,
        readiness_level=DecisionReadiness.ANALYST_ADVISORY,
        evidence_refs=[_ref()],
        blocked_reasons=["review_required:owner_defined_condition"],
    )

    normalized = normalize_claim_readiness(claim)

    assert normalized.publishability is ClaimPublishability.BLOCKED
    assert normalized.blocked_reasons == ["review_required:owner_defined_condition"]


def test_ledger_summary_surfaces_blockers_and_counts() -> None:
    supported = normalize_claim_readiness(
        ClaimRecord(
            claim_id="claim_supported",
            run_id="run_1",
            claim_type=ClaimType.FACTUAL,
            text="Metric exists.",
            support_status=ClaimSupportStatus.SUPPORTED,
            publishability=ClaimPublishability.DRAFT,
            readiness_level=DecisionReadiness.ANALYST_ADVISORY,
            evidence_refs=[_ref()],
        )
    )
    unsupported = normalize_claim_readiness(
        ClaimRecord(
            claim_id="claim_unsupported",
            run_id="run_1",
            claim_type=ClaimType.LEGAL,
            text="Legal authority exists.",
            support_status=ClaimSupportStatus.UNSUPPORTED,
            publishability=ClaimPublishability.DRAFT,
            readiness_level=DecisionReadiness.EXTERNAL_BRIEFING,
        )
    )

    summary = summarize_ledger_readiness(
        ClaimLedger(run_id="run_1", claims=[supported, unsupported])
    )

    assert summary["claim_count"] == 2
    assert summary["publication_ready"] is False
    assert summary["publishability_counts"]["publishable"] == 1
    assert summary["publishability_counts"]["review_required"] == 1


def test_ledger_publication_readiness_requires_eligible_claims_and_resolved_sources() -> None:
    internal = ClaimRecord(
        claim_id="claim_internal",
        run_id="run_1",
        claim_type=ClaimType.FACTUAL,
        text="Internal working estimate.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.INTERNAL_ONLY,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
    )
    publishable = ClaimRecord(
        claim_id="claim_publishable",
        run_id="run_1",
        claim_type=ClaimType.FACTUAL,
        text="Reviewed metric.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.PUBLISHABLE,
        readiness_level=DecisionReadiness.ANALYST_ADVISORY,
        evidence_refs=[_ref()],
    )
    unresolved_source = normalize_claim_readiness(
        ClaimRecord(
            claim_id="claim_unresolved_source",
            run_id="run_1",
            claim_type=ClaimType.CAUSAL,
            text="The policy increased use.",
            support_status=ClaimSupportStatus.NOT_EVALUABLE,
            publishability=ClaimPublishability.DRAFT,
            readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        )
    )

    internal_only = summarize_ledger_readiness(ClaimLedger(run_id="run_1", claims=[internal]))
    mixed = summarize_ledger_readiness(ClaimLedger(run_id="run_1", claims=[internal, publishable]))
    source_unresolved = summarize_ledger_readiness(
        ClaimLedger(run_id="run_1", claims=[publishable, unresolved_source])
    )

    assert internal_only["publication_ready"] is False
    assert internal_only["publishability_counts"]["internal_only"] == 1
    assert mixed["publication_ready"] is True
    assert mixed["publishability_counts"]["publishable"] == 1
    assert mixed["publishability_counts"]["internal_only"] == 1
    assert source_unresolved["publication_ready"] is False
    assert source_unresolved["review_required_claim_ids"] == ["claim_unresolved_source"]


def test_owned_publication_readiness_requires_current_unbridged_head() -> None:
    counts = {"publishable": 1, "blocked": 0, "review_required": 0}

    assert _claim_publication_ready(
        counts,
        claim_currentness="current",
        claim_bridge_pending=False,
        require_current_head=True,
    )
    assert not _claim_publication_ready(
        counts,
        claim_currentness="not_established",
        claim_bridge_pending=False,
        require_current_head=True,
    )
    assert not _claim_publication_ready(
        counts,
        claim_currentness="current",
        claim_bridge_pending=True,
        require_current_head=True,
    )
    assert not _claim_publication_ready(
        counts,
        claim_currentness="current",
        claim_bridge_pending=False,
        has_lifecycle_limitations=True,
        require_current_head=True,
    )


def test_claim_readiness_uses_existing_decision_readiness_ladder() -> None:
    assert readiness_at_least(
        DecisionReadiness.RECOMMENDATION_READY,
        DecisionReadiness.ANALYST_ADVISORY,
    )
