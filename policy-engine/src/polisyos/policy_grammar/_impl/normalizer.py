"""Deterministic intent normalization for W6.A grammar compilation."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from polisyos.ir.governance import ProblemDomain
from polisyos.ir.observation import IdentificationMode

if TYPE_CHECKING:
    from polisyos.ir.governance import InterventionSpec

    from .schema import PolicyGrammarIntent

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_QUALIFIED_RENTERS_RE = re.compile(
    r"(?<![a-z0-9_])low[-_\s]+income[-_\s]+renters(?![a-z0-9_])", re.IGNORECASE
)
_ALL_RESIDENTS_PHRASE_RE = re.compile(r"(?<![a-z0-9_])all\s+residents(?![a-z0-9_])", re.IGNORECASE)


class NormalizedPolicyIntent(BaseModel):
    """Normalized, non-authoritative view of a policy intent."""

    model_config = ConfigDict(extra="forbid")
    _has_explicit_all_residents_phrase: bool = PrivateAttr(default=False)
    _has_explicit_all_residents_token: bool = PrivateAttr(default=False)
    _source_segments: tuple[str, ...] = PrivateAttr(default=())

    intent_id: str = Field(min_length=1)
    tokens: tuple[str, ...] = Field(default=())
    narrative_tokens: tuple[str, ...] = Field(default=())
    income_qualified_renters: bool = False
    domain: ProblemDomain | None = None
    intervention_kinds: tuple[str, ...] = Field(default=())
    target_population_terms: tuple[str, ...] = Field(default=())
    target_region_terms: tuple[str, ...] = Field(default=())
    identification_modes: tuple[IdentificationMode, ...] = Field(default=())
    source_contract_refs: tuple[str, ...] = Field(default=())

    @property
    def has_explicit_all_residents_phrase(self) -> bool:
        """Return whether a source text part contained the literal population phrase."""
        return self._has_explicit_all_residents_phrase

    @property
    def has_explicit_all_residents_token(self) -> bool:
        """Return whether a source text part contained the canonical population token."""
        return self._has_explicit_all_residents_token

    @property
    def source_segments(self) -> tuple[str, ...]:
        """Return original narrative parts without merging independent sources."""
        return self._source_segments

    def has_any(self, *needles: str) -> bool:
        """Return whether any normalized token contains one of the provided needles."""
        haystack = " ".join(self.tokens)
        return any(needle in haystack for needle in needles)


def normalize_intent(intent: PolicyGrammarIntent) -> NormalizedPolicyIntent:
    """Normalize free-text and existing policy-design contracts into compiler tokens."""
    text_parts: list[str] = []
    if intent.text:
        text_parts.append(intent.text)
    if intent.problem_frame is not None:
        text_parts.extend(
            [
                intent.problem_frame.problem_id,
                intent.problem_frame.domain.value,
                intent.problem_frame.narrative or "",
                " ".join(intent.problem_frame.labels),
                " ".join(objective.metric_id for objective in intent.problem_frame.objectives),
                " ".join(kpi.metric_id for kpi in intent.problem_frame.kpis),
            ]
        )
    intervention_kinds: list[str] = []
    target_population_terms: list[str] = []
    target_region_terms: list[str] = []
    identification_modes: list[IdentificationMode] = []
    if intent.policy_spec is not None:
        text_parts.extend([intent.policy_spec.policy_id, intent.policy_spec.description or ""])
        for intervention in intent.policy_spec.interventions:
            intervention_kinds.append(intervention.kind)
            text_parts.append(intervention.kind)
            if intervention.target_population_type:
                target_population_terms.append(intervention.target_population_type)
                text_parts.append(intervention.target_population_type)
            target_region_terms.extend(intervention.target_region_ids)
            text_parts.extend(intervention.target_region_ids)
            text_parts.extend(intervention.params.keys())
            if any("budget" in key for key in intervention.params):
                text_parts.append("budget")
            duration_steps = getattr(intervention.schedule, "duration_steps", None)
            if isinstance(duration_steps, int) and duration_steps >= 12:
                text_parts.append("annual")
            if intervention.identification_mode is not None:
                identification_modes.append(intervention.identification_mode)
    if intent.candidate is not None:
        target_population_terms.append(intent.candidate.target_population.population_id)
        text_parts.append(intent.candidate.target_population.population_id)
        text_parts.append(intent.candidate.target_population.description)
        if intent.candidate.target_population.geography:
            target_region_terms.append(intent.candidate.target_population.geography)
            text_parts.append(intent.candidate.target_population.geography)

    tokens = tuple(_TOKEN_RE.findall(" ".join(text_parts).lower().replace("-", "_")))
    phrase_sources = _narrative_sources(intent)
    normalized = NormalizedPolicyIntent(
        intent_id=intent.intent_id,
        tokens=tokens,
        income_qualified_renters=any(
            _QUALIFIED_RENTERS_RE.search(source) for source in phrase_sources
        ),
        narrative_tokens=tuple(
            token
            for source in phrase_sources
            for token in _TOKEN_RE.findall(source.lower().replace("-", "_"))
        ),
        domain=intent.domain or (intent.problem_frame.domain if intent.problem_frame else None),
        intervention_kinds=tuple(_dedupe(intervention_kinds)),
        target_population_terms=tuple(_dedupe(target_population_terms)),
        target_region_terms=tuple(_dedupe(target_region_terms)),
        identification_modes=tuple(_dedupe(identification_modes)),
        source_contract_refs=_source_contract_refs(intent),
    )
    normalized._has_explicit_all_residents_phrase = any(
        _ALL_RESIDENTS_PHRASE_RE.search(source) is not None for source in phrase_sources
    )
    normalized._has_explicit_all_residents_token = any(
        "all_residents" in _TOKEN_RE.findall(source.lower().replace("-", "_"))
        for source in phrase_sources
    )
    normalized._source_segments = phrase_sources
    return normalized


def _narrative_sources(intent: PolicyGrammarIntent) -> tuple[str, ...]:
    """Return original free-text parts without joining adjacent contract fields."""
    sources: list[str] = []
    if intent.text and intent.text != _structured_text_projection(intent):
        sources.append(intent.text)
    if intent.problem_frame is not None:
        if intent.problem_frame.narrative:
            sources.append(intent.problem_frame.narrative)
        sources.extend(intent.problem_frame.labels)
    if intent.policy_spec is not None:
        if intent.policy_spec.description:
            sources.append(intent.policy_spec.description)
        sources.extend(intent.policy_spec.labels)
    if intent.candidate is not None:
        sources.append(intent.candidate.target_population.description)
    return tuple(sources)


def _structured_text_projection(intent: PolicyGrammarIntent) -> str | None:
    """Recreate the factory's combined text so it cannot erase source boundaries."""
    problem_frame = intent.problem_frame
    policy_spec = intent.policy_spec
    if problem_frame is None or policy_spec is None:
        return None
    text_parts = [
        problem_frame.narrative or "",
        policy_spec.description or "",
        " ".join(policy_spec.labels),
        " ".join(intervention.kind for intervention in policy_spec.interventions),
        " ".join(
            intervention.target_population_type or "" for intervention in policy_spec.interventions
        ),
        " ".join(
            region
            for intervention in policy_spec.interventions
            for region in intervention.target_region_ids
        ),
    ]
    return " ".join(part for part in text_parts if part).strip() or None


