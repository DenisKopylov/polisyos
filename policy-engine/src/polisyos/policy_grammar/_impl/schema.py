"""Input and artifact models for the universal policy grammar compiler."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

import polisyos.scientist.policy_design as policy_design
from polisyos.core import artifacts, contracts
from polisyos.ir import PolicyProgram
from polisyos.ir.governance import PolicySpec, ProblemDomain, ProblemFrame
from polisyos.ir.loading import PortfolioResourcePlan

from .mechanisms import MechanismCandidateRegistry

ArtifactRef = artifacts.ArtifactRef
PolicyCandidateSchema = policy_design.PolicyCandidateSchema
UniversalAuthorityProfile = contracts.UniversalAuthorityProfile
UniversalPolicyDesignCase = contracts.UniversalPolicyDesignCase
UniversalPolicyFacetName = contracts.UniversalPolicyFacetName


class PolicyProgramBinding(BaseModel):
    """Bind a part interpretation to the exact declared source program."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    program_id: str = Field(min_length=1)
    part_id: str = Field(min_length=1)
    program_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    registry_sha256: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )


class PolicyGrammarIntent(BaseModel):
    """Policy intent accepted by the deterministic W6.A compiler."""

    model_config = ConfigDict(extra="forbid")

    intent_id: str = Field(min_length=1)
    text: str | None = Field(default=None, min_length=1)
    domain: ProblemDomain | None = None
    problem_frame: ProblemFrame | None = None
    policy_spec: PolicySpec | None = None
    candidate: PolicyCandidateSchema | None = None
    mechanism_registry: MechanismCandidateRegistry | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    mechanism_ref: str | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )
    program_binding: PolicyProgramBinding | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @classmethod
    def from_problem_policy(
        cls,
        *,
        intent_id: str,
        problem_frame: ProblemFrame,
        policy_spec: PolicySpec,
        candidate: PolicyCandidateSchema | None = None,
    ) -> PolicyGrammarIntent:
        """Build an intent from existing Trinity policy-design contracts."""
        text_parts = [
            problem_frame.narrative or "",
            policy_spec.description or "",
            " ".join(policy_spec.labels),
            " ".join(intervention.kind for intervention in policy_spec.interventions),
            " ".join(
                intervention.target_population_type or ""
                for intervention in policy_spec.interventions
            ),
            " ".join(
                region
                for intervention in policy_spec.interventions
                for region in intervention.target_region_ids
            ),
        ]
        text = " ".join(part for part in text_parts if part).strip() or None
        return cls(
            intent_id=intent_id,
            text=text,
            domain=problem_frame.domain,
            problem_frame=problem_frame,
            policy_spec=policy_spec,
            candidate=candidate,
        )

    @model_validator(mode="after")
    def _validate_source(self) -> PolicyGrammarIntent:
        if self.text is None and self.problem_frame is None and self.policy_spec is None:
            raise ValueError("policy grammar intent requires text, ProblemFrame, or PolicySpec")
        if self.mechanism_ref is not None:
            if self.mechanism_registry is None:
                raise ValueError("mechanism_ref requires a registry snapshot")
            if self.policy_spec is not None and len(self.policy_spec.interventions) != 1:
                raise ValueError("mechanism_ref is only valid for a single action")
            if self.policy_spec is not None:
                kind = self.policy_spec.interventions[0].kind
                selected = self.mechanism_registry.resolve(self.mechanism_ref)
                if kind != self.mechanism_ref and (
                    selected is None or selected != self.mechanism_registry.resolve(kind)
                ):
                    raise ValueError("mechanism_ref does not identify the action's mechanism")
        return self


