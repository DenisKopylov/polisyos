"""Runtime compatibility projections for the shared memory-influence contract."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from polisyos.core.contracts.memory_influence import (
    CLAIM_EVIDENCE_SLOT_KEYS,
    CORE_FORBIDDEN_CURRENT_USES,
    FORBIDDEN_MEMORY_KEY_TOKENS,
    MEMORY_FORBIDDEN_CURRENT_USES,
    MEMORY_FUTURE_AUTHORITY_USES,
    MEMORY_INFLUENCE_ADR_REF,
    MEMORY_INFLUENCE_RECORD_KIND,
    MEMORY_INFLUENCE_REF_PREFIXES,
    MEMORY_INFLUENCE_SCHEMA_VERSION,
    MemoryInfluenceRecord,
    _payload_path,
    _payload_provenance_values,
    _ProvenancePayloadError,
    assert_memory_influence_not_claim_evidence,
    build_memory_influence_record,
    is_memory_influence_ref,
)

if TYPE_CHECKING:
    from collections.abc import Mapping


def memory_influence_claim_evidence_issues(
    row: Mapping[str, Any],
    *,
    claim_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return runtime claim-registry issues for memory provenance in a claim."""

    try:
        provenance_values = _payload_provenance_values(row)
    except _ProvenancePayloadError as exc:
        return [
            {
                "code": "memory_influence_payload_provenance_unknown",
                "severity": "fail",
                "layer": "runtime_quality",
                "phase": "balanced_memory_firewall",
                "claim_id": claim_id,
                "evidence_slot": exc.path[0] if exc.path else "$",
                "payload_path": _payload_path(exc.path) if exc.path else "$",
                "unsupported_value_type": exc.value_type,
                "message": (
                    "Memory influence admission cannot classify a non-canonical "
                    "payload value and therefore fails closed."
                ),
                "next_action": (
                    "Resolve the value through the destination contract's canonical "
                    "payload grammar before claim-evidence admission."
                ),
                "authority_boundary": {
                    "adr_ref": MEMORY_INFLUENCE_ADR_REF,
                    "authoritative_for": list(MEMORY_FUTURE_AUTHORITY_USES),
                    "may_not_use_for": list(MEMORY_FORBIDDEN_CURRENT_USES),
                },
            }
        ]

    issues: list[dict[str, Any]] = []
    for path, ref in provenance_values:
        if not is_memory_influence_ref(ref):
            continue
        issues.append(
            {
                "code": "memory_influence_ref_not_admissible_as_claim_evidence",
                "severity": "fail",
                "layer": "runtime_quality",
                "phase": "balanced_memory_firewall",
                "claim_id": claim_id,
                "evidence_slot": path[0],
                "payload_path": _payload_path(path),
                "memory_influence_ref": ref,
                "message": (
                    "Balanced memory influence records may guide future search, "
                    "review, routing, or acquisition, but they cannot satisfy, "
                    "close, support, or refute current-run claim evidence."
                ),
                "next_action": (
                    "Move the memory ref to a memory influence surface and bind "
                    "the claim to current-run producer evidence, typed blockers, "
                    "limitations, or accepted deficits."
                ),
                "authority_boundary": {
                    "adr_ref": MEMORY_INFLUENCE_ADR_REF,
                    "authoritative_for": list(MEMORY_FUTURE_AUTHORITY_USES),
                    "may_not_use_for": list(MEMORY_FORBIDDEN_CURRENT_USES),
                },
            }
        )
    return issues


__all__ = [
    "CLAIM_EVIDENCE_SLOT_KEYS",
    "CORE_FORBIDDEN_CURRENT_USES",
    "FORBIDDEN_MEMORY_KEY_TOKENS",
    "MEMORY_FORBIDDEN_CURRENT_USES",
    "MEMORY_FUTURE_AUTHORITY_USES",
    "MEMORY_INFLUENCE_ADR_REF",
    "MEMORY_INFLUENCE_RECORD_KIND",
    "MEMORY_INFLUENCE_REF_PREFIXES",
    "MEMORY_INFLUENCE_SCHEMA_VERSION",
    "MemoryInfluenceRecord",
    "assert_memory_influence_not_claim_evidence",
    "build_memory_influence_record",
    "is_memory_influence_ref",
    "memory_influence_claim_evidence_issues",
]
