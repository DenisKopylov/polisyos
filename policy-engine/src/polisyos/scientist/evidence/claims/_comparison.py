"""Private comparison checks shared by claim publication surfaces."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import isfinite

from polisyos.scientist.evidence.claims.models import (
    AlternativeRejectionReason,
    BaselineComparisonRecord,
    BaselineComparisonStatus,
    ClaimRecord,
    ClaimUse,
    ComparisonOptionKind,
    ComparisonOptionRecord,
    ComparisonOptionStatus,
    ComparisonProducerFamily,
    DominanceStatus,
)


def _superiority_comparison_violations(
    claim: ClaimRecord,
    comparisons: Sequence[BaselineComparisonRecord],
) -> list[str]:
    """Return comparison integrity and completeness failures for one claim."""

    if claim.claim_use is not ClaimUse.SUPERIORITY:
        return []

    violations: list[str] = []
    if not claim.comparison_refs:
        violations.append(f"superiority_comparison_missing:{claim.claim_id}")
        return violations
    if len(claim.comparison_refs) != len(set(claim.comparison_refs)):
        violations.append(f"superiority_comparison_refs_ambiguous:{claim.claim_id}")

    comparisons_by_id: dict[str, list[BaselineComparisonRecord]] = {}
    for comparison in comparisons:
        comparisons_by_id.setdefault(comparison.comparison_id, []).append(comparison)

    for comparison_id in claim.comparison_refs:
        matches = comparisons_by_id.get(comparison_id, [])
        if not matches:
            violations.append(f"superiority_comparison_unknown:{claim.claim_id}:{comparison_id}")
            continue
        if len(matches) != 1:
            violations.append(f"superiority_comparison_ambiguous:{claim.claim_id}:{comparison_id}")
            continue
        comparison = matches[0]
        if comparison.claim_id != claim.claim_id:
            violations.append(
                f"superiority_comparison_claim_mismatch:{claim.claim_id}:{comparison_id}"
            )
            continue
        if comparison.run_id != claim.run_id:
            violations.append(
                f"superiority_comparison_run_mismatch:{claim.claim_id}:{comparison_id}"
            )
            continue

        claim_baselines = set(claim.baseline_refs)
        claim_alternatives = set(claim.alternative_refs)
        comparison_baselines = set(comparison.baseline_refs)
        comparison_alternatives = set(comparison.alternative_refs)
        selected_ref = comparison.selected_option_ref
        if (
            len(claim.baseline_refs) != len(claim_baselines)
            or len(claim.alternative_refs) != len(claim_alternatives)
            or len(comparison.baseline_refs) != len(comparison_baselines)
            or len(comparison.alternative_refs) != len(comparison_alternatives)
            or claim_baselines & claim_alternatives
            or comparison_baselines & comparison_alternatives
            or selected_ref in comparison_baselines | comparison_alternatives
        ):
            violations.append(
                f"superiority_comparison_scope_ambiguous:{claim.claim_id}:{comparison_id}"
            )
        if comparison_baselines != claim_baselines or comparison_alternatives != claim_alternatives:
            violations.append(
                f"superiority_comparison_scope_mismatch:{claim.claim_id}:{comparison_id}"
            )
        if comparison.comparison_status is not BaselineComparisonStatus.COMPLETE:
            violations.append(
                "superiority_comparison_not_complete:"
                f"{claim.claim_id}:{comparison_id}:{comparison.comparison_status.value}"
            )

        options_by_ref: dict[str, list[ComparisonOptionRecord]] = {}
        for option in comparison.option_comparisons:
            options_by_ref.setdefault(option.option_ref, []).append(option)
        duplicate_option_refs = sorted(
            option_ref for option_ref, options in options_by_ref.items() if len(options) != 1
        )
        if duplicate_option_refs:
            violations.append(
                "superiority_comparison_options_ambiguous:"
                f"{claim.claim_id}:{comparison_id}:{','.join(duplicate_option_refs)}"
            )
        required_option_refs = claim_baselines | claim_alternatives | {selected_ref}
        if set(options_by_ref) != required_option_refs:
            violations.append(
                f"superiority_comparison_option_scope_mismatch:{claim.claim_id}:{comparison_id}"
            )
        selected_options = options_by_ref.get(selected_ref, [])
        if not selected_options:
            violations.append(
                f"superiority_comparison_selected_option_missing:{claim.claim_id}:{comparison_id}"
            )
            continue
        if len(selected_options) != 1:
            violations.append(
                f"superiority_comparison_selected_option_ambiguous:{claim.claim_id}:{comparison_id}"
            )
            continue

        expected_roles = [
            *((ref, ComparisonOptionKind.BASELINE) for ref in claim.baseline_refs),
            *((ref, ComparisonOptionKind.ALTERNATIVE) for ref in claim.alternative_refs),
            (selected_ref, ComparisonOptionKind.SELECTED_OPTION),
        ]
        evidence_bindings = {
            (evidence.claim_id, evidence.option_ref, evidence.evidence_ref)
            for evidence in comparison.comparison_evidence
        }
        scholar_support_is_unverified = any(
            evidence.claim_id == claim.claim_id
            and evidence.producer_family is ComparisonProducerFamily.SCHOLAR_SUPPORT
            for evidence in comparison.comparison_evidence
        ) or any(option.scholar_refs for option in comparison.option_comparisons)
        unresolved_options: set[str] = set()
        for option_ref, expected_kind in expected_roles:
            options = options_by_ref.get(option_ref, [])
            if len(options) != 1:
                unresolved_options.add(option_ref)
                continue
            option = options[0]
            if option.option_kind is not expected_kind:
                violations.append(
                    "superiority_comparison_option_role_mismatch:"
                    f"{claim.claim_id}:{comparison_id}:{option_ref}"
                )
                unresolved_options.add(option_ref)
                continue
            if len(option.evidence_refs) != len(set(option.evidence_refs)):
                violations.append(
                    "superiority_comparison_option_evidence_ambiguous:"
                    f"{claim.claim_id}:{comparison_id}:{option_ref}"
                )
                unresolved_options.add(option_ref)
            if any(
                (claim.claim_id, option_ref, evidence_ref) not in evidence_bindings
                for evidence_ref in option.evidence_refs
            ):
                violations.append(
                    "superiority_comparison_option_evidence_unbound:"
                    f"{claim.claim_id}:{comparison_id}:{option_ref}"
                )
                unresolved_options.add(option_ref)
            if option_ref == selected_ref:
                if (
                    option.status is not ComparisonOptionStatus.COMPARED
                    or not option.evidence_refs
                    or not comparison.selected_option_evidence_refs
                    or not set(comparison.selected_option_evidence_refs)
                    <= set(option.evidence_refs)
                ):
                    unresolved_options.add(option_ref)
                continue
            if option.status in {
                ComparisonOptionStatus.LIMITED,
                ComparisonOptionStatus.BLOCKED,
            }:
                unresolved_options.add(option_ref)
            elif option.status is ComparisonOptionStatus.REJECTED:
                reason_rows = [
                    reason
                    for reason in comparison.rejected_option_reasons
                    if reason.claim_id == claim.claim_id
                    and reason.option_ref == option_ref
                    and reason.source_refs
                ]
                if (
                    expected_kind is not ComparisonOptionKind.ALTERNATIVE
                    or not option.rejected_reasons
                ):
                    unresolved_options.add(option_ref)
                else:
                    for rejected_reason in option.rejected_reasons:
                        matching_rows = [
                            reason for reason in reason_rows if reason.reason is rejected_reason
                        ]
                        if not matching_rows:
                            unresolved_options.add(option_ref)
                            continue
                        if rejected_reason is AlternativeRejectionReason.DOMINATED_FRONTIER:
                            if not any(
                                _has_evidenced_selected_dominance(
                                    claim=claim,
                                    comparison=comparison,
                                    option=option,
                                    selected_option=selected_options[0],
                                    required_record_refs=set(reason.source_refs),
                                )[0]
                                for reason in matching_rows
                            ):
                                unresolved_options.add(option_ref)
            elif option.status is ComparisonOptionStatus.COMPARED:
                evidenced_dominance, ambiguous_dominance = _has_evidenced_selected_dominance(
                    claim=claim,
                    comparison=comparison,
                    option=option,
                    selected_option=selected_options[0],
                )
                if ambiguous_dominance:
                    violations.append(
                        "superiority_comparison_dominance_ambiguous:"
                        f"{claim.claim_id}:{comparison_id}:{option_ref}"
                    )
                if not evidenced_dominance:
                    unresolved_options.add(option_ref)

        # W8.C binds the arithmetic to declared directions, but carries no
        # claim-bound objective authority. Neither a COMPLETE summary nor a
        # metadata assertion can establish what this policy should optimize.
        if any(
            record.dominance_status is DominanceStatus.SELECTED_DOMINATES
            for record in comparison.dominated_frontier_records
        ):
            violations.append(
                "superiority_comparison_objective_authority_unverified:"
                f"{claim.claim_id}:{comparison_id}"
            )
        if scholar_support_is_unverified:
            violations.append(
                "superiority_comparison_selection_independence_unverified:"
                f"{claim.claim_id}:{comparison_id}"
            )
        if unresolved_options:
            violations.append(
                "superiority_comparison_options_unresolved:"
                f"{claim.claim_id}:{comparison_id}:{','.join(sorted(unresolved_options))}"
            )

    return violations


def _has_evidenced_selected_dominance(
    *,
    claim: ClaimRecord,
    comparison: BaselineComparisonRecord,
    option: ComparisonOptionRecord,
    selected_option: ComparisonOptionRecord,
    required_record_refs: set[str] | None = None,
) -> tuple[bool, bool]:
    """Return whether one source-bound record proves selected-option dominance."""

    selected_ref = comparison.selected_option_ref
    pair_records = [
        record
        for record in comparison.dominated_frontier_records
        if record.claim_id == claim.claim_id
        and {record.dominated_option_ref, record.dominating_option_ref}
        == {selected_ref, option.option_ref}
    ]
    if len(pair_records) != 1:
        return False, len(pair_records) > 1

    record = pair_records[0]
    objective_directions = comparison.metadata.get("objective_directions")
    if not isinstance(objective_directions, Mapping):
        return False, False
    expected_deltas = _selected_dominance_deltas(
        selected_option.metric_values,
        option.metric_values,
        objective_directions,
    )
    if (
        record.dominance_status is not DominanceStatus.SELECTED_DOMINATES
        or record.dominated_option_ref != option.option_ref
        or record.dominating_option_ref != selected_ref
        or (
            required_record_refs is not None
            and record.dominated_record_id not in required_record_refs
        )
        or not expected_deltas
        or record.metric_deltas != expected_deltas
    ):
        return False, False

    methods_are_bound = bool(record.method_refs) and set(record.method_refs) <= set(
        comparison.comparison_method_refs
    )
    evidence_bindings = {
        (evidence.claim_id, evidence.option_ref, evidence.evidence_ref)
        for evidence in comparison.comparison_evidence
    }
    evidence_is_bound = (
        bool(record.evidence_refs)
        and set(record.evidence_refs) <= set(option.evidence_refs)
        and all(
            (claim.claim_id, option.option_ref, evidence_ref) in evidence_bindings
            for evidence_ref in record.evidence_refs
        )
    )
    return methods_are_bound and evidence_is_bound, False


def _selected_dominance_deltas(
    selected: Mapping[str, float],
    option: Mapping[str, float],
    directions: Mapping[str, object],
) -> dict[str, float]:
    """Return strict finite selected-option improvements over the exact metric set."""

    metric_names = set(selected)
    if not metric_names or metric_names != set(option) or metric_names != set(directions):
        return {}
    deltas: dict[str, float] = {}
    strict_improvement = False
    for metric in sorted(metric_names):
        selected_value = selected[metric]
        option_value = option[metric]
        if not isfinite(selected_value) or not isfinite(option_value):
            return {}
        direction = directions[metric]
        if direction == "maximize":
            delta = selected_value - option_value
        elif direction == "minimize":
            delta = option_value - selected_value
        else:
            return {}
        if not isfinite(delta) or delta < 0:
            return {}
        deltas[metric] = delta
        strict_improvement = strict_improvement or delta > 0
    return deltas if strict_improvement else {}
