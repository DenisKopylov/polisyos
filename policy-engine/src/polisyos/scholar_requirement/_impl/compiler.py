"""Compile claim-bound Scholar support requirements for W7.D."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

ScholarPublicationTier = Literal[
    "grey_literature",
    "government_report",
    "working_paper",
    "peer_reviewed",
    "systematic_review",
]
CollapseDimension = Literal[
    "underlying_study_id",
    "dataset_id",
    "author_pool",
    "institution_pool",
    "citation_network",
    "replication_lineage",
]

_SERIOUS_CLAIM_TYPES = frozenset(
    {"causal", "distributional", "welfare", "forecast", "implementation"}
)
_PARTICIPATION_FAMILIES = frozenset(
    {
        "acceptability",
        "legitimacy",
        "lived-experience",
        "objection-dissent",
        "participation",
        "preference",
        "procedural-fairness",
        "public-opinion",
        "public-statement",
        "public-utterance",
        "social-media-opinion",
    }
)
_PARTICIPATION_USES = frozenset(
    {
        "affected-person-preference",
        "community-preference",
        "dissent",
        "existence",
        "legitimacy",
        "population-opinion",
        "population-prevalence",
        "population-support",
        "participation-context",
        "participation-legitimacy",
        "preference",
        "prevalence",
        "public-opinion",
        "public-preference",
        "public-support",
        "qualitative",
        "representative-support",
        "role-feasibility",
        "support-prevalence",
    }
)
_PARTICIPATION_SOURCE_TYPES = frozenset(
    {
        "media",
        "news-media",
        "news-report",
        "press-release",
        "public-statement",
        "public-utterance",
        "social-media",
        "social-media-post",
    }
)


# Keep the selected subset aligned with CapabilityBindingStatus without importing
# runtime capability code into this package and creating a dependency cycle.
_SCHOLAR_SELECTED_CAPABILITY_STATUSES = frozenset(
    {
        "selected_exact",
        "selected_derived",
        "selected_proxy_with_limitation",
        "selected_with_conflict_marker",
        "selected_context_only",
        "selected_simulation_only",
    }
)
_SCHOLAR_SUPPORTED_CAPABILITY_STATUSES = frozenset({"selected_exact", "selected_derived"})


class ScholarDependentCorpusCollapseRule(BaseModel):
    """One rule for collapsing dependent literature into an effective evidence line."""

    model_config = ConfigDict(extra="forbid")

    rule_id: str = Field(min_length=1)
    collapse_on: CollapseDimension
    reason_code: str | None = None
    effective_support_per_cluster: int = Field(default=1, ge=0, le=1)
    description: str | None = None

    @model_validator(mode="after")
    def _default_reason(self) -> ScholarDependentCorpusCollapseRule:
        if self.reason_code is not None:
            return self
        reason = {
            "underlying_study_id": "shared_underlying_study",
            "dataset_id": "shared_dataset",
            "author_pool": "shared_author_pool",
            "institution_pool": "shared_institution_pool",
            "citation_network": "citation_network_dependence",
            "replication_lineage": "shared_replication_lineage",
        }[self.collapse_on]
        self.reason_code = reason
        return self


class ScholarClaimRequirementSeed(BaseModel):
    """Claim-level input seed consumed by the Scholar requirement compiler."""

    model_config = ConfigDict(extra="forbid")

    claim_id: str = Field(min_length=1)
    claim_text: str = Field(min_length=1)
    claim_type: str = "factual"
    claim_family: str | None = None
    claim_use: str | None = None
    authority_level: str | None = None
    population_scope: str = "general_population"
    facet_refs: list[str] = Field(default_factory=list)
    obligation_refs: list[str] = Field(default_factory=list)
    concept_spine_refs: list[str] = Field(default_factory=list)
    authority_profile_refs: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ScholarSupportRequirementSpec(BaseModel):
    """Typed per-claim contract that the Scholar adapter must consume."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["policyos.scholar.support_requirement.v1"] = (
        "policyos.scholar.support_requirement.v1"
    )
    requirement_id: str = Field(min_length=1)
    claim_id: str = Field(min_length=1)
    claim_text: str = Field(min_length=1)
    claim_type: str = "factual"
    claim_family: str | None = None
    claim_use: str | None = None
    authority_level: str = "research"
    population_scope: str = "general_population"
    required_publication_tier: ScholarPublicationTier
    recency_days: int = Field(ge=1, le=3650)
    required_replication_count: int = Field(ge=1, le=20)
    required_independence_breadth: int = Field(ge=1, le=20)
    required_citation_network_depth: int = Field(ge=0, le=10)
    dependent_corpus_collapse_rules: list[ScholarDependentCorpusCollapseRule] = Field(min_length=1)
    participation_like_claim: bool = False
    participation_claim_use_requested: str = "academic_support"
    participation_claim_use_allowed: str = "academic_support"
    authority_boundary: str = "scholar_academic_support_only"
    facet_refs: list[str] = Field(default_factory=list)
    obligation_refs: list[str] = Field(default_factory=list)
    concept_spine_refs: list[str] = Field(default_factory=list)
    authority_profile_refs: list[str] = Field(default_factory=list)
    decision_refs: list[str] = Field(default_factory=lambda: ["ADR-0160", "C13", "C14", "C26"])
    pattern_guards: list[str] = Field(default_factory=lambda: ["P01", "P02", "P10", "P14"])
    rule_version: str = "scholar_support_requirement.v1"
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_participation_boundary(self) -> ScholarSupportRequirementSpec:
        classified_participation = is_participation_like_claim(
            claim_family=self.claim_family,
            claim_use=self.claim_use,
            metadata=self.metadata,
        )
        if classified_participation and not self.participation_like_claim:
            raise ValueError("participation-like Scholar requirements must be classified")
        if self.participation_like_claim:
            if self.participation_claim_use_allowed != "context-only":
                raise ValueError("participation-like Scholar requirements must allow context-only")
            if self.authority_boundary != "academic_publication_not_participation_provenance":
                raise ValueError("participation-like Scholar requirements must preserve ADR-0167")
        return self


