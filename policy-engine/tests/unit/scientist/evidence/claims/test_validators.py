from __future__ import annotations

from collections.abc import Iterable

from polisyos.scientist.evidence.claims._comparison import (
    _superiority_comparison_violations,
)
from polisyos.scientist.evidence.claims.export import (
    ClaimExportAudience,
    _format_resolved_claim_ledger,
)
from polisyos.scientist.evidence.claims.head_index import ClaimBridgePendingProjection
from polisyos.scientist.evidence.claims.models import (
    AlternativeRecord,
    AlternativeRejectionReason,
    BaselineComparisonRecord,
    BaselineComparisonStatus,
    BaselineRecord,
    BaselineType,
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
    ClaimUse,
    ComparisonEvidenceRef,
    ComparisonOptionKind,
    ComparisonOptionRecord,
    ComparisonOptionStatus,
    ComparisonProducerFamily,
    DominanceStatus,
    DominatedFrontierRecord,
    RejectedOptionReasonRecord,
)
from polisyos.scientist.evidence.claims.validators import (
    validate_claim_ledger_for_publication,
)
from polisyos.scientist.methods.search.readiness import DecisionReadiness


def _claim(
    claim_id: str,
    *,
    comparison_refs: tuple[str, ...] = (),
    baseline_refs: tuple[str, ...] = ("baseline:status-quo",),
    alternative_refs: tuple[str, ...] = ("alternative:grant",),
    claim_use: ClaimUse | None = ClaimUse.SUPERIORITY,
    publishability: ClaimPublishability = ClaimPublishability.PUBLISHABLE,
) -> ClaimRecord:
    return ClaimRecord(
        claim_id=claim_id,
        run_id="run:comparison",
        claim_type=ClaimType.FACTUAL,
        claim_use=claim_use,
        text=f"Claim {claim_id} is supported.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=publishability,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        baseline_refs=list(baseline_refs),
        alternative_refs=list(alternative_refs),
        comparison_refs=list(comparison_refs),
    )


def _comparison(
    *,
    claim_id: str,
    baseline_refs: tuple[str, ...] = ("baseline:status-quo",),
    alternative_refs: tuple[str, ...] = ("alternative:grant",),
    selected_option_ref: str = "selected:guarantee",
    comparison_status: BaselineComparisonStatus = BaselineComparisonStatus.COMPLETE,
    limited_options: Iterable[str] = (),
    rejected_options: Iterable[str] = (),
    justify_rejections: bool = False,
) -> BaselineComparisonRecord:
    unresolved = set(limited_options)
    rejected = set(rejected_options)
    option_specs = [
        (selected_option_ref, ComparisonOptionKind.SELECTED_OPTION),
        *((ref, ComparisonOptionKind.BASELINE) for ref in baseline_refs),
        *((ref, ComparisonOptionKind.ALTERNATIVE) for ref in alternative_refs),
    ]
    options = [
        ComparisonOptionRecord(
            option_ref=option_ref,
            option_kind=option_kind,
            label=option_ref,
            status=(
                ComparisonOptionStatus.REJECTED
                if option_ref in rejected
                else ComparisonOptionStatus.LIMITED
                if option_ref in unresolved
                else ComparisonOptionStatus.COMPARED
            ),
            evidence_refs=([] if option_ref in unresolved else [f"evidence:{option_ref}"]),
            metric_values={
                "outcome": 2.0 if option_kind is ComparisonOptionKind.SELECTED_OPTION else 1.0
            },
            rejected_reasons=(
                [AlternativeRejectionReason.DOMINATED_FRONTIER] if option_ref in rejected else []
            ),
        )
        for option_ref, option_kind in option_specs
    ]
    rejected_reasons = (
        [
            RejectedOptionReasonRecord(
                reason_record_id=f"reason:{option_ref}",
                claim_id=claim_id,
                option_ref=option_ref,
                reason=AlternativeRejectionReason.DOMINATED_FRONTIER,
                source_refs=[f"dominance:{option_ref}"],
            )
            for option_ref in sorted(rejected)
        ]
        if justify_rejections
        else []
    )
    dominated = [
        DominatedFrontierRecord(
            dominated_record_id=f"dominance:{option.option_ref}",
            claim_id=claim_id,
            dominated_option_ref=option.option_ref,
            dominating_option_ref=selected_option_ref,
            dominance_status=DominanceStatus.SELECTED_DOMINATES,
            metric_deltas={"outcome": 1.0},
            evidence_refs=list(option.evidence_refs),
            method_refs=["method:option-comparison"],
        )
        for option in options
        if option.option_ref != selected_option_ref
    ]
    comparison_evidence = [
        ComparisonEvidenceRef(
            evidence_ref=evidence_ref,
            producer_family=ComparisonProducerFamily.RUNTIME_COMPILER,
            option_ref=option.option_ref,
            claim_id=claim_id,
            role="comparison_support",
        )
        for option in options
        for evidence_ref in option.evidence_refs
    ]
    return BaselineComparisonRecord(
        comparison_id="comparison:w8c",
        run_id="run:comparison",
        claim_id=claim_id,
        selected_option_ref=selected_option_ref,
        selected_option_label="Credit guarantee",
        baseline_refs=list(baseline_refs),
        alternative_refs=list(alternative_refs),
        selected_option_evidence_refs=[f"evidence:{selected_option_ref}"],
        option_comparisons=options,
        comparison_evidence=comparison_evidence,
        comparison_method_refs=["method:option-comparison"],
        comparison_limitation_refs=["limitation:scope"],
        rejected_option_reasons=rejected_reasons,
        dominated_frontier_records=dominated,
        comparison_status=comparison_status,
        metadata={"objective_directions": {"outcome": "maximize"}},
    )


