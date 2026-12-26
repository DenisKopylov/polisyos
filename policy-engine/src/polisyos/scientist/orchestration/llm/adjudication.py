"""Deterministic adjudication records for multi-model Scientist variants."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

SCHEMA_VERSION = "policyos.scientist.llm_model_adjudication.v1"
DISAGREEMENT_CODE = "multi_model_policy_disagreement"
ADJUDICATION_CODE = "llm_model_variant_adjudication"


def _to_trimmed_text(value: object) -> str:
    return str(value or "").strip()


def _as_refs(value: object) -> list[str]:
    if isinstance(value, str):
        return [_to_trimmed_text(value)] if _to_trimmed_text(value) else []
    if not isinstance(value, list | tuple | set):
        return []
    refs: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        ref = item.strip()
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def _claim_id(claim: Mapping[str, Any], index: int) -> str:
    return _to_trimmed_text(claim.get("claim_id") or claim.get("id") or f"claim_{index + 1}")


def _claim_text(claim: Mapping[str, Any]) -> str:
    return _to_trimmed_text(claim.get("text") or claim.get("claim") or claim.get("statement"))


def _claim_family(claim: Mapping[str, Any]) -> str:
    raw = (
        claim.get("claim_family")
        or claim.get("family")
        or claim.get("claim_type")
        or claim.get("type")
        or "recommendation"
    )
    token = re.sub(r"[^a-z0-9_]+", "_", _to_trimmed_text(raw).casefold()).strip("_")
    return token or "recommendation"


def _is_major_claim(claim: Mapping[str, Any]) -> bool:
    value = claim.get("major")
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().casefold() not in {"false", "0", "no", "minor"}
    return bool(value)


def _claim_evidence_refs(claim: Mapping[str, Any]) -> list[str]:
    grounding = claim.get("grounding")
    grounding_map = grounding if isinstance(grounding, Mapping) else {}
    refs: list[str] = []
    for source in (claim, grounding_map):
        for key in (
            "data_refs",
            "data_source_refs",
            "source_refs",
            "fabric_refs",
            "data_snapshot_refs",
            "method_refs",
            "foundry_method_refs",
            "analysis_refs",
            "norm_refs",
            "normative_refs",
            "norm_ids",
            "legal_refs",
        ):
            refs.extend(_as_refs(source.get(key)))
    deduped: list[str] = []
    for ref in refs:
        if ref not in deduped:
            deduped.append(ref)
    return deduped


def _recommendation_signature(claim: Mapping[str, Any]) -> str | None:
    if _claim_family(claim) != "recommendation" or not _is_major_claim(claim):
        return None
    action = _to_trimmed_text(
        claim.get("policy_action")
        or claim.get("action")
        or claim.get("intervention")
        or claim.get("intervention_type")
    )
    signature = action or _claim_text(claim)
    return re.sub(r"\s+", " ", signature.casefold()).strip() or None


def _explicit_variant_id(variant: Mapping[str, Any]) -> str:
    value = variant.get("model_variant_id") or variant.get("variant_id")
    return value.strip() if isinstance(value, str) else ""


def _variant_id(variant: Mapping[str, Any], index: int) -> str:
    return _to_trimmed_text(
        variant.get("model_variant_id")
        or variant.get("variant_id")
        or variant.get("model")
        or f"variant_{index + 1}"
    )


def _variant_completion_status(variant: Mapping[str, Any]) -> str:
    """Return whether this roster entry has a completed model-variant run."""
    status = _to_trimmed_text(variant.get("status")).casefold()
    return "complete" if status == "completed" else "incomplete"


def _variant_ref(variant: Mapping[str, Any], index: int) -> dict[str, str]:
    ref: dict[str, str] = {"model_variant_id": _variant_id(variant, index)}
    for key in (
        "model",
        "provider",
        "trinity_bundle_ref",
        "final_policy_claims_ref",
        "policy_grounding_matrix_ref",
    ):
        value = _to_trimmed_text(variant.get(key))
        if value:
            ref[key] = value
    return ref


def _claims_from_variant(variant: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_claims = (
        variant.get("claims") or variant.get("policy_claims") or variant.get("recommendations")
    )
    if raw_claims is None:
        report = variant.get("final_policy_claims")
        if isinstance(report, Mapping):
            raw_claims = report.get("claims")
    if not isinstance(raw_claims, list):
        return []
    return [dict(claim) for claim in raw_claims if isinstance(claim, Mapping)]


def _major_recommendation_summaries(claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for index, claim in enumerate(claims):
        signature = _recommendation_signature(claim)
        if not signature:
            continue
        summaries.append(
            {
                "claim_id": _claim_id(claim, index),
                "text": _claim_text(claim),
                "policy_action": _to_trimmed_text(
                    claim.get("policy_action")
                    or claim.get("action")
                    or claim.get("intervention")
                    or claim.get("intervention_type")
                )
                or None,
                "signature": signature,
                "evidence_refs": _claim_evidence_refs(claim),
            }
        )
    return summaries


def _variant_evidence_refs(claims: list[dict[str, Any]]) -> list[str]:
    refs: list[str] = []
    for claim in claims:
        refs.extend(_claim_evidence_refs(claim))
    deduped: list[str] = []
    for ref in refs:
        if ref not in deduped:
            deduped.append(ref)
    return deduped


def _unsupported_major_claim_ids(claims: list[dict[str, Any]]) -> list[str]:
    unsupported: list[str] = []
    for index, claim in enumerate(claims):
        if not _is_major_claim(claim):
            continue
        if _claim_evidence_refs(claim):
            continue
        unsupported.append(_claim_id(claim, index))
    return unsupported


def _material_disagreements(
    variant_claims: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    variant_id_counts: dict[str, int] = {}
    for index, variant in enumerate(variant_claims):
        variant_id = _variant_id(variant, index)
        variant_id_counts[variant_id] = variant_id_counts.get(variant_id, 0) + 1

    signatures_by_variant: dict[str, list[str]] = {}
    variant_refs: list[dict[str, str]] = []
    variant_id_occurrences: dict[str, int] = {}
    for index, variant in enumerate(variant_claims):
        signatures = [
            str(item.get("signature"))
            for item in variant.get("major_recommendations") or []
            if item.get("signature")
        ]
        signatures = sorted(set(signatures))
        if not signatures:
            continue
        variant_id = _variant_id(variant, index)
        variant_id_occurrences[variant_id] = variant_id_occurrences.get(variant_id, 0) + 1
        comparison_key = (
            f"variant_row_{index + 1}:{variant_id}"
            if variant_id_counts[variant_id] > 1
            else variant_id
        )
        signatures_by_variant[comparison_key] = signatures
        ref_payload = variant.get("variant_ref")
        resolved_ref = (
            dict(ref_payload) if isinstance(ref_payload, Mapping) else _variant_ref(variant, index)
        )
        if variant_id_counts[variant_id] > 1:
            resolved_ref["comparison_key"] = comparison_key
            resolved_ref["duplicate_occurrence"] = str(variant_id_occurrences[variant_id])
        variant_refs.append(resolved_ref)
    if len({tuple(value) for value in signatures_by_variant.values()}) <= 1:
        return []
    return [
        {
            "code": DISAGREEMENT_CODE,
            "severity": "fail",
            "message": (
                "LLM model variants produced materially different major recommendation actions."
            ),
            "variant_refs": variant_refs,
            "variant_signatures": signatures_by_variant,
            "next_action": (
                "Review the adjudication decision, selected variant rationale, "
                "and claim evidence refs before approving serious quality."
            ),
        }
    ]


def build_model_variant_adjudication(
    *,
    variants: list[Mapping[str, Any]],
    selected_variant: Mapping[str, Any],
) -> dict[str, Any]:
    """Build a stable adjudication packet for persisted LLM model variants."""
    selected_variant_id = _variant_id(selected_variant, 0)
    variant_claims: list[dict[str, Any]] = []
    selected_claims: list[dict[str, Any]] = []
    selected_ref: dict[str, str] = {}
    selected_matches = 0
    selected_row: Mapping[str, Any] | None = None
    explicit_roster = bool(variants)
    variant_id_counts: dict[str, int] = {}
    incomplete_variant_ids: list[str] = []

    for index, variant in enumerate(variants):
        claims = _claims_from_variant(variant)
        ref = _variant_ref(variant, index)
        variant_id = ref["model_variant_id"]
        variant_id_counts[variant_id] = variant_id_counts.get(variant_id, 0) + 1
        completion_status = _variant_completion_status(variant)
        if completion_status == "incomplete":
            incomplete_variant_ids.append(variant_id)
        explicit_roster = explicit_roster and bool(_explicit_variant_id(variant))
        if _explicit_variant_id(variant) and _explicit_variant_id(variant) == _explicit_variant_id(
            selected_variant
        ):
            selected_matches += 1
            selected_row = variant
            selected_claims = claims
            selected_ref = ref
        variant_claims.append(
            {
                "model_variant_id": variant_id,
                "model": ref.get("model"),
                "provider": ref.get("provider"),
                "status": variant.get("status"),
                "completion_status": completion_status,
                "verdict": variant.get("verdict"),
                "selected_for_workflow": False,
                "variant_ref": ref,
                "claim_count": len(claims),
                "major_recommendations": _major_recommendation_summaries(claims),
                "evidence_refs": _variant_evidence_refs(claims),
                "unsupported_major_claim_ids": _unsupported_major_claim_ids(claims),
            }
        )

    selected_binding_status = (
        "reconciled"
        if selected_matches == 1
        and variant_id_counts[selected_variant_id] == 1
        and selected_row is not None
        and _variant_completion_status(selected_row) == "complete"
        and _variant_ref(selected_variant, 0) == selected_ref
        and _claims_from_variant(selected_variant) == selected_claims
        and all(
            selected_row.get(key) == selected_variant.get(key)
            for key in (
                "verdict",
                "status",
                "budget_status",
                "trinity_bundle_selected_ref",
                "final_policy_claims_selected_ref",
                "policy_grounding_matrix_selected_ref",
            )
        )
        else "not_established"
    )
    for variant in variant_claims:
        variant["selected_for_workflow"] = (
            selected_binding_status == "reconciled"
            and variant["model_variant_id"] == selected_variant_id
        )
    if selected_binding_status != "reconciled":
        # Do not attach support findings from one arbitrary row to a selection
        # whose roster identity is missing or duplicated.
        selected_claims = []
    duplicate_variant_ids = sorted(
        variant_id for variant_id, count in variant_id_counts.items() if count > 1
    )

    roster_binding = (
        "reconciled" if explicit_roster and not duplicate_variant_ids else "not_established"
    )
    if selected_binding_status != "reconciled":
        selected_ref = {}
    evaluator = (
        _to_trimmed_text(selected_row.get("verdict")).upper()
        if selected_row is not None and selected_binding_status == "reconciled"
        else ""
    )
    evaluation_blocked = evaluator in {"REJECT", "NEEDS_REVISION", "STOP_BUDGET"}

    completed_variant_claims = [
        variant for variant in variant_claims if variant["completion_status"] == "complete"
    ]
    disagreements = _material_disagreements(completed_variant_claims)
    selected_evidence_refs = _variant_evidence_refs(selected_claims)
    selected_unsupported = _unsupported_major_claim_ids(selected_claims)
    disagreement_codes = [item["code"] for item in disagreements]
    support_status = (
        "unsupported_claims_present"
        if selected_unsupported
        else "references_present"
        if any(_is_major_claim(row) for row in selected_claims)
        else "not_established"
    )
    # The evaluator only selects a candidate. This comparison never verifies source truth.
    unresolved = (
        selected_binding_status != "reconciled"
        or roster_binding != "reconciled"
        or support_status == "not_established"
        or evaluator != "APPROVE"
    )
    completion_status = "partial" if not variant_claims or incomplete_variant_ids else "complete"
    composition_status = (
        "contested"
        if disagreements
        else "partial"
        if completion_status == "partial"
        or selected_binding_status != "reconciled"
        or roster_binding != "reconciled"
        else "complete"
    )
    rationale_parts = [
        f"Selected {selected_variant_id} for workflow."
        if selected_binding_status == "reconciled"
        else f"Selection {selected_variant_id} could not be reconciled to exactly one roster entry.",
    ]
    if completion_status == "complete":
        rationale_parts.append("Every rostered model variant completed.")
    else:
        rationale_parts.append("Some rostered model variants did not complete.")
    if disagreements:
        rationale_parts.append("Completed variants disagree on a material recommendation.")
    if selected_evidence_refs:
        rationale_parts.append(
            "Selected claims list evidence references. Their support is not verified here."
        )
    if support_status == "not_established":
        rationale_parts.append("No major claim is bound to an established selection.")
    if evaluator != "APPROVE":
        rationale_parts.append("Evaluator approval is not established.")
    if selected_unsupported:
        rationale_parts.append(
            "Unsupported selected major claims remain blocking in the grounding matrix."
        )
    if duplicate_variant_ids:
        rationale_parts.append("Duplicate model variant identities prevent complete comparison.")
    if selected_binding_status != "reconciled":
        rationale_parts.append(
            "No workflow selection is established until the roster is reconciled."
        )
    decision_status = (
        "not_established"
        if unresolved
        else "partial"
        if completion_status == "partial"
        else "adjudicated"
        if disagreements
        else "selected_without_disagreement"
    )
    next_action = (
        "Reconcile exactly one selected variant with the complete roster before continuing."
        if selected_binding_status != "reconciled" or roster_binding != "reconciled"
        else "Resolve the evaluator outcome before relying on this candidate."
        if evaluator != "APPROVE"
        else "Bind the selected major claims to their sources."
        if support_status == "not_established"
        else "Fix unsupported selected claims before approval."
        if selected_unsupported
        else "Complete or account for every rostered model variant before relying on this comparison."
        if completion_status == "partial"
        else "Review the material recommendation differences and retain their evidence refs."
        if disagreements
        else "Retain this adjudication packet with the final policy quality evidence."
    )
    decision = {
        "code": ADJUDICATION_CODE,
        "decision": "select_variant"
        if selected_binding_status == "reconciled"
        else "withhold_selection",
        "status": decision_status,
        "composition_status": composition_status,
        "variant_completion_status": completion_status,
        "selection_binding_status": selected_binding_status,
        "support_status": support_status,
        "selected_evaluator_outcome": evaluator or None,
        "roster_binding_status": roster_binding,
        "selected_variant_id": selected_variant_id,
        "selected_variant_ref": selected_ref,
        "rationale": " ".join(rationale_parts),
        "evidence_refs": selected_evidence_refs,
        "disagreement_codes": disagreement_codes,
        "unsupported_selected_claim_ids": selected_unsupported,
        "next_action": next_action,
    }
    top_status = (
        "fail"
        if selected_unsupported or evaluation_blocked
        else "not_established"
        if unresolved
        else "partial"
        if completion_status == "partial"
        else "contested"
        if disagreements
        else "pass"
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "status": top_status,
        "composition_status": composition_status,
        "variant_completion_status": completion_status,
        "selection_binding_status": selected_binding_status,
        "decision": decision,
        "support_status": support_status,
        "selected_evaluator_outcome": evaluator or None,
        "roster_binding_status": roster_binding,
        "authority_effect": "none",
        "selected_variant_id": decision["selected_variant_id"],
        "selected_variant_rationale": decision["rationale"],
        "selected_variant_evidence_refs": selected_evidence_refs,
        "variant_claims": variant_claims,
        "incomplete_variant_ids": incomplete_variant_ids,
        "duplicate_variant_ids": duplicate_variant_ids,
        "disagreements": disagreements,
        "summary": {
            "variant_count": len(variant_claims),
            "disagreement_count": len(disagreements),
            "selected_evidence_ref_count": len(selected_evidence_refs),
            "unsupported_selected_claim_count": len(selected_unsupported),
            "incomplete_variant_count": len(incomplete_variant_ids),
            "duplicate_variant_id_count": len(duplicate_variant_ids),
            "selected_variant_match_count": selected_matches,
        },
    }


__all__ = [
    "ADJUDICATION_CODE",
    "DISAGREEMENT_CODE",
    "SCHEMA_VERSION",
    "build_model_variant_adjudication",
]
