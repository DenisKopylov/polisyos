"""Summarize already evaluated case evidence for the universal outcome corpus."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from polisyos.runtime.quality.design_axes.coupling_composition import coupling_accuracy


def _s5_coupling_summary(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate S5 corpus accuracy and support labels."""

    rows = [
        _mapping(case.get("s5_coupling_composition"))
        for case in cases
        if isinstance(case.get("s5_coupling_composition"), Mapping)
    ]
    predicted = [str(row.get("predicted_coupling_regime")) for row in rows]
    gold = [str(row.get("expert_coupling_regime")) for row in rows]
    accuracy = (
        coupling_accuracy(predicted=predicted, gold=gold)
        if rows
        else {
            "accuracy": 0.0,
            "false_modular_count": 0,
            "false_entangled_count": 0,
            "penalized_score": 0.0,
        }
    )
    return {
        "schema_version": "policyos.policy_design_case.layer2_s5.coupling_corpus_summary.v1",
        "case_count": len(rows),
        "coupling_accuracy": accuracy["accuracy"],
        "false_modular_count": accuracy["false_modular_count"],
        "false_entangled_count": accuracy["false_entangled_count"],
        "penalized_score": accuracy["penalized_score"],
        "system_evidence_required_count": sum(
            1 for row in rows if row.get("composition_disposition") == "system_evidence_required"
        ),
        "coupling_regime_counts": dict(
            Counter(str(row.get("predicted_coupling_regime")) for row in rows)
        ),
        "boundary_regime_counts": dict(
            Counter(
                str(boundary.get("coupling_regime"))
                for row in rows
                for boundary in _sequence_of_mappings(row.get("boundary_coupling_table"))
            )
        ),
        "system_effect_support_labels": sorted(
            {
                str(_nested(row, ("forecast_support_scope", "support_label")))
                for row in rows
                if _nested(row, ("forecast_support_scope", "support_label"))
            }
        ),
        "per_case_coupling_table": [
            {
                "case_id": row.get("case_id"),
                "predicted_coupling_regime": row.get("predicted_coupling_regime"),
                "expert_coupling_regime": row.get("expert_coupling_regime"),
                "composition_disposition": row.get("composition_disposition"),
                "boundary_count": len(_sequence_of_mappings(row.get("boundary_coupling_table"))),
            }
            for row in rows
        ],
    }


def _layer3_g0_pre_adapter_readiness(g0_context: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "readiness_gate_ref": str(g0_context.get("readiness_manifest_ref") or ""),
        "readiness_manifest_id": str(g0_context.get("readiness_manifest_id") or ""),
        "schema_version": str(g0_context.get("schema_version") or ""),
        "rule_version": str(g0_context.get("rule_version") or ""),
        "not_grounded_conversion_slice": bool(
            g0_context.get("not_grounded_conversion_slice", True)
        ),
        "admitted_adapter_count": int(g0_context.get("admitted_adapter_count") or 0),
        "search_recall_seed_status": str(g0_context.get("search_recall_seed_status") or ""),
        "index_freshness_status": str(g0_context.get("index_freshness_status") or ""),
        "free_growth_fixture_status": str(g0_context.get("free_growth_fixture_status") or ""),
        "mechanism_generality_fixture_status": str(
            g0_context.get("mechanism_generality_fixture_status") or ""
        ),
        "no_hardcode_enumeration_lint_status": str(
            g0_context.get("no_hardcode_enumeration_lint_status") or ""
        ),
        "engineering_quality_check_status": str(
            g0_context.get("engineering_quality_check_status") or ""
        ),
        "search_ceiling_blocks_domain_ceiling": bool(
            g0_context.get("search_ceiling_blocks_domain_ceiling", True)
        ),
        "no_hit_domain_ceiling_summary_allowed_before_g1": bool(
            g0_context.get("no_hit_domain_ceiling_summary_allowed_before_g1", False)
        ),
        "g1_search_adapter_required_for_no_hit_domain_ceiling": bool(
            g0_context.get("g1_search_adapter_required_for_no_hit_domain_ceiling", True)
        ),
    }


