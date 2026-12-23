"""N6 owner projections and verification-only interpretation of current runs."""

from __future__ import annotations

from typing import Any, get_args

from polisyos.pdc import SearchTerminalKind, gy_content_hash
from polisyos.runtime.quality.generation_cycle import (
    GENERATION_CYCLE_SCHEMA_VERSION,
    GenerationCycleRun,
    _n6_not_established_strangle_receipt,
    _verification_n9_currentness_is_exactly_unappointed,
    currentness_for_generation_cycle_run,
    validate_generation_cycle_candidate_run,
)
from polisyos.runtime.quality.grounding_disposition_vocab import GroundingDispositionKind
from polisyos.runtime.quality.promotion_sequence import CanonicalPromotionReceipt
from polisyos.scientist.methods.search.voi_scheduler import SchedulingDecision


def _positive_gate(run: GenerationCycleRun) -> dict[str, Any]:
    first = run.cycles[0]
    second = run.cycles[1] if len(run.cycles) > 1 else run.cycles[0]
    return {
        "cycle_count": len(run.cycles),
        "cycle_1_candidate": first.selected_candidate_ref,
        "cycle_2_candidate": second.selected_candidate_ref,
        "cycle_1_candidate_hash": first.selected_candidate_content_hash,
        "cycle_2_candidate_hash": second.selected_candidate_content_hash,
        "cycle_1_counterexample_ref": first.counterexample.counterexample_ref,
        "cycle_2_driven_by": second.driven_by_counterexample_ref,
        "cycle_2_introduced_grammar": list(second.introduced_grammar_elements),
        "voi_decisions": [cycle.voi_decision.model_dump(mode="json") for cycle in run.cycles],
        "decision_front": list(run.fronts.decision.candidate_ids),
        "research_front": list(run.fronts.research.candidate_ids),
        "quarantine_front": list(run.fronts.quarantine.candidate_ids),
        "portfolio_front": list(run.fronts.portfolio.candidate_ids),
        "value_port_status": run.value_port.status,
        "strangle_status": run.strangle_receipt.status,
        "quarantine_actions": {
            summary.candidate_id: summary.quarantine_action
            for summary in run.candidate_summaries
            if summary.front == "quarantine"
        },
    }


def _denominators() -> dict[str, Any]:
    scheduling_actions = sorted(
        str(item)
        for item in get_args(SchedulingDecision.model_fields["recommended_action"].annotation)
    )
    terminal_kinds = sorted(item.value for item in SearchTerminalKind)
    front_kinds = ["decision", "portfolio", "quarantine", "research"]
    grounding_dispositions = sorted(str(item) for item in get_args(GroundingDispositionKind))
    grounding_statuses = sorted(
        [
            "current_valid",
            "grounded_shadow",
            "grounding_failed",
            "grounding_gap",
            "grounding_unavailable",
        ]
    )
    return {
        "scheduling_actions": scheduling_actions,
        "terminal_kinds": terminal_kinds,
        "front_kinds": front_kinds,
        "grounding_dispositions": grounding_dispositions,
        "grounding_statuses": grounding_statuses,
        "counts": {
            "scheduling_actions": len(scheduling_actions),
            "terminal_kinds": len(terminal_kinds),
            "front_kinds": len(front_kinds),
            "grounding_dispositions": len(grounding_dispositions),
            "grounding_statuses": len(grounding_statuses),
        },
    }