def normalise_component_intent(
    intent: PolicyGrammarIntent,
    *,
    intervention: InterventionSpec,
) -> NormalizedPolicyIntent:
    """Normalize one explicit action without borrowing another action's scope.

    Shared prose remains declared context, not a component's population,
    instrument, or method evidence. The compound compiler surfaces that limit.
    The existing singleton normalizer still owns the actual facet vocabulary.
    """
    policy = intent.policy_spec
    if policy is None:
        raise ValueError("component normalization requires PolicySpec")
    effective = intervention
    if policy.global_schedule is not None:
        effective = intervention.model_copy(update={"schedule": policy.global_schedule})
    component_policy = policy.model_copy(
        update={
            "policy_id": "component",
            "description": None,
            "labels": [],
            "interventions": [effective],
        }
    )
    component_intent = intent.model_copy(
        update={
            "intent_id": f"{intent.intent_id}:component:{intervention.intervention_id}",
            "text": None,
            "problem_frame": None,
            "candidate": None,
            "policy_spec": component_policy,
        }
    )
    normalized = normalize_intent(component_intent)
    return normalized.model_copy(
        update={
            "source_contract_refs": (
                *normalized.source_contract_refs,
                "polisyos.ir.governance.policy_spec.InterventionSpec",
                f"PolicySpec.interventions:{intervention.intervention_id}",
            )
        }
    )


def _source_contract_refs(intent: PolicyGrammarIntent) -> tuple[str, ...]:
    refs = [
        "polisyos.ir.governance.problem_frame.ProblemFrame",
        "polisyos.ir.governance.problem_frame.ProblemDomain",
        "polisyos.ir.governance.policy_spec.PolicySpec",
        "polisyos.scientist.policy_design.schema.PolicyCandidateSchema",
        "polisyos.scientist.policy_design.critic.ConstraintCritic",
        "polisyos.scientist.evals.challenge_factory.ChallengeClass",
        "polisyos.ir.governance.temporal_logic.TemporalPolicyConstraint",
    ]
    if intent.problem_frame is None:
        refs.append("ProblemFrame:not_provided")
    if intent.policy_spec is None:
        refs.append("PolicySpec:not_provided")
    if intent.candidate is None:
        refs.append("PolicyCandidateSchema:not_provided")
    return tuple(refs)


def _dedupe[T](values: list[T]) -> list[T]:
    deduped: list[T] = []
    for value in values:
        if value in deduped:
            continue
        deduped.append(value)
    return deduped


__all__ = ["NormalizedPolicyIntent", "normalise_component_intent", "normalize_intent"]