def scholar_support_requirement_authority_boundary() -> dict[str, list[str]]:
    """Return the W7.D authority boundary for Scholar requirement artifacts."""

    return {
        "authoritative_for": [
            "scholar_support_requirements",
            "scholar_independence_preconditions",
            "scholar_participation_firewall",
        ],
        "may_not_use_for": [
            "affected_person_representativeness",
            "participation_provenance",
            "legal_authority",
            "source_family_satisfaction",
            "method_validity",
            "closeout_pass",
        ],
    }


def build_scholar_capability_requirement_bindings(
    *,
    scholar_support_requirement_specs: Sequence[ScholarSupportRequirementSpec | Mapping[str, Any]],
    capability_bindings: Sequence[Mapping[str, Any] | object],
) -> dict[str, Any]:
    """Bind Scholar support requirements to construct-linked SKG capabilities.

    Exact requirement and claim bindings take precedence over whole-identifier
    construct matches. A unique selected binding is required; ranking only orders
    diagnostics and never resolves competing selected bindings.
    """

    requirements = normalize_scholar_support_requirement_specs(scholar_support_requirement_specs)
    bindings = [_payload(binding) for binding in capability_bindings]
    ranked_bindings = [
        (_scholar_binding_rank(binding), index, binding) for index, binding in enumerate(bindings)
    ]
    ranked_bindings.sort(
        key=lambda row: (
            row[0],
            _capability_ref(row[2]),
            _to_trimmed_text(row[2].get("binding_id")),
            row[1],
        )
    )
    support_links: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    for requirement in requirements:
        exact_matches: list[tuple[int, dict[str, Any]]] = []
        construct_matches: list[tuple[int, dict[str, Any]]] = []
        scope_conflict_matches: list[tuple[int, dict[str, Any]]] = []
        for _, index, binding in ranked_bindings:
            match_kind = _scholar_binding_match_kind(binding, requirement)
            if match_kind == "exact":
                exact_matches.append((index, binding))
            elif match_kind == "construct":
                construct_matches.append((index, binding))
            elif match_kind == "scope_conflict":
                scope_conflict_matches.append((index, binding))

        if scope_conflict_matches:
            conflicting_refs = sorted(
                ref for _, binding in scope_conflict_matches if (ref := _capability_ref(binding))
            )
            blockers.append(
                {
                    "code": "scholar_capability_binding_scope_conflict",
                    "severity": "fail",
                    "requirement_id": requirement.requirement_id,
                    "claim_id": requirement.claim_id,
                    "capability_refs": conflicting_refs,
                    "observed": "explicit_requirement_and_claim_ids_conflict",
                    "capability_reality_label": "bridge_missing",
                }
            )
            continue

        matched = exact_matches or construct_matches
        if not matched:
            blockers.append(
                {
                    "code": "scholar_capability_binding_missing",
                    "severity": "fail",
                    "requirement_id": requirement.requirement_id,
                    "claim_id": requirement.claim_id,
                    "capability_reality_label": "bridge_missing",
                }
            )
            continue

        matching_basis = "exact" if exact_matches else "construct"
        selected_matches = [
            (index, binding) for index, binding in matched if _scholar_binding_is_selected(binding)
        ]
        if not selected_matches:
            refs = sorted(ref for _, binding in matched if (ref := _capability_ref(binding)))
            blockers.append(
                {
                    "code": "scholar_capability_binding_not_selected",
                    "severity": "fail",
                    "requirement_id": requirement.requirement_id,
                    "claim_id": requirement.claim_id,
                    "matching_basis": matching_basis,
                    "capability_refs": refs,
                    "capability_reality_label": "bridge_missing",
                }
            )
            continue
        if len(selected_matches) > 1:
            selected_refs = sorted(
                _to_trimmed_text(binding.get("selected_capability_ref"))
                for _, binding in selected_matches
            )
            blockers.append(
                {
                    "code": "scholar_capability_binding_ambiguous",
                    "severity": "fail",
                    "requirement_id": requirement.requirement_id,
                    "claim_id": requirement.claim_id,
                    "matching_basis": matching_basis,
                    "capability_refs": selected_refs,
                    "selected_capability_refs": selected_refs,
                    "capability_reality_label": "bridge_missing",
                }
            )
            continue

        selected_index, selected_binding = selected_matches[0]
        alternative_refs = {
            ref
            for index, binding in (*exact_matches, *construct_matches)
            if index != selected_index
            if (ref := _capability_ref(binding))
        }
        alternative_refs.update(_rejected_alternative_refs(selected_binding))
        link, transport_issue, authority_issue = _scholar_support_link_from_capability(
            selected_binding,
            requirement,
            rejected_alternative_refs=sorted(alternative_refs),
        )
        support_links.append(link)
        transport_score = link["transport_score"]
        if authority_issue is not None:
            blockers.append(
                {
                    "code": "scholar_capability_authority_not_admissible",
                    "severity": "fail",
                    "requirement_id": requirement.requirement_id,
                    "claim_id": requirement.claim_id,
                    "capability_ref": link.get("capability_ref"),
                    "observed": authority_issue,
                    "capability_reality_label": "implemented",
                }
            )
        if transport_issue is not None:
            blockers.append(
                {
                    "code": (
                        "scholar_capability_transport_score_provenance_missing"
                        if transport_issue == "provenance_missing"
                        else "scholar_capability_transport_score_unavailable"
                    ),
                    "severity": "fail",
                    "requirement_id": requirement.requirement_id,
                    "claim_id": requirement.claim_id,
                    "capability_ref": link.get("capability_ref"),
                    "construct_ref": link.get("construct_ref"),
                    "observed": transport_issue,
                    "required": "ac_skg_transport_score_refs"
                    if transport_issue == "provenance_missing"
                    else None,
                    "capability_reality_label": "implemented",
                }
            )
        elif transport_score is not None and transport_score < 0.5:
            blockers.append(
                {
                    "code": "scholar_capability_transport_below_floor",
                    "severity": "fail",
                    "requirement_id": requirement.requirement_id,
                    "claim_id": requirement.claim_id,
                    "capability_ref": link.get("capability_ref"),
                    "construct_ref": link.get("construct_ref"),
                    "observed": transport_score,
                    "required": 0.5,
                    "capability_reality_label": "implemented",
                }
            )
        if link.get("ac_skg_contested_edge_refs"):
            blockers.append(
                {
                    "code": "scholar_capability_contested_edge_review_required",
                    "severity": "fail",
                    "requirement_id": requirement.requirement_id,
                    "claim_id": requirement.claim_id,
                    "capability_ref": link.get("capability_ref"),
                    "construct_ref": link.get("construct_ref"),
                    "capability_reality_label": "implemented",
                }
            )
    blocking = [blocker for blocker in blockers if blocker.get("severity") == "fail"]
    return {
        "schema_version": "policyos.scholar.capability_requirement_bindings.v1",
        "status": "blocked" if blocking else "pass",
        "support_links": support_links,
        "literature_deficit_blockers": blockers,
        "support_requirement_specs": [
            requirement.model_dump(mode="json") for requirement in requirements
        ],
        "authority_boundary": {
            "authoritative_for": [
                "scholar_capability_requirement_binding",
                "scholar_transport_limitations",
                "scholar_contested_edge_visibility",
            ],
            "may_not_use_for": [
                "claim_evidence_authority",
                "legal_authority",
                "data_authority",
                "participation_authority",
                "closeout_pass",
            ],
        },
        "summary": {
            "support_link_count": len(support_links),
            "blocked": len(blocking),
            "capability_binding_count": len(bindings),
        },
    }


