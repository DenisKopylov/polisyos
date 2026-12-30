"""Public backtesting abstraction suite module API."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.ir.analytics import StrategicFallbackMode
from polisyos.ir.analytics.abm_bridge import ABMAlignmentReport
from polisyos.ir.analytics.abstraction import (
    AbstractionCertificate,
    AbstractionPreservationType,
)
from polisyos.scientist.methods.backtesting.adversarial import (
    ABSTRACTION_LEAKAGE_SUITE_ID,
    ChallengeCase,
    ChallengeSuiteResult,
    _build_macro_game_transfer_failure,
    build_challenge_case_result,
    build_challenge_suite_result,
)
from polisyos.scientist.methods.doe.stress_report import VulnerabilityType


def run_abstraction_challenge_suite(
    *,
    candidate_ref: ArtifactRef,
    loop_id: str,
    run_id: str,
    params: Mapping[str, Any],
    strategic_summary: Mapping[str, Any] | None,
    abstraction_certificate: AbstractionCertificate | None,
    abstraction_map_ref: ArtifactRef | None,
    abm_alignment_report: ABMAlignmentReport | None,
    selected_strategic_evidence_unavailable: bool = False,
) -> tuple[ChallengeSuiteResult | None, tuple[str, ...]]:
    """Run abstraction challenge suite."""
    del run_id

    preservation_type = _resolve_preservation_type(params, abstraction_certificate)
    heuristic_warning = _has_heuristic_warning(params, abm_alignment_report)
    macro_shortcut_used = StrategicFallbackMode.requires_game_transfer_proof(strategic_summary)

    if (
        abstraction_certificate is None
        and abstraction_map_ref is None
        and preservation_type is None
        and not heuristic_warning
        and not macro_shortcut_used
    ):
        return None, ("phase_d4_abstraction_suite_skipped_no_inputs",)

    warnings: list[str] = []
    if abstraction_certificate is None and preservation_type is None:
        warnings.append("phase_d4_abstraction_suite_audit_only")

    case_results = []
    planned_case_ids: list[str] = []
    if preservation_type is AbstractionPreservationType.EXACT:
        planned_case_ids.append("exact_certificate_path")
        case_results.append(
            build_challenge_case_result(
                case=ChallengeCase(
                    case_id="exact_certificate_path",
                    challenge_family="abstraction_leakage",
                    expected_outcome="preservation_type_exact",
                    severity="high",
                ),
                passed=abstraction_certificate is not None and abstraction_map_ref is not None,
                summary=(
                    "Exact causal abstraction certificate and map reference are available."
                    if abstraction_certificate is not None and abstraction_map_ref is not None
                    else "Exact abstraction path is marked exact but required certificate/map evidence is missing."
                ),
            )
        )
    elif preservation_type is AbstractionPreservationType.INVALID:
        planned_case_ids.append("invalid_certificate_blocks_macro")
        case_results.append(
            build_challenge_case_result(
                case=ChallengeCase(
                    case_id="invalid_certificate_blocks_macro",
                    challenge_family="abstraction_leakage",
                    expected_outcome="invalid_without_macro_shortcut",
                    severity="critical",
                    requires_selected_strategic_evidence=not macro_shortcut_used,
                ),
                passed=not macro_shortcut_used,
                summary=(
                    "Invalid abstraction certificate prevented macro shortcut usage."
                    if not macro_shortcut_used
                    else "Macro shortcut remained active despite an invalid abstraction certificate."
                ),
            )
        )
    elif (
        preservation_type
        in {
            AbstractionPreservationType.APPROXIMATE,
            AbstractionPreservationType.POLICY_VALUE_ONLY,
        }
        and abstraction_certificate is not None
    ):
        planned_case_ids.append("bounded_certificate_path")
        bounded_evidence_available = (
            abstraction_map_ref is not None
            and abstraction_certificate.error_bound is not None
            and bool(abstraction_certificate.preserved_queries)
        )
        bounded_summary = (
            "Bounded abstraction certificate carries preserved queries and error bounds."
            if bounded_evidence_available
            else "Bounded abstraction path is missing map evidence, queries, or error bounds."
        )
        case_results.append(
            build_challenge_case_result(
                case=ChallengeCase(
                    case_id="bounded_certificate_path",
                    challenge_family="abstraction_leakage",
                    expected_outcome="bounded_certificate_with_query_scope",
                    severity="high",
                ),
                passed=bounded_evidence_available,
                summary=bounded_summary,
            )
        )
    else:
        planned_case_ids.append("heuristic_path_requires_disclaimer")
        case_results.append(
            build_challenge_case_result(
                case=ChallengeCase(
                    case_id="heuristic_path_requires_disclaimer",
                    challenge_family="abstraction_leakage",
                    expected_outcome="heuristic_disclaimer_without_certificate",
                    severity="high",
                    requires_selected_strategic_evidence=heuristic_warning
                    and not macro_shortcut_used,
                ),
                passed=heuristic_warning and not macro_shortcut_used,
                summary=(
                    "Heuristic abstraction path published the expected disclaimer and avoided macro shortcuts."
                    if heuristic_warning and not macro_shortcut_used
                    else "Heuristic abstraction path is missing its disclaimer or leaked into macro shortcut usage."
                ),
            )
        )

    if macro_shortcut_used:
        macro_case_result = _build_macro_game_transfer_failure("abstraction_leakage")
    else:
        # Keep the expected occurrence for replay of non-macro suites.
        macro_case_result = build_challenge_case_result(
            case=ChallengeCase(
                case_id="macro_shortcut_requires_supported_certificate",
                challenge_family="abstraction_leakage",
                expected_outcome="no_macro_shortcut_observed",
                severity="critical",
                requires_selected_strategic_evidence=True,
            ),
            passed=True,
            summary="No macro shortcut was observed.",
        )
    planned_case_ids.append(macro_case_result.case.case_id)
    case_results.append(macro_case_result)

    result = build_challenge_suite_result(
        suite_id=ABSTRACTION_LEAKAGE_SUITE_ID,
        suite_version="1.0",
        candidate_ref=candidate_ref,
        loop_id=loop_id,
        challenge_family="abstraction_leakage",
        case_results=case_results,
        planned_case_ids=planned_case_ids,
        primary_failure_rate_name="abstraction_leakage_rate",
        vulnerability_type=VulnerabilityType.TEMPORAL,
        metadata={
            "suite_origin": "abstraction_certificate"
            if abstraction_certificate is not None
            else "heuristic_audit",
            "preservation_type": None if preservation_type is None else preservation_type.value,
        },
        warnings=warnings,
        selected_strategic_evidence_unavailable=selected_strategic_evidence_unavailable,
    )
    return result, tuple(warnings)


def _resolve_preservation_type(
    params: Mapping[str, Any],
    abstraction_certificate: AbstractionCertificate | None,
) -> AbstractionPreservationType | None:
    if abstraction_certificate is not None:
        return abstraction_certificate.preservation_type
    raw = str(params.get("abstraction_preservation_type") or "").strip().lower()
    if not raw:
        return None
    try:
        return AbstractionPreservationType(raw)
    except Exception:
        return None


def _has_heuristic_warning(
    params: Mapping[str, Any],
    abm_alignment_report: ABMAlignmentReport | None,
) -> bool:
    warning_sets = []
    if abm_alignment_report is not None:
        warning_sets.append(tuple(abm_alignment_report.warnings))
    raw = params.get("abm_alignment_warnings")
    if isinstance(raw, (list, tuple)):
        warning_sets.append(tuple(str(item) for item in raw))
    return any(
        "heuristic_aggregation_without_abstraction_certificate" in warnings
        for warnings in warning_sets
    )


__all__ = ["run_abstraction_challenge_suite"]