class PolicyGrammarConceptSpineRefs(BaseModel):
    """Concept-spine and jurisdiction refs consumed by the compiler."""

    model_config = ConfigDict(extra="forbid")

    concept_spine_ref: str = Field(min_length=1)
    jurisdiction_spine_ref: str = Field(min_length=1)
    canonical_concept_refs: tuple[str, ...] = Field(default=())
    facet_concept_refs: Mapping[UniversalPolicyFacetName, tuple[str, ...]] = Field(
        default_factory=dict
    )

    @field_validator("canonical_concept_refs")
    @classmethod
    def _validate_canonical_refs(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_ref_tuple(values)

    @field_validator("facet_concept_refs")
    @classmethod
    def _validate_facet_refs(
        cls,
        values: Mapping[UniversalPolicyFacetName, tuple[str, ...]],
    ) -> Mapping[UniversalPolicyFacetName, tuple[str, ...]]:
        return {key: _clean_ref_tuple(refs) for key, refs in values.items()}

    def refs_for(self, facet_name: UniversalPolicyFacetName) -> tuple[str, ...]:
        """Return concept refs for one facet, falling back to canonical refs."""
        return tuple(self.facet_concept_refs.get(facet_name, ())) or self.canonical_concept_refs


class CompiledUniversalPolicyDesignCaseArtifact(BaseModel):
    """Persisted W6.A artifact handle and validated compiled case."""

    model_config = ConfigDict(extra="forbid")

    case: UniversalPolicyDesignCase
    artifact_ref: ArtifactRef


class PolicyProgramPartArtifact(BaseModel):
    """A compiled grammar case for one source-bound program part."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    part_id: str = Field(min_length=1)
    case_ref: ArtifactRef


class PolicyProgramResourceAssessment(BaseModel):
    """Assessment of declared resource inputs, without institutional authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["valid", "invalid", "not_established"]
    reason: str | None = None
    resource_ref: str | None = None
    period_index: int | None = None
    shortage: Decimal | None = None
    arithmetic_digits_required: int | None = None
    arithmetic_digit_budget: int | None = None


class PolicyProgramGrammarManifest(BaseModel):
    """Persisted program and independently retrievable grammar-part references."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[
        "policyos.policy_program_grammar.v1",
        "policyos.policy_program_grammar.v2",
        "policyos.policy_program_grammar.v3",
    ] = "policyos.policy_program_grammar.v1"
    program_ref: ArtifactRef
    program_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    authority_profile: UniversalAuthorityProfile
    concept_spine_refs: PolicyGrammarConceptSpineRefs
    mechanism_registry: MechanismCandidateRegistry | None = None
    resource_plan: PortfolioResourcePlan | None = None
    resource_limit: dict[str, JsonValue] | None = None
    resource_assessment: PolicyProgramResourceAssessment | None = None
    parts: tuple[PolicyProgramPartArtifact, ...] = Field(min_length=1)
    status: Literal["candidate_unverified", "blocked"]


class CompiledPolicyProgramArtifact(BaseModel):
    """The persisted program grammar manifest and its artifact reference."""

    model_config = ConfigDict(extra="forbid")

    manifest: PolicyProgramGrammarManifest
    artifact_ref: ArtifactRef


class ReadPolicyProgramPart(BaseModel):
    """A verified source-bound program part and its grammar candidate."""

    model_config = ConfigDict(extra="forbid")

    part_id: str = Field(min_length=1)
    case: UniversalPolicyDesignCase
    historical_authority_status: Literal["not_established"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ReadPolicyProgram(BaseModel):
    """Readback of a linked policy and all of its bound part candidates."""

    model_config = ConfigDict(extra="forbid")

    program: PolicyProgram
    manifest: PolicyProgramGrammarManifest
    parts: tuple[ReadPolicyProgramPart, ...]


def authority_profile_from_mapping(payload: Mapping[str, Any]) -> UniversalAuthorityProfile:
    """Validate a mapping as a universal authority profile."""
    return UniversalAuthorityProfile.model_validate(dict(payload))


def _clean_ref_tuple(values: tuple[str, ...]) -> tuple[str, ...]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
    return tuple(cleaned)


__all__ = [
    "CompiledUniversalPolicyDesignCaseArtifact",
    "PolicyGrammarConceptSpineRefs",
    "PolicyGrammarIntent",
    "authority_profile_from_mapping",
]