class ScholarRequirementCompilationInput(BaseModel):
    """Input packet for compiling a batch of Scholar support requirements."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    run_id: str = Field(min_length=1)
    claims: list[ScholarClaimRequirementSeed] = Field(min_length=1)
    authority_level: str = "research"
    default_recency_days: int | None = Field(default=None, ge=1, le=3650)
    rule_version: str = "scholar_support_requirement.v1"
    created_by_node_id: str = "polisyos.scholar_requirement.ScholarSupportRequirementCompiler"
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_unique_claims(self) -> ScholarRequirementCompilationInput:
        seen: set[str] = set()
        for claim in self.claims:
            if claim.claim_id in seen:
                raise ValueError(f"duplicate claim_id: {claim.claim_id}")
            seen.add(claim.claim_id)
        return self


class ScholarSupportRequirementCompilationResult(BaseModel):
    """Compiler artifact holding all Scholar support requirements for one run."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["policyos.scholar.support_requirement_result.v1"] = (
        "policyos.scholar.support_requirement_result.v1"
    )
    run_id: str = Field(min_length=1)
    requirements: list[ScholarSupportRequirementSpec]
    blockers: list[dict[str, Any]] = Field(default_factory=list)
    capability_reality_label: Literal["implemented"] = "implemented"
    producer_component: str = "polisyos.scholar_requirement"
    runtime_event_ref: str | None = Field(default=None, min_length=1)
    authority_boundary: dict[str, list[str]] = Field(
        default_factory=scholar_support_requirement_authority_boundary
    )
    decision_refs: list[str] = Field(default_factory=lambda: ["ADR-0160", "ADR-0167"])
    pattern_guards: list[str] = Field(default_factory=lambda: ["P01", "P02", "P10", "P14"])
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _default_runtime_event_ref(self) -> ScholarSupportRequirementCompilationResult:
        if self.runtime_event_ref is None:
            self.runtime_event_ref = f"event://scholar-requirement/{_slug(self.run_id)}"
        if not self.authority_boundary:
            self.authority_boundary = scholar_support_requirement_authority_boundary()
        return self


