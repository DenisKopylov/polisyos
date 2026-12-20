"""Candidate temporal probes for the Layer 3 GY knowledge substrate."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from polisyos.data_forge.domains.legal.source_relation import (
    LegalSourceRelationVerificationMissingError,
    current_legal_source_relation_disposition,
)

if TYPE_CHECKING:
    from polisyos.lex.knowledge.store import LegalKnowledgeStore

L3_AMENDMENT_ID = "17bd5016053d883db190603c"
L3_LINEAGE_DOC_FAMILY_ID = "05640c577d76bebf85"
L3_LINEAGE_METRIC = "днів"
L3_LINEAGE_OLD_THRESHOLD_ID = "2a516f4ad0a279af6cbc19cd"
L3_SUPERSEDED_THRESHOLD_ID = "9d73aecb2a07e040897f34bf"
L3_SUPERSEDED_AMENDMENT_ID = "bc9fb973e424dc841aa7487b"


def _run_l3_authority_query(
    query: Callable[[], Any],
) -> tuple[Any | None, dict[str, str] | None]:
    try:
        return query(), None
    except LegalSourceRelationVerificationMissingError as exc:
        refusal = exc.refusal.to_payload()
        expected_refusal = current_legal_source_relation_disposition().refusal.to_payload()
        if refusal != expected_refusal:
            raise
        return None, refusal


def _temporal_probe_report(lex: LegalKnowledgeStore) -> dict[str, Any]:
    before, before_refusal = _run_l3_authority_query(
        lambda: lex.resolve_amendment_temporal_competence(
            amendment_id=L3_AMENDMENT_ID,
            as_of="2016-12-31",
        )
    )
    after, after_refusal = _run_l3_authority_query(
        lambda: lex.resolve_amendment_temporal_competence(
            amendment_id=L3_AMENDMENT_ID,
            as_of="2017-01-02",
        )
    )
    lineage_old_mid, lineage_old_refusal = _run_l3_authority_query(
        lambda: lex.resolve_threshold_temporal_competence(
            threshold_id=L3_LINEAGE_OLD_THRESHOLD_ID,
            as_of="2000-01-01",
        )
    )
    lineage_mid_threshold, lineage_threshold_refusal = _run_l3_authority_query(
        lambda: lex.resolve_rule_threshold(
            metric=L3_LINEAGE_METRIC,
            doc_family_id=L3_LINEAGE_DOC_FAMILY_ID,
            as_of="2021-12-01",
        )
    )
    if lineage_mid_threshold is not None:
        lineage_mid_status, lineage_status_refusal = _run_l3_authority_query(
            lambda: lex.resolve_threshold_temporal_competence(
                threshold_id=lineage_mid_threshold.threshold_id,
                as_of="2021-12-01",
            )
        )
    else:
        lineage_mid_status, lineage_status_refusal = None, None
    superseded_threshold, superseded_threshold_refusal = _run_l3_authority_query(
        lambda: lex.resolve_threshold_temporal_competence(
            threshold_id=L3_SUPERSEDED_THRESHOLD_ID,
            as_of="2036-12-31",
        )
    )
    superseded_amendment, superseded_amendment_refusal = _run_l3_authority_query(
        lambda: lex.resolve_amendment_temporal_competence(
            amendment_id=L3_SUPERSEDED_AMENDMENT_ID,
            as_of="2036-12-31",
        )
    )
    refusals = {
        "before": before_refusal,
        "after": after_refusal,
        "lineage_old_mid": lineage_old_refusal,
        "lineage_mid_threshold": lineage_threshold_refusal,
        "lineage_mid_status": lineage_status_refusal,
        "superseded_threshold": superseded_threshold_refusal,
        "superseded_amendment": superseded_amendment_refusal,
    }
    blocked = {name: refusal for name, refusal in refusals.items() if refusal is not None}

    def _observed(value: Any, refusal: dict[str, str] | None) -> Any:
        if refusal is not None:
            return {"owner_refusal": refusal}
        if value is None:
            return None
        return value.model_dump(mode="json")

    detail = {
        "before": _observed(before, before_refusal),
        "after": _observed(after, after_refusal),
        "lineage_old_mid": _observed(lineage_old_mid, lineage_old_refusal),
        "lineage_mid_threshold": _observed(lineage_mid_threshold, lineage_threshold_refusal),
        "lineage_mid_status": _observed(lineage_mid_status, lineage_status_refusal),
        "superseded_threshold": _observed(superseded_threshold, superseded_threshold_refusal),
        "superseded_amendment": _observed(superseded_amendment, superseded_amendment_refusal),
        "unresolved_probes": [
            *blocked,
            *(
                ["lineage_mid_status"]
                if lineage_mid_threshold is None and lineage_threshold_refusal is not None
                else []
            ),
        ],
        "authority_evidence": "not_established",
        "interpretation": "candidate_structural_temporal_mechanics_only",
    }
    if blocked:
        return {
            "status": "blocked",
            "actual": "blocked_by_legal_source_relation_verification_missing",
            "detail": {**detail, "owner_refusals": blocked},
        }

    temporal_ok = (
        before.status == "not_yet_in_force"
        and after.status == "in_force"
        and before.effective_from == after.effective_from == "2017-01-01"
        and lineage_old_mid.status == "in_force"
        and lineage_mid_threshold is not None
        and lineage_mid_threshold.doc_family_id == L3_LINEAGE_DOC_FAMILY_ID
        and lineage_mid_status is not None
        and lineage_mid_status.status == "in_force"
        and superseded_threshold.status == "stale"
        and superseded_amendment.status == "stale"
    )
    return {
        "status": "pass" if temporal_ok else "fail",
        "actual": "effective_from_and_lineage_supersession"
        if temporal_ok
        else "latest_or_one_row_only",
        "detail": detail,
    }