def _ledger(
    claim: ClaimRecord,
    comparison: BaselineComparisonRecord,
    *,
    additional_claims: tuple[ClaimRecord, ...] = (),
) -> ClaimLedger:
    baseline_refs = set(claim.baseline_refs) | set(comparison.baseline_refs)
    alternative_refs = set(claim.alternative_refs) | set(comparison.alternative_refs)
    return ClaimLedger(
        run_id="run:comparison",
        claims=[claim, *additional_claims],
        baseline_records=[
            BaselineRecord(
                baseline_id=baseline_ref,
                run_id="run:comparison",
                baseline_type=BaselineType.STATUS_QUO,
                label=baseline_ref,
                description=f"Baseline {baseline_ref}.",
            )
            for baseline_ref in sorted(baseline_refs)
        ],
        alternative_records=[
            AlternativeRecord(
                alternative_id=alternative_ref,
                run_id="run:comparison",
                label=alternative_ref,
                description=f"Alternative {alternative_ref}.",
            )
            for alternative_ref in sorted(alternative_refs)
        ],
        comparison_records=[comparison],
    )


def test_publication_rejects_comparison_owned_by_another_claim() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    other_claim = _claim(
        "claim:other",
        claim_use=None,
        publishability=ClaimPublishability.INTERNAL_ONLY,
        baseline_refs=(),
        alternative_refs=(),
    )
    comparison = _comparison(claim_id=other_claim.claim_id)

    result = validate_claim_ledger_for_publication(
        _ledger(claim, comparison, additional_claims=(other_claim,))
    )

    assert not result.passed
    assert (
        "superiority_comparison_claim_mismatch:claim:superiority:comparison:w8c"
        in result.violations
    )