class ScholarSupportRequirementCompiler:
    """Deterministically compile claim seeds into Scholar support specs."""

    def compile(
        self,
        payload: ScholarRequirementCompilationInput | Mapping[str, Any],
    ) -> ScholarSupportRequirementCompilationResult:
        """Compile claim-bound Scholar evidence requirements."""

        item = (
            payload
            if isinstance(payload, ScholarRequirementCompilationInput)
            else ScholarRequirementCompilationInput.model_validate(payload)
        )
        requirements = [self._compile_claim(item, claim) for claim in item.claims]
        return ScholarSupportRequirementCompilationResult(
            run_id=item.run_id,
            requirements=requirements,
            metadata={
                "created_by_node_id": item.created_by_node_id,
                "rule_version": item.rule_version,
                **dict(item.metadata),
            },
        )

    def _compile_claim(
        self,
        item: ScholarRequirementCompilationInput,
        claim: ScholarClaimRequirementSeed,
    ) -> ScholarSupportRequirementSpec:
        authority_level = _normalize(claim.authority_level or item.authority_level)
        claim_type = _normalize(claim.claim_type)
        claim_family = _normalize_optional(claim.claim_family)
        claim_use = _normalize_optional(claim.claim_use)
        participation_like = is_participation_like_claim(
            claim_family=claim.claim_family,
            claim_use=claim.claim_use,
            metadata=claim.metadata,
        )
        serious = claim_type in _SERIOUS_CLAIM_TYPES or (claim_family or "") in _SERIOUS_CLAIM_TYPES
        publication_tier = _publication_tier(
            authority_level=authority_level,
            serious=serious,
            participation_like=participation_like,
        )
        recency_days = item.default_recency_days or _recency_days(
            authority_level=authority_level,
            claim_type=claim_type,
        )
        replication_count = _replication_count(
            authority_level=authority_level,
            serious=serious,
            participation_like=participation_like,
        )
        decision_refs = ["ADR-0160", "C13", "C14", "C26"]
        if participation_like:
            decision_refs.append("FT-ADR-02")
            decision_refs.append("ADR-0167")
        return ScholarSupportRequirementSpec(
            requirement_id=f"scholar-support:{item.run_id}:{claim.claim_id}",
            claim_id=claim.claim_id,
            claim_text=claim.claim_text,
            claim_type=claim_type,
            claim_family=claim_family,
            claim_use=claim_use,
            authority_level=authority_level,
            population_scope=_normalize(claim.population_scope),
            required_publication_tier=publication_tier,
            recency_days=recency_days,
            required_replication_count=replication_count,
            required_independence_breadth=replication_count,
            required_citation_network_depth=2
            if authority_level in {"production", "governed"} and not participation_like
            else 1,
            dependent_corpus_collapse_rules=_default_collapse_rules(),
            participation_like_claim=participation_like,
            participation_claim_use_requested=claim_use or "academic_support",
            participation_claim_use_allowed="context-only"
            if participation_like
            else "academic_support",
            authority_boundary="academic_publication_not_participation_provenance"
            if participation_like
            else "scholar_academic_support_only",
            facet_refs=claim.facet_refs,
            obligation_refs=claim.obligation_refs,
            concept_spine_refs=claim.concept_spine_refs,
            authority_profile_refs=claim.authority_profile_refs,
            decision_refs=decision_refs,
            rule_version=item.rule_version,
            metadata=dict(claim.metadata),
        )


