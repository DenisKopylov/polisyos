"""Verification helpers for Scientist deep-research evidence bundles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from polisyos.scholar import validate_web_evidence_source_binding
from polisyos.scientist.evidence.claim_support import validate_claim_support_links
from polisyos.scientist.evidence.safe_fetch import detect_prompt_injection

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.scholar import WebEvidenceBundle


class EvidenceVerificationResult(BaseModel):
    """Machine-readable verification result for WebEvidenceBundle sidecars."""

    model_config = ConfigDict(extra="forbid")

    passed: bool
    violations: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    metadata: dict[str, object] = Field(default_factory=dict)


def verify_web_evidence_bundle(
    bundle: WebEvidenceBundle,
    *,
    cas: ArtifactStore | None = None,
    require_claim_support: bool = False,
) -> EvidenceVerificationResult:
    """Check bundle integrity without doing live web or LLM work."""

    violations: list[str] = []
    warnings: list[str] = []
    source_ids = [source.source_id for source in bundle.sources]
    snippet_ids = [snippet.snippet_id for snippet in bundle.snippets]

    if len(source_ids) != len(set(source_ids)):
        violations.append("duplicate_source_id")
    if len(snippet_ids) != len(set(snippet_ids)):
        violations.append("duplicate_snippet_id")

    source_binding = validate_web_evidence_source_binding(bundle, cas=cas)
    violations.extend(source_binding.violations)
    warnings.extend(source_binding.warnings)
    violations.extend(validate_claim_support_links(bundle))

    scoped = bundle.is_scoped_discovery
    if scoped:
        warnings.append("scoped_discovery_candidate_only")
    if require_claim_support and (
        scoped
        or not any(
            link.snippet_ids
            and link.support_score > 0
            and link.metadata.get("support_status") in {"supported", "weakly_supported"}
            for link in bundle.claim_supports
        )
    ):
        violations.append("claim_support_required")

    safety_event_types = {event.event_type for event in bundle.fetch_safety_events}
    for snippet in bundle.snippets:
        if (
            detect_prompt_injection(snippet.text, url=str(snippet.url))
            and "prompt_injection_suspected" not in safety_event_types
        ):
            warnings.append(f"prompt_injection_text_without_safety_event:{snippet.snippet_id}")

    quality_source_ids = {signal.source_id for signal in bundle.source_quality_signals}
    for source_id in quality_source_ids:
        if source_ids and source_id not in source_ids:
            violations.append(f"quality_signal_missing_source:{source_id}")

    return EvidenceVerificationResult(
        passed=not violations,
        violations=sorted(dict.fromkeys(violations)),
        warnings=sorted(dict.fromkeys(warnings)),
        metadata={
            "source_count": len(bundle.sources),
            "snippet_count": len(bundle.snippets),
            "claim_support_count": 0 if scoped else len(bundle.claim_supports),
            "fetch_safety_event_count": len(bundle.fetch_safety_events),
            "source_quality_signal_count": len(bundle.source_quality_signals),
            "source_binding_status": (
                "verified"
                if bundle.snippets and source_binding.passed
                else "not_established"
                if bundle.snippets
                else "not_applicable"
            ),
        },
    )


def assert_web_evidence_bundle_valid(
    bundle: WebEvidenceBundle,
    *,
    cas: ArtifactStore | None = None,
    require_claim_support: bool = False,
) -> None:
    """Raise ValueError if a bundle fails Scientist evidence verification."""

    result = verify_web_evidence_bundle(
        bundle,
        cas=cas,
        require_claim_support=require_claim_support,
    )
    if not result.passed:
        raise ValueError("; ".join(result.violations))


__all__ = [
    "EvidenceVerificationResult",
    "assert_web_evidence_bundle_valid",
    "verify_web_evidence_bundle",
]