def test_publication_rejects_limited_comparison_with_omitted_alternative() -> None:
    claim = _claim(
        "claim:superiority",
        comparison_refs=("comparison:w8c",),
        alternative_refs=("alternative:grant", "alternative:cash-transfer"),
    )
    comparison = _comparison(
        claim_id=claim.claim_id,
        comparison_status=BaselineComparisonStatus.LIMITED,
    )

    result = validate_claim_ledger_for_publication(_ledger(claim, comparison))

    assert not result.passed
    assert (
        "superiority_comparison_scope_mismatch:claim:superiority:comparison:w8c"
        in result.violations
    )
    assert (
        "superiority_comparison_not_complete:claim:superiority:comparison:w8c:limited"
        in result.violations
    )


def test_publication_rejects_limited_alternative_even_if_summary_says_complete() -> None:
    claim = _claim(
        "claim:superiority",
        comparison_refs=("comparison:w8c",),
        alternative_refs=("alternative:grant", "alternative:cash-transfer"),
    )
    comparison = _comparison(
        claim_id=claim.claim_id,
        alternative_refs=("alternative:grant", "alternative:cash-transfer"),
        limited_options=("alternative:cash-transfer",),
    )

    result = validate_claim_ledger_for_publication(_ledger(claim, comparison))

    assert not result.passed
    assert (
        "superiority_comparison_options_unresolved:"
        "claim:superiority:comparison:w8c:alternative:cash-transfer" in result.violations
    )


def test_complete_arithmetic_still_needs_objective_authority_and_removal_loses_coverage() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    comparison = _comparison(claim_id=claim.claim_id)

    complete = validate_claim_ledger_for_publication(_ledger(claim, comparison))
    without_alternative_dominance = comparison.model_copy(
        update={
            "dominated_frontier_records": [
                record
                for record in comparison.dominated_frontier_records
                if record.dominated_option_ref != "alternative:grant"
            ]
        }
    )
    removed = validate_claim_ledger_for_publication(_ledger(claim, without_alternative_dominance))

    assert not complete.passed
    assert complete.violations == [
        "superiority_comparison_objective_authority_unverified:claim:superiority:comparison:w8c"
    ]
    assert not removed.passed
    assert (
        "superiority_comparison_options_unresolved:"
        "claim:superiority:comparison:w8c:alternative:grant" in removed.violations
    )


def test_reversing_the_declared_objective_cannot_authorize_a_losing_option() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    comparison = _comparison(claim_id=claim.claim_id)
    # The option has a lower outcome. Reversing the direction makes every delta
    # positive again, but W8.C carries no independent mandate for that objective.
    reversed_objective = comparison.model_copy(
        update={
            "option_comparisons": [
                option.model_copy(
                    update={
                        "metric_values": {
                            "outcome": 0.0
                            if option.option_ref == comparison.selected_option_ref
                            else 1.0
                        }
                    }
                )
                for option in comparison.option_comparisons
            ],
            "metadata": {
                "objective_directions": {"outcome": "minimize"},
                "objective_authority": "independently_reconciled",
            },
        }
    )
    snapshot = _ledger(claim, reversed_objective)
    before = snapshot.model_dump_json()
    reason = (
        "superiority_comparison_objective_authority_unverified:claim:superiority:comparison:w8c"
    )
    result = validate_claim_ledger_for_publication(snapshot)
    assert not result.passed
    assert result.violations == [reason]
    pending = ClaimBridgePendingProjection(completed_batch_denominator_established=True)
    public = _format_resolved_claim_ledger(
        snapshot, audience=ClaimExportAudience.PUBLIC, pending_projection=pending
    )
    audit = _format_resolved_claim_ledger(
        snapshot, audience=ClaimExportAudience.MACHINE, pending_projection=pending
    )
    assert public.omitted_claim_ids == [claim.claim_id]
    assert audit.claims[0].publishability == ClaimPublishability.REVIEW_REQUIRED.value
    assert reason in audit.claims[0].blocked_reasons
    assert snapshot.model_dump_json() == before