def _current_candidate_report(
    payload: dict[str, Any], current_owner_report: dict[str, Any]
) -> dict[str, Any]:
    """Retain owner findings and permit only the exact synthetic verification limitations."""
    issues: list[dict[str, Any]] = []
    run = None
    try:
        run = GenerationCycleRun.model_validate(payload.get("generation_cycle_run"))
    except ValueError:
        issues.append({"code": "generation_cycle_run_invalid"})
    currentness = currentness_for_generation_cycle_run(run) if run is not None else None
    permitted: list[dict[str, Any]] = []
    if run is not None and currentness is not None:
        issues.extend(validate_generation_cycle_candidate_run(run))
        if (
            payload.get("synthetic") is not True
            or run.synthetic is not True
            or run.schema_version != GENERATION_CYCLE_SCHEMA_VERSION
            or run.deployment_identity_status != "established"
            or run.deployment_identity is None
            or run.deployment_identity_reason is not None
        ):
            issues.append({"code": "n6_current_verification_scope_invalid"})
        if not run.cycles or payload.get("positive_gate") != _positive_gate(run):
            issues.append({"code": "n6_current_positive_gate_drift"})
        strangle = run.strangle_receipt
        if (
            payload.get("strangle_receipt") != strangle.model_dump(mode="json")
            or strangle.status == "drift"
            or strangle.production_single_pass_callers
            or strangle.parse_errors
        ):
            issues.append({"code": "n6_current_verification_strangle_drift"})
        if strangle.status == "not_established":
            if not _verification_n9_currentness_is_exactly_unappointed(
                currentness,
                recorded_identity_status=run.deployment_identity_status,
                recorded_deployment_identity=run.deployment_identity,
                expected_loaded_deployment_identity=run.deployment_identity,
            ) or strangle != _n6_not_established_strangle_receipt("n6_census_issuer_not_appointed"):
                issues.append({"code": "n6_current_verification_strangle_limitations_invalid"})
            else:
                permitted.extend(
                    [
                        {
                            "code": "strangle_receipt_currentness_not_established",
                            "reason": currentness.reason_code,
                            "census_verdict": currentness.census_verdict,
                            "unresolved_by_construction": currentness.unresolved_by_construction,
                        },
                        # The strict positive gate requires "strangled" even if no
                        # issuer exists. Never waive the same code for actual drift.
                        {"code": "single_pass_fixture_survives_as_production_cycle"},
                    ]
                )
        source = run.source_preservation_receipt
        if (
            source is not None
            and source.status == "not_established"
            and source.run_id == run.run_id
            and source.synthetic is True
            and not source.source_refs
            and not source.issues
            and source.expected_identity_count == source.retained_identity_count == 0
            and source.expected_identity_digest
            == source.retained_identity_digest
            == gy_content_hash([])
            and not run.source_handoff_refs
            and run.source_custody_limitation is None
        ):
            permitted.append(
                {
                    "code": "generation_cycle_source_preservation_not_established",
                    "reason": "not_established",
                }
            )
        for index, raw_receipt in enumerate(run.promotion_port.receipts):
            try:
                receipt = CanonicalPromotionReceipt.model_validate(raw_receipt)
            except (TypeError, ValueError):
                issues.append(
                    {
                        "code": "n6_current_verification_receipt_invalid",
                        "receipt_index": index,
                    }
                )
                continue
            if (
                receipt.promoted
                or receipt.consumer_promotable
                or receipt.non_promotable_reason != "verification_only_replay"
                or receipt.confidence_ledger_projection.authority_provenance != "verification"
                or receipt.confidence_ledger_semantic_projection is None
                or receipt.confidence_ledger_semantic_projection.authority_provenance
                != "verification"
            ):
                issues.append(
                    {
                        "code": "n6_current_verification_authority_boundary_invalid",
                        "receipt_index": index,
                    }
                )
        if not run.promotion_port.receipts:
            issues.append({"code": "n6_current_verification_receipts_missing"})
    for issue in current_owner_report["issues"]:
        if issue in permitted:
            permitted.remove(issue)
        else:
            issues.append(issue)
    return {
        "candidate_validation": {
            "status": "pass" if not issues else "fail",
            "issues": issues,
            "predicate_provenance": "recomputed",
        },
        "existing_current_owner_validation": current_owner_report,
        "scope": "verification_only_current_candidate",
        "authority_provenance": "verification",
        "consumer_promotable": False,
        "historical_equivalence": "not_established",
        "current_run_currentness": (
            currentness.model_dump(mode="json") if currentness is not None else None
        ),
        "current_payload_content_hash": payload.get("contract_content_hash"),
        # Bind the persisted JSON. Model validation can insert defaults that were
        # never part of the producer's published run.
        "current_run_ref": gy_content_hash(payload["generation_cycle_run"]) if run else None,
        "typed_strangle_limitation": (
            {
                "status": run.strangle_receipt.status,
                "source_state": run.strangle_receipt.source_state,
                "limitation_refs": list(run.strangle_receipt.limitation_refs),
                "production_single_pass_callers": list(
                    run.strangle_receipt.production_single_pass_callers
                ),
                "parse_errors": list(run.strangle_receipt.parse_errors),
            }
            if run is not None
            else None
        ),
    }
