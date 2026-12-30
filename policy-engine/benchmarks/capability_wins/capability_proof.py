"""Shared metadata helpers for capability-wins benchmark entrypoints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from benchmarks.reporting import WORKFLOW_LEVELS, dataclasses_to_dict

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from benchmarks.harness import BenchmarkReport


@dataclass(frozen=True)
class CapabilityProofSpec:
    """Canonical proof metadata attached to capability benchmark reports."""

    proof_class: str
    literature_anchor: Mapping[str, Any] | str
    claim_profile_targets: Sequence[str]
    competitor_gap: Sequence[Mapping[str, Any]]
    workflow_levels: Mapping[str, Any]
    evidence_bundle_complete: bool | None = None
    public_claim_eligible: bool | None = None


def make_gap_row(
    competitor: str,
    gap: str,
    *,
    status: str,
    note: str,
    level: str | None = None,
    citation: str | None = None,
) -> dict[str, Any]:
    """Build one machine-readable competitor-gap row."""

    row: dict[str, Any] = {
        "competitor": competitor,
        "gap": gap,
        "status": str(status).upper(),
        "note": note,
    }
    if level is not None:
        row["level"] = level
    if citation is not None:
        row["citation"] = citation
    return row


def build_capability_report_extra(
    report: BenchmarkReport,
    spec: CapabilityProofSpec,
) -> dict[str, Any]:
    """Separate observed case outcomes from unverified workflow assertions.

    The demo specifications supply author declarations. Neither an execution
    count nor a declaration is an independently checked comparator result.
    """
    observations = dataclasses_to_dict(spec.competitor_gap)
    competitors = {str(row.get("competitor") or "unknown") for row in observations}
    matrix = {
        competitor: {
            level: {"status": "unknown", "reason": "Comparator evidence has not been verified."}
            for level in WORKFLOW_LEVELS
        }
        for competitor in sorted(competitors)
    }
    return {
        "proof_class": "capability_gap",
        "literature_anchor": dataclasses_to_dict(spec.literature_anchor),
        "claim_profile_targets": list(spec.claim_profile_targets),
        "declared_proof_class": spec.proof_class,
        "declared_competitor_gap": observations,
        "declared_workflow_verdicts": dataclasses_to_dict(spec.workflow_levels),
        "competitor_gap": matrix,
        "workflow_levels": list(WORKFLOW_LEVELS),
        "workflow_verdicts": dict.fromkeys(WORKFLOW_LEVELS, "UNKNOWN"),
        "evidence_bundle_complete": False,
        "public_claim_eligible": False,
        "release_gate_results": {
            "checks": {
                "control_cases_passed": 0 < report.n_total() == report.n_passed(),
                "claim_evidence_verified": False,
            },
            "passes_all": False,
        },
    }