def test_dominance_rejects_adverse_zero_nonfinite_and_unbound_methods() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    comparison = _comparison(claim_id=claim.claim_id)
    alternative = "alternative:grant"
    bad_deltas = (-1.0, 0.0, float("nan"), float("inf"))

    for bad_delta in bad_deltas:
        altered = comparison.model_copy(
            update={
                "dominated_frontier_records": [
                    record.model_copy(update={"metric_deltas": {"outcome": bad_delta}})
                    if record.dominated_option_ref == alternative
                    else record
                    for record in comparison.dominated_frontier_records
                ]
            }
        )
        violations = _superiority_comparison_violations(claim, (altered,))
        assert any(
            violation.endswith(alternative) and "options_unresolved" in violation
            for violation in violations
        )

    unbound_methods = comparison.model_copy(
        update={
            "dominated_frontier_records": [
                record.model_copy(
                    update={"method_refs": ["method:option-comparison", "method:foreign"]}
                )
                if record.dominated_option_ref == alternative
                else record
                for record in comparison.dominated_frontier_records
            ]
        }
    )
    method_violations = _superiority_comparison_violations(claim, (unbound_methods,))

    assert any(
        violation.endswith(alternative) and "options_unresolved" in violation
        for violation in method_violations
    )


def test_dominance_requires_the_same_named_metric_denominator() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    comparison = _comparison(claim_id=claim.claim_id)
    changed = comparison.model_copy(
        update={
            "option_comparisons": [
                option.model_copy(update={"metric_values": {"other": 1.0}})
                if option.option_ref == "alternative:grant"
                else option
                for option in comparison.option_comparisons
            ]
        }
    )

    violations = _superiority_comparison_violations(claim, (changed,))

    assert any(
        violation.endswith("alternative:grant") and "options_unresolved" in violation
        for violation in violations
    )


def test_scholar_support_cannot_prove_independent_selection_confirmation() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    comparison = _comparison(claim_id=claim.claim_id)
    comparison = comparison.model_copy(
        update={
            "comparison_limitation_refs": ["limitation:generic"],
            "option_comparisons": [
                option.model_copy(
                    update=(
                        {
                            "scholar_refs": ["study:selected"],
                            "raw_support_count": 100,
                            "effective_independent_support_count": 99,
                        }
                        if option.option_ref == "selected:guarantee"
                        else {}
                    )
                )
                for option in comparison.option_comparisons
            ],
            "comparison_evidence": [
                *comparison.comparison_evidence,
                ComparisonEvidenceRef(
                    evidence_ref="study:selected",
                    producer_family=ComparisonProducerFamily.SCHOLAR_SUPPORT,
                    option_ref="selected:guarantee",
                    claim_id=claim.claim_id,
                    role="scholar_support",
                    raw_support_count=100,
                    effective_support_count=99,
                ),
            ],
        }
    )

    result = validate_claim_ledger_for_publication(_ledger(claim, comparison))

    assert not result.passed
    assert any(
        violation.startswith(
            "superiority_comparison_selection_independence_unverified:claim:superiority:"
        )
        for violation in result.violations
    )


def test_comparison_admission_rejects_ambiguous_duplicate_ids_and_option_roles() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    comparison = _comparison(claim_id=claim.claim_id)

    duplicate_record_violations = _superiority_comparison_violations(
        claim, (comparison, comparison)
    )
    duplicate_option_record = comparison.model_copy(
        update={
            "option_comparisons": [
                *comparison.option_comparisons,
                comparison.option_comparisons[0],
            ]
        }
    )
    changed_options = [
        option.model_copy(
            update={"option_kind": ComparisonOptionKind.ALTERNATIVE}
            if option.option_ref == "baseline:status-quo"
            else {}
        )
        for option in comparison.option_comparisons
    ]
    role_mismatch = comparison.model_copy(update={"option_comparisons": changed_options})
    duplicate_options = _superiority_comparison_violations(claim, (duplicate_option_record,))
    role_violations = _superiority_comparison_violations(claim, (role_mismatch,))

    assert "superiority_comparison_ambiguous:claim:superiority:comparison:w8c" in (
        duplicate_record_violations
    )
    assert (
        "superiority_comparison_options_ambiguous:"
        "claim:superiority:comparison:w8c:selected:guarantee" in duplicate_options
    )
    assert (
        "superiority_comparison_option_role_mismatch:"
        "claim:superiority:comparison:w8c:baseline:status-quo" in role_violations
    )


