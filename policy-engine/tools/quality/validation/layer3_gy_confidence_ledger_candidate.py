"""Verification-only adapter for a current N10 candidate consumed by N11."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tools.quality.validation.check_layer3_gy_confidence_ledger import (
        FrozenConfidenceLedgerContract,
    )
    from tools.quality.validation.substrate_source_context import CandidateSubstrateSourceContext


def build_current_candidate_contract(
    repo_root: Path,
    *,
    n10_candidate_path: Path,
    source_context: CandidateSubstrateSourceContext,
    catalog_path: Path,
    l5_path: Path,
    objective_progress: Callable[[str], None] | None = None,
    retained_scratch_root: Path | None = None,
) -> FrozenConfidenceLedgerContract:
    """Recompute and validate an N11 candidate from one bound current N10 artifact.

    The complete N10 candidate and selected source context are consumed by the
    current N10 owner, N13B owner, and N11 owner projection. The candidate path
    bypasses the shared owner cache; this in-memory result is not written to the
    frozen generated artifact.

    Args:
        repo_root: Policy Engine checkout root.
        n10_candidate_path: Complete N10 candidate inside the selected workspace.
        source_context: Current data owner and disjoint workspace binding.
        catalog_path: N13B epoch-zero baseline catalog.
        l5_path: Current L5 measurement registry.
        objective_progress: Optional callback for owner recomputation milestones.
        retained_scratch_root: Optional existing owner scratch directory.

    Returns:
        A fresh verification-only N11 contract derived from the current candidate.

    Raises:
        ValueError: If N10, N13B, N11, source identity, or source-context validation fails.
    """

    from tools.quality.validation.check_layer3_gy_confidence_ledger import (
        build_live_contract,
        validate_payload,
    )

    candidate = build_live_contract(
        repo_root,
        catalog_path=catalog_path,
        l5_path=l5_path,
        objective_progress=objective_progress,
        retained_scratch_root=retained_scratch_root,
        n10_candidate_path=n10_candidate_path,
        source_context=source_context,
    )
    report = validate_payload(candidate, expected=candidate)
    if report["status"] != "pass":
        issue_codes = sorted(
            {
                str(issue.get("code") or "unknown")
                for issue in report["issues"]
                if isinstance(issue, dict)
            }
        )
        raise ValueError("n11_current_candidate_invalid:" + ",".join(issue_codes))
    return candidate