def normalize_scholar_support_requirement_specs(
    value: object,
) -> list[ScholarSupportRequirementSpec]:
    """Normalize supported requirement payload shapes without dropping bad rows."""

    if value is None:
        return []
    if isinstance(value, ScholarSupportRequirementCompilationResult):
        specs = list(value.requirements)
    elif isinstance(value, ScholarSupportRequirementSpec):
        specs = [value]
    elif isinstance(value, Mapping):
        if "requirements" in value:
            specs = list(
                ScholarSupportRequirementCompilationResult.model_validate(value).requirements
            )
        else:
            specs = [ScholarSupportRequirementSpec.model_validate(value)]
    elif isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        specs = []
        for index, item in enumerate(value):
            if isinstance(item, ScholarSupportRequirementSpec):
                specs.append(item)
            elif isinstance(item, Mapping):
                try:
                    specs.append(ScholarSupportRequirementSpec.model_validate(item))
                except ValidationError as exc:
                    raise ValueError(
                        f"invalid Scholar support requirement at sequence index {index}"
                    ) from exc
            else:
                raise ValueError(
                    f"unsupported Scholar support requirement at sequence index {index}: "
                    f"{type(item).__name__}"
                )
    else:
        raise TypeError(
            "Scholar support requirements must be None, a spec, a result, a mapping, "
            "or a sequence of specs/mappings"
        )
    _validate_unique_requirement_claim_ids(specs)
    return specs


def _validate_unique_requirement_claim_ids(
    specs: Sequence[ScholarSupportRequirementSpec],
) -> None:
    seen_claim_ids: dict[str, int] = {}
    seen_requirement_ids: dict[str, int] = {}
    for index, spec in enumerate(specs):
        previous_claim_index = seen_claim_ids.get(spec.claim_id)
        if previous_claim_index is not None:
            raise ValueError(
                f"duplicate claim_id {spec.claim_id!r} in Scholar requirements "
                f"at indexes {previous_claim_index} and {index}"
            )
        previous_requirement_index = seen_requirement_ids.get(spec.requirement_id)
        if previous_requirement_index is not None:
            raise ValueError(
                f"duplicate requirement_id {spec.requirement_id!r} in Scholar requirements "
                f"at indexes {previous_requirement_index} and {index}"
            )
        seen_claim_ids[spec.claim_id] = index
        seen_requirement_ids[spec.requirement_id] = index


def requirement_specs_by_claim(
    specs: Sequence[ScholarSupportRequirementSpec],
) -> dict[str, ScholarSupportRequirementSpec]:
    """Index Scholar requirement specs by claim id."""

    _validate_unique_requirement_claim_ids(specs)
    return {spec.claim_id: spec for spec in specs}


def scholar_support_requirement_audit_surface(
    result: ScholarSupportRequirementCompilationResult | Mapping[str, Any],
) -> dict[str, Any]:
    """Return an audit/API projection of Scholar support requirements."""

    model = (
        result
        if isinstance(result, ScholarSupportRequirementCompilationResult)
        else ScholarSupportRequirementCompilationResult.model_validate(dict(result))
    )
    payload = model.model_dump(mode="json")
    payload["surface"] = "scholar_requirement.audit_surface"
    payload["summary"] = {
        "requirement_count": len(model.requirements),
        "claim_ids": [requirement.claim_id for requirement in model.requirements],
        "participation_like_claim_count": sum(
            1 for requirement in model.requirements if requirement.participation_like_claim
        ),
        "publication_tiers": sorted(
            {requirement.required_publication_tier for requirement in model.requirements}
        ),
    }
    return payload