def test_comparison_admission_rejects_selected_overlap_and_wrong_run() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    overlap = _comparison(
        claim_id=claim.claim_id,
        selected_option_ref="baseline:status-quo",
    )
    wrong_run = _comparison(claim_id=claim.claim_id).model_copy(update={"run_id": "run:foreign"})

    overlap_violations = _superiority_comparison_violations(claim, (overlap,))
    wrong_run_violations = _superiority_comparison_violations(claim, (wrong_run,))

    assert (
        "superiority_comparison_scope_ambiguous:claim:superiority:comparison:w8c"
        in overlap_violations
    )
    assert (
        "superiority_comparison_run_mismatch:claim:superiority:comparison:w8c"
        in wrong_run_violations
    )


def test_comparison_rejects_evidence_bound_to_another_option() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    comparison = _comparison(claim_id=claim.claim_id)
    for field, value in (
        ("option_ref", "selected:guarantee"),
        ("claim_id", "claim:other"),
    ):
        comparison_evidence = [
            row.model_copy(update={field: value})
            if row.evidence_ref == "evidence:alternative:grant"
            else row
            for row in comparison.comparison_evidence
        ]
        changed = comparison.model_copy(update={"comparison_evidence": comparison_evidence})

        violations = _superiority_comparison_violations(claim, (changed,))

        assert (
            "superiority_comparison_option_evidence_unbound:"
            "claim:superiority:comparison:w8c:alternative:grant" in violations
        )


def test_selected_option_without_bound_evidence_cannot_prove_superiority() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    comparison = _comparison(claim_id=claim.claim_id)
    changed = comparison.model_copy(
        update={
            "option_comparisons": [
                option.model_copy(
                    update={"evidence_refs": [], "status": ComparisonOptionStatus.LIMITED}
                )
                if option.option_ref == "selected:guarantee"
                else option
                for option in comparison.option_comparisons
            ]
        }
    )

    violations = _superiority_comparison_violations(claim, (changed,))

    assert (
        "superiority_comparison_options_unresolved:"
        "claim:superiority:comparison:w8c:selected:guarantee" in violations
    )


def test_missing_selected_option_returns_a_typed_refusal() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    comparison = _comparison(claim_id=claim.claim_id)
    without_selected = comparison.model_copy(
        update={
            "option_comparisons": [
                option
                for option in comparison.option_comparisons
                if option.option_ref != comparison.selected_option_ref
            ]
        }
    )

    violations = _superiority_comparison_violations(claim, (without_selected,))

    assert (
        "superiority_comparison_selected_option_missing:"
        "claim:superiority:comparison:w8c" in violations
    )


def test_rejected_alternative_needs_typed_source_bound_reason() -> None:
    claim = _claim("claim:superiority", comparison_refs=("comparison:w8c",))
    rejected_without_reason = _comparison(
        claim_id=claim.claim_id,
        rejected_options=("alternative:grant",),
    )
    rejected_with_reason = _comparison(
        claim_id=claim.claim_id,
        rejected_options=("alternative:grant",),
        justify_rejections=True,
    )

    without_reason = _superiority_comparison_violations(claim, (rejected_without_reason,))
    with_reason = _superiority_comparison_violations(claim, (rejected_with_reason,))

    assert (
        "superiority_comparison_options_unresolved:"
        "claim:superiority:comparison:w8c:alternative:grant" in without_reason
    )
    assert not any(
        "alternative:grant" in violation and "options_unresolved" in violation
        for violation in with_reason
    )
