"""Response parsing helpers for the multipass drafter.

These are mixed into ``MultiPassLLMDrafter`` via the
``_DrafterParsingMixin`` helper base class.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from json import JSONDecodeError

from pydantic import ValidationError

from polisyos.common.serialization import extract_llm_json_object
from polisyos.scientist.agent.protocols import DraftResult

from .drafter_models import (
    FindingCategory,
    FindingSeverity,
    PassFinding,
    _ConsolidationPayload,
    _CritiquePayload,
)

__all__ = ["_DrafterParsingMixin"]


class _DrafterParsingMixin:
    """Critique and consolidation response parsing."""

    # ------------------------------------------------------------------
    # Critique payload parsing
    # ------------------------------------------------------------------

    def _parse_findings(
        self,
        raw_response: str,
        *,
        pass_name: str,
    ) -> tuple[list[PassFinding], float | None, bool]:
        findings, confidence_adjustment, parse_ok, _verification_code = (
            self._parse_critique_payload(
                raw_response,
                pass_name=pass_name,
            )
        )
        return findings, confidence_adjustment, parse_ok

    def _parse_critique_payload(
        self,
        raw_response: str,
        *,
        pass_name: str,
    ) -> tuple[list[PassFinding], float | None, bool, str | None]:
        try:
            payload = _CritiquePayload.model_validate(extract_llm_json_object(raw_response))
        except (JSONDecodeError, ValidationError):
            return [], None, False, None

        findings: list[PassFinding] = []
        for idx, item in enumerate(payload.findings):
            category = self._parse_category(item.category)
            severity = self._parse_severity(item.severity)
            findings.append(
                PassFinding(
                    finding_id=f"{pass_name}_{idx}",
                    category=category,
                    severity=severity,
                    description=item.description.strip(),
                    suggested_fix=item.suggested_fix.strip(),
                    affected_intervention=item.affected_intervention,
                    anchor=item.anchor,
                    source_pass=pass_name,
                )
            )
        verification_code = payload.verification_code.strip() if payload.verification_code else None
        if verification_code == "":
            verification_code = None
        return findings, payload.confidence_adjustment, True, verification_code

    # ------------------------------------------------------------------
    # Consolidation payload parsing
    # ------------------------------------------------------------------

    def _parse_consolidated_draft(
        self,
        *,
        raw_response: str,
        original: DraftResult,
    ) -> tuple[DraftResult, bool]:
        try:
            payload = _ConsolidationPayload.model_validate(extract_llm_json_object(raw_response))
        except (JSONDecodeError, ValidationError):
            return original, False

        proposal = original.composition_proposal
        if proposal is not None and "interventions" in payload.model_fields_set:
            observed_ids = tuple(
                item.get("intervention_id") if isinstance(item, dict) else None
                for item in payload.interventions
            )
            if (
                any(not isinstance(value, str) or not value for value in observed_ids)
                or len(observed_ids) != len(set(observed_ids))
                or (proposal.status == "candidate_relation" and observed_ids != proposal.member_ids)
                or (
                    proposal.status != "candidate_relation"
                    and proposal.member_ids
                    and not set(proposal.member_ids).issubset(observed_ids)
                )
            ):
                return original, False

        return (
            replace(
                original,
                draft_id=f"{original.draft_id}_mp",
                narrative=(
                    payload.narrative
                    if "narrative" in payload.model_fields_set
                    else original.narrative
                ),
                interventions=(
                    payload.interventions
                    if "interventions" in payload.model_fields_set
                    else original.interventions
                ),
                rationale=(
                    payload.rationale
                    if "rationale" in payload.model_fields_set
                    else original.rationale
                ),
                confidence=payload.confidence
                if payload.confidence is not None
                else original.confidence,
                alternatives_considered=(
                    payload.alternatives_considered
                    if "alternatives_considered" in payload.model_fields_set
                    else original.alternatives_considered
                ),
                raw_llm_response=raw_response,
                created_at=datetime.now(UTC),
                confidence_status=(
                    "candidate_self_assessment"
                    if payload.confidence is not None
                    and (
                        original.confidence_status != "not_established"
                        or original.convergence_state is not None
                    )
                    else original.confidence_status
                ),
                confidence_request_ref=None,
                confidence_observation=None,
                convergence_state=(
                    type(original.convergence_state).model_validate(
                        {
                            **original.convergence_state.model_dump(),
                            "observation_status": "not_checked_after_consolidation",
                        }
                    )
                    if original.convergence_state is not None
                    else None
                ),
            ),
            True,
        )

    # ------------------------------------------------------------------
    # Enum parsing helpers
    # ------------------------------------------------------------------

    def _parse_category(self, raw: str) -> FindingCategory:
        normalized = raw.strip().lower()
        try:
            return FindingCategory(normalized)
        except ValueError:
            return FindingCategory.OTHER

    def _parse_severity(self, raw: str) -> FindingSeverity:
        normalized = raw.strip().lower()
        try:
            return FindingSeverity(normalized)
        except ValueError:
            return FindingSeverity.MEDIUM