def write_scholar_support_requirement_result(
    result: ScholarSupportRequirementCompilationResult | Mapping[str, Any],
    output_dir: str | Path,
) -> Path:
    """Persist a Scholar support requirement result as deterministic JSON."""

    model = (
        result
        if isinstance(result, ScholarSupportRequirementCompilationResult)
        else ScholarSupportRequirementCompilationResult.model_validate(dict(result))
    )
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{_slug(model.run_id)}-scholar-support-requirements.json"
    path.write_text(
        json.dumps(model.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path


def _default_collapse_rules() -> list[ScholarDependentCorpusCollapseRule]:
    return [
        ScholarDependentCorpusCollapseRule(
            rule_id=f"collapse:{collapse_on}",
            collapse_on=collapse_on,
        )
        for collapse_on in (
            "underlying_study_id",
            "dataset_id",
            "author_pool",
            "institution_pool",
            "citation_network",
            "replication_lineage",
        )
    ]


def _scholar_support_link_from_capability(
    binding: Mapping[str, Any],
    requirement: ScholarSupportRequirementSpec,
    *,
    rejected_alternative_refs: Sequence[str],
) -> tuple[dict[str, Any], str | None, str | None]:
    metadata = _mapping(binding.get("metadata"))
    capability_ref = _capability_ref(binding)
    transport_score, transport_issue = _validated_transport_score(binding, metadata)
    authority_issue = _capability_authority_issue(binding)
    contested_edge_refs = _text_list(metadata.get("ac_skg_contested_edge_refs"))
    degraded = (
        authority_issue is not None
        or transport_issue is not None
        or transport_score is None
        or transport_score < 0.5
        or bool(contested_edge_refs)
    )
    if transport_issue == "provenance_missing":
        degradation_reason = "transport_score_provenance_missing"
    elif transport_issue is not None:
        degradation_reason = "transport_score_unavailable"
    elif transport_score is None or transport_score < 0.5:
        degradation_reason = "transport_score_below_0_5"
    elif authority_issue is not None:
        degradation_reason = authority_issue
    elif contested_edge_refs:
        degradation_reason = "contested_edge_review_required"
    else:
        degradation_reason = None
    rejected_alternatives = binding.get("rejected_alternatives") or []
    if isinstance(rejected_alternatives, str | bytes | bytearray):
        rejected_alternatives = [rejected_alternatives]
    elif not isinstance(rejected_alternatives, Sequence):
        rejected_alternatives = []
    return (
        {
            "link_id": f"scholar-capability:{_slug(requirement.requirement_id)}",
            "support_link_ref": f"scholar-support-ref:{requirement.requirement_id}",
            "requirement_id": requirement.requirement_id,
            "claim_id": requirement.claim_id,
            "claim_text": requirement.claim_text,
            "capability_ref": capability_ref,
            "construct_ref": _to_trimmed_text(binding.get("construct_ref")),
            "capability_index_ref": _to_trimmed_text(binding.get("capability_index_ref")),
            "construct_registry_ref": _to_trimmed_text(binding.get("construct_registry_ref")),
            "authority_composition_rule_ref": _to_trimmed_text(
                binding.get("authority_composition_rule_ref") or binding.get("rule_version_ref")
            ),
            "authority_envelope_result": "limited" if degraded else "advisory",
            "support_status": "limited" if degraded else "supported",
            "support_score": _float(metadata.get("support_score")) or 0.0,
            "transport_score": transport_score,
            "transport_score_state": transport_issue or "valid",
            "authority_degradation_reason": degradation_reason,
            "capability_binding_status": _to_trimmed_text(binding.get("status")),
            "capability_authority_envelope_result": binding.get("authority_envelope_result"),
            "capability_satisfies_claim_evidence": binding.get("satisfies_claim_evidence"),
            "ac_skg_edge_refs": _text_list(metadata.get("ac_skg_edge_refs")),
            "ac_skg_transport_score_refs": _text_list(metadata.get("ac_skg_transport_score_refs")),
            "ac_skg_contested_edge_refs": contested_edge_refs,
            "ac_parameter_estimate_refs": _text_list(metadata.get("ac_parameter_estimate_refs")),
            "ac_boundary_condition_refs": _text_list(metadata.get("ac_boundary_condition_refs")),
            "limitations": _text_list(binding.get("limitations")),
            "rejected_alternative_refs": list(rejected_alternative_refs),
            "rejected_alternatives": list(rejected_alternatives),
            "metadata": metadata,
        },
        transport_issue,
        authority_issue,
    )


def _validated_transport_score(
    binding: Mapping[str, Any],
    metadata: Mapping[str, Any],
) -> tuple[float | None, Literal["missing", "invalid", "provenance_missing"] | None]:
    if "transport_score" in metadata:
        raw_score = metadata["transport_score"]
    else:
        raw_score = binding.get("transport_score")
    if raw_score is None or (isinstance(raw_score, str) and not raw_score.strip()):
        return None, "missing"
    if isinstance(raw_score, bool):
        return None, "invalid"
    try:
        score = float(raw_score)
    except (OverflowError, TypeError, ValueError):
        return None, "invalid"
    if not math.isfinite(score) or not 0.0 <= score <= 1.0:
        return None, "invalid"
    if not _text_list(metadata.get("ac_skg_transport_score_refs")):
        return score, "provenance_missing"
    return score, None


def _scholar_binding_match_kind(
    binding: Mapping[str, Any],
    requirement: ScholarSupportRequirementSpec,
) -> Literal["exact", "construct", "scope_conflict"] | None:
    modalities = {item.casefold() for item in _text_list(binding.get("modality"))}
    mode = _to_trimmed_text(binding.get("evidence_mode")).casefold()
    metadata = _mapping(binding.get("metadata"))
    if not (
        "scholar_claim" in modalities
        or mode == "scholarly_causal_support"
        or metadata.get("ac_skg_edge_refs")
    ):
        return None
    binding_requirement_id = _to_trimmed_text(binding.get("requirement_id"))
    direct_claim_id = _to_trimmed_text(binding.get("claim_id"))
    target_claim_ids = set(_text_list(binding.get("target_claim_ids")))
    requirement_matches = binding_requirement_id == requirement.requirement_id
    direct_claim_matches = direct_claim_id == requirement.claim_id
    target_claim_matches = requirement.claim_id in target_claim_ids
    target_claims_are_foreign = bool(target_claim_ids) and not target_claim_matches

    if requirement_matches and (direct_claim_id and not direct_claim_matches):
        return "scope_conflict"
    if requirement_matches and target_claims_are_foreign:
        return "scope_conflict"
    if binding_requirement_id and not requirement_matches:
        if direct_claim_matches or target_claim_matches:
            return "scope_conflict"
        return None
    if direct_claim_id and not direct_claim_matches:
        if requirement_matches or target_claim_matches:
            return "scope_conflict"
        return None
    if target_claims_are_foreign:
        if requirement_matches or direct_claim_matches:
            return "scope_conflict"
        return None
    if requirement_matches or direct_claim_matches or target_claim_matches:
        return "exact"
    if target_claim_ids:
        return None
    construct_id = _canonical_reference_id(
        binding.get("construct_ref"),
        prefixes=("construct:", "construct."),
    )
    if not construct_id:
        return None
    concept_ids = {
        _canonical_reference_id(ref, prefixes=("concept:", "concept."))
        for ref in requirement.concept_spine_refs
    }
    return "construct" if construct_id in concept_ids else None


def _canonical_reference_id(value: object, *, prefixes: tuple[str, ...]) -> str:
    text = _to_trimmed_text(value)
    for prefix in prefixes:
        if text.startswith(prefix):
            return text[len(prefix) :].strip()
    return text


def _scholar_binding_is_selected(binding: Mapping[str, Any]) -> bool:
    return _to_trimmed_text(
        binding.get("status")
    ) in _SCHOLAR_SELECTED_CAPABILITY_STATUSES and bool(
        _to_trimmed_text(binding.get("selected_capability_ref"))
    )


def _capability_authority_issue(binding: Mapping[str, Any]) -> str | None:
    status = _to_trimmed_text(binding.get("status"))
    if status not in _SCHOLAR_SUPPORTED_CAPABILITY_STATUSES:
        return "capability_status_not_admissible"
    if "authority_envelope_result" not in binding:
        return "authority_envelope_missing"
    if binding.get("authority_envelope_result") != "admissible":
        return "authority_envelope_not_admissible"
    if "satisfies_claim_evidence" not in binding:
        return "claim_evidence_attestation_missing"
    satisfies = binding.get("satisfies_claim_evidence")
    # A scholar-only capability is deliberately ineligible for claim closeout.
    # Its admissible use here is advisory method support.
    if (
        satisfies is False
        and binding.get("evidence_mode") == "scholarly_causal_support"
        and set(_text_list(binding.get("modality"))) == {"scholar_claim"}
    ):
        return None
    if satisfies is not True:
        return "claim_evidence_not_satisfied"
    return None


def _capability_ref(binding: Mapping[str, Any]) -> str:
    return _to_trimmed_text(binding.get("selected_capability_ref") or binding.get("capability_ref"))


def _rejected_alternative_refs(binding: Mapping[str, Any]) -> set[str]:
    alternatives = binding.get("rejected_alternatives")
    if not isinstance(alternatives, Sequence) or isinstance(alternatives, str | bytes | bytearray):
        return set()
    refs = {
        _capability_ref(row)
        for row in alternatives
        if isinstance(row, Mapping) and _capability_ref(row)
    }
    return refs


def _scholar_binding_rank(binding: Mapping[str, Any]) -> tuple[int, str]:
    """Order matched rows deterministically; rank never settles ambiguity."""

    selected_rank = 0 if _scholar_binding_is_selected(binding) else 1
    return (selected_rank, _capability_ref(binding))


def _payload(value: object) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(mode="json", exclude_none=True)
        if isinstance(dumped, Mapping):
            return dict(dumped)
    raise TypeError("capability binding must be a mapping or a model with mapping model_dump")


def _mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _text_list(value: object) -> list[str]:
    if value is None:
        return []
    values = (
        value
        if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray)
        else (value,)
    )
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = str(item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _to_trimmed_text(value: object) -> str:
    return str(value or "").strip()


def _float(value: object) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def is_participation_like_claim(
    *,
    claim_family: object = None,
    claim_use: object = None,
    metadata: Mapping[str, Any] | None = None,
) -> bool:
    """Classify public voice and population-opinion claims under the same firewall.

    A classified claim may use academic or media publications as context. The
    classifier does not establish a representative population estimate.
    """
    if metadata is not None and metadata.get("participation_like") is True:
        return True
    if (
        metadata is not None
        and _semantic_tag(metadata.get("source_type") or metadata.get("source_class"))
        in _PARTICIPATION_SOURCE_TYPES
    ):
        return True
    family = _semantic_tag(claim_family)
    use = _semantic_tag(claim_use)
    return family in _PARTICIPATION_FAMILIES or use in _PARTICIPATION_USES


def _semantic_tag(value: object) -> str:
    text = str(value or "").strip().casefold()
    return re.sub(r"[-_\s]+", "-", text)


def _publication_tier(
    *,
    authority_level: str,
    serious: bool,
    participation_like: bool,
) -> ScholarPublicationTier:
    if participation_like:
        return "grey_literature"
    if serious and authority_level in {"production", "governed"}:
        return "peer_reviewed"
    if serious:
        return "working_paper"
    if authority_level == "production":
        return "government_report"
    return "grey_literature"


def _recency_days(*, authority_level: str, claim_type: str) -> int:
    if claim_type == "forecast":
        return 365
    if authority_level == "production":
        return 730
    if authority_level == "governed":
        return 1095
    return 1825


def _replication_count(
    *,
    authority_level: str,
    serious: bool,
    participation_like: bool,
) -> int:
    if participation_like:
        return 1
    if serious and authority_level in {"production", "governed"}:
        return 2
    return 1


def _normalize_optional(value: object) -> str | None:
    text = _normalize(value)
    return text or None


def _normalize(value: object) -> str:
    text = str(value or "").strip().casefold()
    return re.sub(r"[\s_]+", "-", text).replace("decision-support", "decision_support")


def _slug(value: str) -> str:
    slug = "".join(ch if ch.isalnum() or ch in {".", "_", "-"} else "-" for ch in value)
    return slug.strip("-") or "run"


__all__ = [
    "CollapseDimension",
    "ScholarClaimRequirementSeed",
    "ScholarDependentCorpusCollapseRule",
    "ScholarPublicationTier",
    "ScholarRequirementCompilationInput",
    "ScholarSupportRequirementCompilationResult",
    "ScholarSupportRequirementCompiler",
    "ScholarSupportRequirementSpec",
    "build_scholar_capability_requirement_bindings",
    "is_participation_like_claim",
    "normalize_scholar_support_requirement_specs",
    "requirement_specs_by_claim",
    "scholar_support_requirement_audit_surface",
    "scholar_support_requirement_authority_boundary",
    "write_scholar_support_requirement_result",
]