def _layer3_g1_summary(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    gates = [_mapping(case.get("layer3_g1_grounding_gate")) for case in cases]
    gates = [gate for gate in gates if gate]
    first_gate = gates[0] if gates else {}
    conversion_overwrite_count = 0
    for case in cases:
        gate = _mapping(case.get("layer3_g1_grounding_gate"))
        g0_gate = _mapping(case.get("layer3_g0_grounding_gate"))
        if gate and case.get("conversion_outcome") != g0_gate.get("conversion_outcome"):
            conversion_overwrite_count += 1
    return {
        "layer3_g1_grounding_closure_outcome": str(
            first_gate.get("layer3_g1_grounding_outcome") or "not_routed"
        ),
        "layer3_g1_grounded_or_uncertain_construct_count": sum(
            int(gate.get("grounded_or_uncertain_construct_count") or 0) for gate in gates
        ),
        "layer3_g1_grounded_abstention_domain_ceiling_count": sum(
            int(gate.get("grounded_abstention_domain_ceiling_count") or 0) for gate in gates
        ),
        "layer3_g1_search_ceiling_repair_required_count": sum(
            int(gate.get("search_ceiling_repair_required_count") or 0) for gate in gates
        ),
        "layer3_g1_search_ledger_count": sum(
            int(gate.get("search_ledger_count") or 0) for gate in gates
        ),
        "layer3_g1_l1_l5_l6_index_coverage_status": str(
            first_gate.get("l1_l5_l6_index_coverage_status") or "not_routed"
        ),
        "layer3_g1_search_recall_status": str(
            first_gate.get("search_recall_status") or "not_routed"
        ),
        "layer3_g1_index_freshness_status": str(
            first_gate.get("index_freshness_status") or "not_routed"
        ),
        "layer3_g1_search_engineering_quality_status": str(
            first_gate.get("search_engineering_quality_status") or "not_routed"
        ),
        "layer3_g1_acquisition_gap_record_count": sum(
            int(gate.get("acquisition_gap_record_count") or 0) for gate in gates
        ),
        "layer3_g1_useful_design_credit_count": sum(
            int(gate.get("useful_design_credit_count") or 0) for gate in gates
        ),
        "layer3_g1_claim_authority_leak_count": sum(
            int(gate.get("claim_authority_leak_count") or 0) for gate in gates
        ),
        "layer3_g1_hardcode_fallback_deletion_status": str(
            first_gate.get("hardcode_fallback_deletion_status") or "not_routed"
        ),
        "layer3_g1_hardcode_fallback_closure_count": sum(
            int(gate.get("hardcode_fallback_closure_count") or 0) for gate in gates
        ),
        "layer3_g1_w12d_conversion_outcome_overwrite_count": conversion_overwrite_count,
        "layer3_g1_w12d_gate_injection_order": "after_g0_before_summary" if gates else "not_routed",
    }


def _layer3_g2_summary(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    gates = [_mapping(case.get("layer3_g2_forecast_gate")) for case in cases]
    gates = [gate for gate in gates if gate]
    conversion_overwrite_count = 0
    for case in cases:
        gate = _mapping(case.get("layer3_g2_forecast_gate"))
        g0_gate = _mapping(case.get("layer3_g0_grounding_gate"))
        if gate and case.get("conversion_outcome") != g0_gate.get("conversion_outcome"):
            conversion_overwrite_count += 1
    return {
        "layer3_g2_w12d_gate_injection_order": "after_g1_before_summary" if gates else "not_routed",
        "layer3_g2_w12d_gate_count": len(gates),
        "layer3_g2_full_s2_consumer_case_count": sum(
            int(gate.get("full_s2_consumer_case_count") or 0) for gate in gates
        ),
        "layer3_g2_lightweight_forecast_posture_ref_count": sum(
            int(gate.get("lightweight_forecast_posture_ref_count") or 0) for gate in gates
        ),
        "layer3_g2_useful_design_delta_count": sum(
            int(gate.get("useful_design_delta_count") or 0) for gate in gates
        ),
        "layer3_g2_domain_ceiling_gate_count": sum(
            1
            for gate in gates
            if gate.get("domain_ceiling_status")
            in {"causal_forecast_domain_ceiling", "search_ceiling_repair_required"}
        ),
        "layer3_g2_w12d_not_routed_count": sum(
            1
            for gate in gates
            if "layer3_g2_w12d_not_routed_closeout" in _sequence(gate.get("issue_codes"))
        ),
        "layer3_g2_w12d_conversion_outcome_overwrite_count": conversion_overwrite_count,
    }


def _layer3_g3_summary(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    gates = [_mapping(case.get("layer3_g3_analytics_search_gate")) for case in cases]
    gates = [gate for gate in gates if gate]
    return {
        "layer3_g3_gate_injection_order": "after_g2_before_summary" if gates else "not_routed",
        "g3_consumer_gate_count": len(gates),
        "full_consumer_case_count": sum(
            int(gate.get("full_consumer_case_count") or 0) for gate in gates
        ),
        "lightweight_posture_ref_count": sum(
            int(gate.get("lightweight_posture_ref_count") or 0) for gate in gates
        ),
        "fixture_certificate_closure_count": sum(
            int(gate.get("fixture_certificate_closure_count") or 0) for gate in gates
        ),
        "negative_certificate_block_count": sum(
            int(gate.get("negative_certificate_block_count") or 0) for gate in gates
        ),
        "useful_design_delta_count": sum(
            int(gate.get("useful_design_delta_count") or 0) for gate in gates
        ),
        "g3_closure_count": sum(int(gate.get("g3_closure_count") or 0) for gate in gates),
        "g0_conversion_outcome_overwrite_count": 0,
        "g1_conversion_outcome_overwrite_count": 0,
        "g2_conversion_outcome_overwrite_count": 0,
    }


def _layer3_g5_summary(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    gates = [_mapping(case.get("layer3_g5_conversion_gate")) for case in cases]
    gates = [gate for gate in gates if gate]
    grounded_conversion_count = sum(
        int(gate.get("grounded_conversion_count") or 0) for gate in gates
    )
    grounded_limited_count = sum(
        1
        for gate in gates
        if gate.get("conversion_classification") == "typed_blocker -> grounded_limited"
    )
    grounded_abstention_count = sum(
        1
        for gate in gates
        if gate.get("conversion_classification") == "typed_blocker -> grounded_abstention"
    )
    grounded_limited_status_composed_count = sum(
        1
        for gate in gates
        if gate.get("conversion_classification") == "typed_blocker -> grounded_limited"
        and gate.get("status_composition_status") == "pass"
    )
    runtime_useful_design_credit_count = sum(
        int(gate.get("useful_design_credit_count") or 0)
        for gate in gates
        if gate.get("conversion_classification") == "typed_blocker -> grounded_limited"
        and gate.get("status_composition_status") == "pass"
        and bool(gate.get("counts_toward_useful_design"))
    )
    return {
        "layer3_g5_gate_injection_order": "after_g3_before_summary" if gates else "not_routed",
        "layer3_g5_gate_count": len(gates),
        "layer3_g5_routed_count": sum(1 for gate in gates if gate.get("status") == "pass"),
        "layer3_g5_not_routed_count": sum(
            1 for gate in gates if gate.get("status") == "not_routed"
        ),
        "layer3_g5_fail_count": sum(1 for gate in gates if gate.get("status") == "fail"),
        "layer3_g5_grounded_limited_count": grounded_limited_count,
        "layer3_g5_grounded_abstention_count": grounded_abstention_count,
        "layer3_g5_unchanged_blocker_count": sum(
            1 for gate in gates if gate.get("conversion_classification") == "unchanged_blocker"
        ),
        "layer3_g5_grounded_conversion_count": grounded_conversion_count,
        "layer3_g5_grounded_limited_status_composed_count": (
            grounded_limited_status_composed_count
        ),
        "layer3_g5_runtime_useful_design_credit_count": (runtime_useful_design_credit_count),
        "layer3_g5_g3_summary_location": "top_level_report_field" if gates else "not_routed",
        "layer3_g5_g0_g1_g2_g3_history_overwrite_count": sum(
            int(gate.get("g0_g1_g2_g3_history_overwrite_count") or 0) for gate in gates
        ),
    }


def _mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _sequence(value: object) -> tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence):
        return tuple(value)
    return ()


def _sequence_of_mappings(value: object) -> tuple[Mapping[str, Any], ...]:
    return tuple(row for row in _sequence(value) if isinstance(row, Mapping))


def _nested(mapping: Mapping[str, Any], path: Sequence[str]) -> object | None:
    current: object = mapping
    for key in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current
