"""Facet derivation for the W6.A universal policy grammar compiler."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from polisyos.core import contracts
from polisyos.ir.governance import NormativeOutcomeChannel, PolicyLayerLevel
from polisyos.ir.observation import (
    IDENTIFICATION_MODE_DEFAULT_POINT_DERIVATION_RULE_REF,
    IDENTIFICATION_MODE_EXPLICIT_POLICY_SPEC_DERIVATION_RULE_REF,
    IDENTIFICATION_MODE_INFERRED_SEQUENTIAL_DERIVATION_RULE_REF,
    IdentificationMode,
    identification_mode_origin_for_rule,
)

if TYPE_CHECKING:
    from pydantic import JsonValue

    from .mechanisms import MechanismCandidateRegistry
    from .normalizer import NormalizedPolicyIntent
    from .schema import PolicyGrammarConceptSpineRefs

UniversalGeographyPredicate = contracts.UniversalGeographyPredicate
UniversalPolicyAuthorityTypeFacet = contracts.UniversalPolicyAuthorityTypeFacet
UniversalPolicyDeliveryChannel = contracts.UniversalPolicyDeliveryChannel
UniversalPolicyDeliveryChannelFacet = contracts.UniversalPolicyDeliveryChannelFacet
UniversalPolicyFacetName = contracts.UniversalPolicyFacetName
UniversalPolicyFacets = contracts.UniversalPolicyFacets
UniversalPolicyFundingChannel = contracts.UniversalPolicyFundingChannel
UniversalPolicyFundingChannelFacet = contracts.UniversalPolicyFundingChannelFacet
UniversalPolicyGeographyPredicateFacet = contracts.UniversalPolicyGeographyPredicateFacet
UniversalPolicyGrammarBlocker = contracts.UniversalPolicyGrammarBlocker
UniversalPolicyInstrumentType = contracts.UniversalPolicyInstrumentType
UniversalPolicyInstrumentTypeFacet = contracts.UniversalPolicyInstrumentTypeFacet
UniversalPolicyMethodNeedFacet = contracts.UniversalPolicyMethodNeedFacet
UniversalPolicyOutcomeChannelFacet = contracts.UniversalPolicyOutcomeChannelFacet
UniversalPolicyPopulationPredicateFacet = contracts.UniversalPolicyPopulationPredicateFacet
UniversalPolicyRiskFacet = contracts.UniversalPolicyRiskFacet
UniversalPolicyRiskFacetRecord = contracts.UniversalPolicyRiskFacetRecord
UniversalPolicyTargetingType = contracts.UniversalPolicyTargetingType
UniversalPolicyTargetingTypeFacet = contracts.UniversalPolicyTargetingTypeFacet
UniversalPolicyTimePredicateFacet = contracts.UniversalPolicyTimePredicateFacet
UniversalPopulationPredicate = contracts.UniversalPopulationPredicate
UniversalTimePredicate = contracts.UniversalTimePredicate

FACET_NAMES: tuple[UniversalPolicyFacetName, ...] = (
    "instrument_type",
    "targeting_type",
    "delivery_channel",
    "funding_channel",
    "authority_type",
    "outcome_channel",
    "risk_facet",
    "method_need",
    "population_predicate",
    "geography_predicate",
    "time_predicate",
)
_FACET_RULE_VERSION = "policyos.policy_grammar.facet_derivation.v1"
_POPULATION_FACET_RULE_VERSION = "policyos.policy_grammar.facet_derivation.v2:population_predicate"
_GEOGRAPHY_RULE = "policyos.policy_grammar.facet_derivation.v2:geography_predicate"
_INSTRUMENT_RULE = "policyos.policy_grammar.facet_derivation.v2:instrument_type"
_RENTER_RULE = "policyos.policy_grammar.facet_derivation.v3:population_predicate"
_IR_OUTCOME_REF = "polisyos.ir.governance.problem_frame.NormativeOutcomeChannel"
_IR_AUTHORITY_REF = "polisyos.ir.governance.policy_composition.PolicyLayerLevel"
_IR_METHOD_REF = "polisyos.ir.observation.contracts.IdentificationMode"
_IR_TEMPORAL_REF = "polisyos.ir.governance.temporal_logic.TemporalPolicyConstraint"
_POLICY_SPEC_REF = "polisyos.ir.governance.policy_spec.PolicySpec"
_CANDIDATE_REF = "polisyos.scientist.policy_design.schema.PolicyCandidateSchema"
_CRITIC_REF = "polisyos.scientist.policy_design.critic.ConstraintCritic"
_CHALLENGE_REF = "polisyos.scientist.evals.challenge_factory.ChallengeClass"
_INSTRUMENT_RULES: tuple[tuple[UniversalPolicyInstrumentType, tuple[str, ...]], ...] = (
    ("subsidy", ("subsidy", "voucher")),
    ("service", ("service", "clinic", "vaccination", "vaccine")),
    ("credit", ("credit", "loan", "guarantee", "msme")),
    ("tax", ("tax",)),
    ("regulation", ("regulation", "license", "compliance")),
    ("procurement", ("procurement",)),
    ("infrastructure", ("infrastructure", "construction")),
    ("information", ("information", "campaign")),
)
_INSTRUMENT_NEGATION_FILLERS = (
    "a|an|the|any|to|use|using|adopt|adopting|provide|providing|offer|offering"
)
_INSTRUMENT_TERM_VALUES = {term: value for value, terms in _INSTRUMENT_RULES for term in terms} | {
    "subsidies": "subsidy",
    "loans": "credit",
}
_INSTRUMENT_TERMS = tuple(sorted(_INSTRUMENT_TERM_VALUES, key=len, reverse=True))
_DIRECT_INSTRUMENT_NEGATION_RE = re.compile(
    rf"(?<![a-z0-9_])(?P<negator>without|no|not|excluding|exclude|avoid|avoiding)\b"
    rf"(?:\s+(?:{_INSTRUMENT_NEGATION_FILLERS}))*\s+"
    rf"(?P<term>{'|'.join(re.escape(term) for term in _INSTRUMENT_TERMS)})"
    r"(?![a-z0-9_])",
    re.IGNORECASE | re.ASCII,
)
# Exclusion-only forms must never enter the positive selector vocabulary.
_RU_EXCLUSION_VALUES: dict[str, UniversalPolicyInstrumentType] = {
    "субсидии": "subsidy",
    "субсидий": "subsidy",
    "кредита": "credit",
    "кредитов": "credit",
}
_RU_DIRECT_EXCLUSION = re.compile(
    rf"(?<!\w)(?P<negator>без)\s+(?P<term>{'|'.join(_RU_EXCLUSION_VALUES)})(?!\w)",
    re.IGNORECASE,
)
_DELIVERY_RULES: tuple[tuple[UniversalPolicyDeliveryChannel, tuple[str, ...]], ...] = (
    ("credit_registry", ("credit", "loan", "bank", "registry")),
    ("voucher", ("voucher",)),
    ("public_service", ("service", "clinic", "vaccination", "centre", "center")),
    ("tax_expenditure", ("tax",)),
    ("procurement", ("procurement",)),
    ("grant_program", ("grant",)),
    ("regulatory_enforcement", ("regulation", "compliance", "enforcement")),
    ("information_campaign", ("information", "campaign")),
)
# These are the existing population rules, with their inferential terms named.
# An outcome/qualifier such as employment, low_income, or all does not establish
# a second literal population alongside a more explicit controlled token.
_POPULATION_RULES: tuple[
    tuple[UniversalPopulationPredicate, tuple[str, ...], tuple[str, ...]], ...
] = (
    ("msmes", ("msme", "msmes"), ()),
    ("low_income_renters", ("low_income_renters",), ()),
    ("renters", ("renters",), ()),
    ("children", ("children",), ()),
    ("patients", ("patients",), ()),
    ("students", ("students",), ()),
    ("firms", ("firms",), ()),
    ("households", ("households",), ()),
    ("workers", ("workers", "employment"), ("employment",)),
    ("all_residents", ("all", "residents"), ("all",)),
)


@dataclass(frozen=True)
class FacetDerivationResult:
    """Facet derivation result with typed blockers for fail-closed compilation."""

    facets: UniversalPolicyFacets | None
    blockers: tuple[UniversalPolicyGrammarBlocker, ...] = ()


def directly_negated_instrument_mentions(
    normalized: NormalizedPolicyIntent,
) -> tuple[dict[str, object], ...]:
    """Find direct, source-local negation of an existing instrument selector.

    The controlled grammar cannot bind a negative mention to an action component,
    population, or period. Preserve the source span so its caller can refuse the
    scalar projection without treating the term as a positive instrument.
    """
    mentions: list[dict[str, object]] = []
    for source_index, source in enumerate(normalized.source_segments):
        matches = sorted(
            (
                *_DIRECT_INSTRUMENT_NEGATION_RE.finditer(source),
                *_RU_DIRECT_EXCLUSION.finditer(source),
            ),
            key=lambda match: match.start(),
        )
        for match in matches:
            term = match.group("term").lower()
            russian = match.re is _RU_DIRECT_EXCLUSION
            value = _RU_EXCLUSION_VALUES[term] if russian else _INSTRUMENT_TERM_VALUES[term]
            mentions.append(
                {
                    "source_segment_index": source_index,
                    "source_phrase": source[match.start() : match.end()],
                    "source_span": [match.start(), match.end()],
                    "negation": match.group("negator").casefold(),
                    "matched_term": term,
                    "facet_name": "instrument_type",
                    "candidate_value": value,
                    "rule_ref": _facet_selector_rule_ref("instrument_type", value),
                    **(
                        {"negation_rule_ref": "policyos.policy_grammar.direct_exclusion.ru.v1"}
                        if russian
                        else {}
                    ),
                }
            )
    return tuple(mentions)


def derive_facets(
    *,
    normalized: NormalizedPolicyIntent,
    authority_type: PolicyLayerLevel,
    concept_spine_refs: PolicyGrammarConceptSpineRefs,
    mechanism_registry: MechanismCandidateRegistry | None = None,
    mechanism_ref: str | None = None,
    candidate_extensions_only: bool = False,
) -> FacetDerivationResult:
    """Derive typed facets from normalized intent and concept-spine refs."""
    mechanism = None
    strict_mechanism = mechanism_registry is not None or bool(
        normalized.intervention_kinds and mechanism_ref is not None
    )
    if strict_mechanism:
        if mechanism_registry is not None:
            mechanism = mechanism_registry.resolve(mechanism_ref or "")
        if mechanism is not None and (mechanism_ref or "").casefold() in _INSTRUMENT_TERM_VALUES:
            return FacetDerivationResult(
                facets=None,
                blockers=(
                    UniversalPolicyGrammarBlocker(
                        code="policy_grammar_mechanism_shadows_builtin",
                        message="A proposed mechanism cannot replace a built-in grammar term.",
                        pattern_refs=("P05", "P10", "P15"),
                        missing_capability_label="verification_missing",
                        details={"mechanism_ref": mechanism_ref or ""},
                    ),
                ),
            )
        if mechanism is None and (mechanism_ref or "").casefold() not in _INSTRUMENT_TERM_VALUES:
            return FacetDerivationResult(
                facets=None,
                blockers=(
                    UniversalPolicyGrammarBlocker(
                        code="policy_grammar_mechanism_unknown",
                        message="The declared mechanism has no registered projection candidate.",
                        pattern_refs=("P05", "P10", "P15"),
                        missing_capability_label="producer_missing",
                        details={"mechanism_ref": mechanism_ref or ""},
                    ),
                ),
            )
    missing_refs = [
        facet_name for facet_name in FACET_NAMES if not concept_spine_refs.refs_for(facet_name)
    ]
    if missing_refs:
        return FacetDerivationResult(
            facets=None,
            blockers=(
                UniversalPolicyGrammarBlocker(
                    code="policy_grammar_concept_refs_missing",
                    message=(
                        "Universal policy grammar facets require concept-spine refs for: "
                        + ", ".join(missing_refs)
                    ),
                    pattern_refs=("P02", "P10"),
                    missing_capability_label="bridge_missing",
                ),
            ),
        )

    identification_modes = tuple(dict.fromkeys(normalized.identification_modes))
    if len(identification_modes) > 1:
        return FacetDerivationResult(
            facets=None,
            blockers=(
                UniversalPolicyGrammarBlocker(
                    code="policy_grammar_identification_modes_conflict",
                    message=(
                        "W6.A cannot represent distinct intervention identification modes "
                        "in its scalar method_need facet: "
                        + ", ".join(mode.value for mode in identification_modes)
                    ),
                    facet_name="method_need",
                    pattern_refs=("P10", "P33"),
                    missing_capability_label="bridge_missing",
                ),
            ),
        )

    disclosures = _selector_disclosures(normalized)
    explicit_populations = {
        record["candidate_value"]
        for record in disclosures
        if record["facet_name"] == "population_predicate"
        and record["evidence_role"] == "explicit_controlled_token"
    }
    if len(explicit_populations) > 1:
        return FacetDerivationResult(
            facets=None,
            blockers=(
                UniversalPolicyGrammarBlocker(
                    code="policy_grammar_population_composition_unsupported",
                    message=(
                        "The scalar grammar cannot bind competing controlled population "
                        "choices to one scope. Supply explicit intervention components."
                    ),
                    facet_name="population_predicate",
                    pattern_refs=("P10", "P31", "P33"),
                    missing_capability_label="bridge_missing",
                    details={
                        "selector_candidates": list(disclosures),
                        "semantic_scope_provenance": "not_established",
                        "supported_envelope": "explicit_component_or_single_population",
                    },
                ),
            ),
        )
    warnings = _ambiguity_warnings(disclosures)
    if mechanism is not None and mechanism_registry is not None:
        warnings += (
            UniversalPolicyGrammarBlocker(
                code="policy_grammar_mechanism_candidate_unverified",
                severity="warning",
                message=(
                    "The registered projection is a candidate. Its operator, effects, "
                    "constraints, and proposed facets have not been independently validated."
                ),
                pattern_refs=("P05", "P10", "P15"),
                missing_capability_label="verification_missing",
                details={
                    "registry_id": mechanism_registry.registry_id,
                    "registry_version": mechanism_registry.version,
                    "requested_term": mechanism_ref or "",
                    "mechanism_id": mechanism.mechanism_id,
                    "operator_ref": mechanism.operator_ref,
                    "target_slot_ref": mechanism.target_slot_ref,
                    "direct_effect_refs": list(mechanism.direct_effect_refs),
                    "intended_effect_ref": mechanism.intended_effect_ref,
                    "constraint_refs": list(mechanism.constraint_refs),
                    "provenance_ref": mechanism.provenance_ref,
                    "parameters": [
                        parameter.model_dump(mode="json") for parameter in mechanism.parameters
                    ],
                    **(
                        {
                            "facet_extensions": [
                                facet.model_dump(mode="json", exclude_none=True)
                                for facet in mechanism.facet_extensions
                            ]
                        }
                        if mechanism.facet_extensions
                        else {}
                    ),
                },
            ),
        )
    if mechanism is not None:
        instrument = mechanism.instrument_type
    elif strict_mechanism:
        instrument = _INSTRUMENT_TERM_VALUES[(mechanism_ref or "").casefold()]
    else:
        instrument = _instrument_type(normalized)
    targeting = _targeting_type(normalized)
    if mechanism is not None:
        delivery = mechanism.delivery_channel
    elif strict_mechanism:
        delivery = next(
            (
                value
                for value, terms in _DELIVERY_RULES
                if (mechanism_ref or "").casefold() in terms
            ),
            None,
        )
        if delivery is None:
            candidates = {value for value, terms in _DELIVERY_RULES if normalized.has_any(*terms)}
            if len(candidates) == 1:
                delivery = next(iter(candidates))
                warnings += (
                    UniversalPolicyGrammarBlocker(
                        code="policy_grammar_delivery_candidate_unverified",
                        severity="warning",
                        message=(
                            "The declared mechanism does not select a delivery channel. "
                            "A contextual channel is retained only as an unverified candidate."
                        ),
                        pattern_refs=("P05", "P10", "P15"),
                        missing_capability_label="verification_missing",
                        details={
                            "mechanism_ref": mechanism_ref or "",
                            "candidate_channel": delivery,
                        },
                    ),
                )
    else:
        delivery = _delivery_channel(normalized)
    if mechanism is not None and (
        instrument is None
        or delivery is None
        or (candidate_extensions_only and mechanism.facet_extensions)
    ):
        missing = [
            name
            for name, value in (("instrument_type", instrument), ("delivery_channel", delivery))
            if value is None
        ]
        return FacetDerivationResult(
            facets=None,
            blockers=(
                *warnings,
                UniversalPolicyGrammarBlocker(
                    code="policy_grammar_candidate_facets_not_established",
                    message=(
                        "The registered facet extension is retained as a candidate until its "
                        "meaning and compatibility are independently established."
                    ),
                    pattern_refs=("P05", "P10", "P15", "P37"),
                    missing_capability_label="verification_missing",
                    details={
                        "mechanism_id": mechanism.mechanism_id,
                        **({"missing_compatibility_facets": missing} if missing else {}),
                        "facet_extensions": [
                            facet.model_dump(mode="json", exclude_none=True)
                            for facet in mechanism.facet_extensions
                        ],
                        "compatibility_status": "not_established",
                    },
                ),
            ),
        )
    funding = _funding_channel(normalized)
    risk = _risk_facet(normalized)
    population = _population_predicate(normalized)
    geography = _geography_predicate(normalized)
    time_predicate = _time_predicate(normalized)
    method_need, method_rule_ref = _method_need(normalized)
    if geography is None and (normalized.intervention_kinds or population is not None):
        return FacetDerivationResult(
            facets=None,
            blockers=(
                UniversalPolicyGrammarBlocker(
                    code="policy_grammar_geography_not_established",
                    message=(
                        "Declare one supported territory for the action or split its "
                        "scopes into explicit components before compiling obligations."
                    ),
                    facet_name="geography_predicate",
                    pattern_refs=("P05", "P10", "P37"),
                    missing_capability_label="verification_missing",
                    details={
                        "semantic_scope_provenance": "not_established",
                        "declared_regions": list(normalized.target_region_terms),
                        "conflicting_region_terms": _conflicting_region_terms(normalized),
                        "derivation_rule_ref": _GEOGRAPHY_RULE,
                    },
                ),
            ),
        )
    if (
        instrument is None
        or targeting is None
        or delivery is None
        or funding is None
        or risk is None
        or population is None
        or geography is None
        or time_predicate is None
    ):
        return FacetDerivationResult(
            facets=None,
            blockers=(
                UniversalPolicyGrammarBlocker(
                    code="policy_grammar_facet_derivation_missing",
                    message="Intent did not contain enough governed signals to derive W6.A facets.",
                    pattern_refs=("P10", "P15"),
                    missing_capability_label="semantic_test_missing",
                ),
            ),
        )

    candidate_rule = "policyos.policy_grammar.mechanism_candidate_projection.v1"
    vocabulary_refs = (_POLICY_SPEC_REF, _CANDIDATE_REF)
    if mechanism is not None and mechanism_registry is not None:
        vocabulary_refs = (
            *vocabulary_refs,
            f"candidate-registry:{mechanism_registry.registry_id}:{mechanism_registry.version}",
        )
    return FacetDerivationResult(
        facets=UniversalPolicyFacets(
            instrument_type=UniversalPolicyInstrumentTypeFacet(
                value=instrument,
                concept_spine_refs=concept_spine_refs.refs_for("instrument_type"),
                source_vocabulary_refs=vocabulary_refs,
                derivation_rule_ref=candidate_rule if mechanism is not None else _INSTRUMENT_RULE,
            ),
            targeting_type=UniversalPolicyTargetingTypeFacet(
                value=targeting,
                concept_spine_refs=concept_spine_refs.refs_for("targeting_type"),
                source_vocabulary_refs=(_POLICY_SPEC_REF, _CANDIDATE_REF),
                derivation_rule_ref=f"{_FACET_RULE_VERSION}:targeting_type",
            ),
            delivery_channel=UniversalPolicyDeliveryChannelFacet(
                value=delivery,
                concept_spine_refs=concept_spine_refs.refs_for("delivery_channel"),
                source_vocabulary_refs=vocabulary_refs,
                derivation_rule_ref=(
                    candidate_rule
                    if mechanism is not None
                    else f"{_FACET_RULE_VERSION}:delivery_channel"
                ),
            ),
            funding_channel=UniversalPolicyFundingChannelFacet(
                value=funding,
                concept_spine_refs=concept_spine_refs.refs_for("funding_channel"),
                source_vocabulary_refs=(_POLICY_SPEC_REF, _CANDIDATE_REF),
                derivation_rule_ref=f"{_FACET_RULE_VERSION}:funding_channel",
            ),
            authority_type=UniversalPolicyAuthorityTypeFacet(
                value=authority_type,
                concept_spine_refs=concept_spine_refs.refs_for("authority_type"),
                source_vocabulary_refs=(_IR_AUTHORITY_REF,),
                derivation_rule_ref=f"{_FACET_RULE_VERSION}:authority_type",
            ),
            outcome_channel=UniversalPolicyOutcomeChannelFacet(
                value=NormativeOutcomeChannel.SIMULATION_METRIC,
                concept_spine_refs=concept_spine_refs.refs_for("outcome_channel"),
                source_vocabulary_refs=(_IR_OUTCOME_REF,),
                derivation_rule_ref=f"{_FACET_RULE_VERSION}:outcome_channel",
            ),
            risk_facet=UniversalPolicyRiskFacetRecord(
                value=risk,
                concept_spine_refs=concept_spine_refs.refs_for("risk_facet"),
                source_vocabulary_refs=(_CRITIC_REF, _CHALLENGE_REF),
                derivation_rule_ref=f"{_FACET_RULE_VERSION}:risk_facet",
            ),
            method_need=UniversalPolicyMethodNeedFacet(
                value=method_need,
                concept_spine_refs=concept_spine_refs.refs_for("method_need"),
                source_vocabulary_refs=(_IR_METHOD_REF, _IR_TEMPORAL_REF),
                derivation_rule_ref=method_rule_ref,
            ),
            population_predicate=UniversalPolicyPopulationPredicateFacet(
                value=population,
                concept_spine_refs=concept_spine_refs.refs_for("population_predicate"),
                source_vocabulary_refs=(_POLICY_SPEC_REF, _CANDIDATE_REF),
                derivation_rule_ref=_population_rule_ref(population),
            ),
            geography_predicate=UniversalPolicyGeographyPredicateFacet(
                value=geography,
                concept_spine_refs=concept_spine_refs.refs_for("geography_predicate"),
                source_vocabulary_refs=(_POLICY_SPEC_REF, _CANDIDATE_REF),
                derivation_rule_ref=_GEOGRAPHY_RULE,
            ),
            time_predicate=UniversalPolicyTimePredicateFacet(
                value=time_predicate,
                concept_spine_refs=concept_spine_refs.refs_for("time_predicate"),
                source_vocabulary_refs=(_IR_TEMPORAL_REF,),
                derivation_rule_ref=f"{_FACET_RULE_VERSION}:time_predicate",
            ),
        ),
        blockers=warnings,
    )


def _instrument_type(normalized: NormalizedPolicyIntent) -> UniversalPolicyInstrumentType | None:
    for value, terms in _INSTRUMENT_RULES:
        if normalized.has_any(*terms) or (
            value == "service" and "service" in normalized.intervention_kinds
        ):
            return value
    return None


def _targeting_type(normalized: NormalizedPolicyIntent) -> UniversalPolicyTargetingType | None:
    if normalized.intervention_kinds:
        target = _population_predicate(normalized)
        if target == "renters":
            return "categorical"
        if target == "low_income_renters":
            return "means_tested"
    if normalized.income_qualified_renters or normalized.has_any(
        "means_tested", "low_income", "poverty"
    ):
        return "means_tested"
    if normalized.has_any("msme", "msmes", "children", "renters", "patients", "students"):
        return "categorical"
    if normalized.has_any("region", "oblast", "rural", "urban", "municipal"):
        return "geographic"
    if normalized.has_any("sector", "industry"):
        return "sectoral"
    if normalized.has_any("risk"):
        return "risk_based"
    if normalized.has_any("all", "universal"):
        return "universal"
    return None


def _delivery_channel(normalized: NormalizedPolicyIntent) -> UniversalPolicyDeliveryChannel | None:
    for value, terms in _DELIVERY_RULES:
        if normalized.has_any(*terms):
            return value
    return None


def _funding_channel(normalized: NormalizedPolicyIntent) -> UniversalPolicyFundingChannel | None:
    if normalized.has_any("concessional"):
        return "concessional_credit"
    if normalized.has_any("budget", "appropriation", "municipal"):
        return "budget_appropriation"
    if normalized.has_any("tax", "earmarked"):
        return "earmarked_tax"
    if normalized.has_any("donor", "grant"):
        return "donor_grant"
    if normalized.has_any("fee"):
        return "user_fee"
    if normalized.has_any("mandate"):
        return "regulatory_mandate"
    return None


def _risk_facet(normalized: NormalizedPolicyIntent) -> UniversalPolicyRiskFacet | None:
    if normalized.has_any("means_tested", "low_income", "threshold"):
        return "fairness_threshold_reversal"
    if normalized.has_any("children", "rural", "equity", "coverage"):
        return "equity_harm"
    if normalized.has_any("credit", "budget", "appropriation", "guarantee"):
        return "budget_feasibility"
    if normalized.has_any("privacy", "pii", "patient"):
        return "privacy_pii"
    if normalized.has_any("transport", "external_validity"):
        return "transportability"
    if normalized.has_any("gaming", "strategic"):
        return "strategic_gaming"
    return None


def _method_need(normalized: NormalizedPolicyIntent) -> tuple[IdentificationMode, str]:
    if normalized.identification_modes:
        return normalized.identification_modes[0], (
            IDENTIFICATION_MODE_EXPLICIT_POLICY_SPEC_DERIVATION_RULE_REF
        )
    if normalized.has_any("phase", "phased", "rollout", "sequence"):
        return IdentificationMode.SEQUENTIAL, (
            IDENTIFICATION_MODE_INFERRED_SEQUENTIAL_DERIVATION_RULE_REF
        )
    return IdentificationMode.POINT_IDENTIFIED, (
        IDENTIFICATION_MODE_DEFAULT_POINT_DERIVATION_RULE_REF
    )


def _population_predicate(
    normalized: NormalizedPolicyIntent,
) -> UniversalPopulationPredicate | None:
    for value, terms, _fallbacks in _POPULATION_RULES:
        if _population_match_terms(normalized, value, terms):
            return value
    return None


def _population_match_terms(
    normalized: NormalizedPolicyIntent,
    value: str,
    terms: tuple[str, ...],
) -> tuple[str, ...]:
    """Match a population without promoting ambiguous universal qualifiers."""
    if normalized.intervention_kinds and value != "all_residents":
        for declared in normalized.target_population_terms:
            name = "_".join(declared.casefold().replace("-", " ").split())
            if name == value or (name == "msme" and value == "msmes"):
                return (name,)
        return ()
    if value in {"renters", "low_income_renters"}:
        tokens = normalized.narrative_tokens
        qualified = normalized.income_qualified_renters
        if value == "low_income_renters":
            return ("low_income_renters",) if qualified else ()
        return ("renters",) if "renters" in tokens and not qualified else ()
    if value != "all_residents":
        return tuple(term for term in terms if normalized.has_any(term))

    for declared in normalized.target_population_terms:
        alias = " ".join(declared.casefold().replace("_", " ").replace("-", " ").split())
        if alias in {"all", "all residents", "residents"}:
            return (f"target_population_terms:{alias}",)

    if normalized.has_explicit_all_residents_token:
        return ("all_residents",)
    if normalized.has_explicit_all_residents_phrase:
        return ("all", "residents")
    return ()


def _selector_disclosures(
    normalized: NormalizedPolicyIntent,
) -> tuple[dict[str, JsonValue], ...]:
    """Retain every applicable existing exclusive-axis selector and its role."""
    rule_rows = (
        *(("instrument_type", value, terms, ()) for value, terms in _INSTRUMENT_RULES),
        *(("delivery_channel", value, terms, ()) for value, terms in _DELIVERY_RULES),
        *(("population_predicate", *row) for row in _POPULATION_RULES),
    )
    disclosures: list[dict[str, JsonValue]] = []
    for facet_name, value, terms, fallbacks in rule_rows:
        matched_terms = (
            list(_population_match_terms(normalized, value, terms))
            if facet_name == "population_predicate"
            else [term for term in terms if normalized.has_any(term)]
        )
        if (
            facet_name == "instrument_type"
            and value == "service"
            and "service" in normalized.intervention_kinds
            and "service" not in matched_terms
        ):
            matched_terms.append("InterventionSpec.kind:service")
        if not matched_terms:
            continue
        role = (
            "inferential_fallback"
            if all(term in fallbacks for term in matched_terms)
            else "explicit_controlled_token"
        )
        disclosures.append(
            {
                "facet_name": facet_name,
                "candidate_value": value,
                "matched_terms": [*matched_terms],
                "rule_ref": _facet_selector_rule_ref(facet_name, value),
                "evidence_role": role,
            }
        )
    return tuple(disclosures)


def _population_rule_ref(value: str) -> str:
    return (
        _RENTER_RULE
        if value in {"renters", "low_income_renters"}
        else _POPULATION_FACET_RULE_VERSION
    )


def _facet_selector_rule_ref(facet_name: str, value: str) -> str:
    if facet_name == "population_predicate":
        return f"{_population_rule_ref(value)}:{value}"
    if facet_name == "instrument_type":
        return f"{_INSTRUMENT_RULE}:{value}"
    return f"{_FACET_RULE_VERSION}:{facet_name}:{value}"


def _ambiguity_warnings(
    disclosures: tuple[dict[str, JsonValue], ...],
) -> tuple[UniversalPolicyGrammarBlocker, ...]:
    warnings: list[UniversalPolicyGrammarBlocker] = []
    for facet_name in ("instrument_type", "delivery_channel", "population_predicate"):
        choices = [record for record in disclosures if record["facet_name"] == facet_name]
        if len(choices) <= 1 and not any(
            record["evidence_role"] == "inferential_fallback" for record in choices
        ):
            continue
        warnings.append(
            UniversalPolicyGrammarBlocker(
                code="policy_grammar_facet_choice_not_scoped",
                severity="warning",
                message=(
                    f"The {facet_name} projection uses controlled selector precedence or "
                    "an inferential fallback. These candidate choices do not establish "
                    "component scope or complete interpretation of the unstructured intent."
                ),
                facet_name=facet_name,
                pattern_refs=("P10", "P33", "P37"),
                missing_capability_label="semantic_test_missing",
                details={
                    "selector_candidates": choices,
                    "semantic_scope_provenance": "not_established",
                    "supported_envelope": "controlled_selector_candidate_only",
                },
            )
        )
    return tuple(warnings)


_REGION_ALIASES: dict[str, UniversalGeographyPredicate] = {
    "rural": "rural",
    "rural_regions": "rural",
    "urban": "urban",
    "urban_regions": "urban",
    "municipal": "municipal",
    "city": "municipal",
    "state_or_region": "state_or_region",
    "oblast": "state_or_region",
    "region": "state_or_region",
    "regions": "state_or_region",
    "state": "state_or_region",
    "displacement_affected": "displacement_affected",
    "national": "national",
}


def _conflicting_region_terms(normalized: NormalizedPolicyIntent) -> list[str]:
    """Preserve the difference between a missing territory and conflicting hints."""
    if (
        normalized.intervention_kinds
        or normalized.target_population_terms
        or normalized.target_region_terms
    ):
        terms = {
            _REGION_ALIASES.get(term.strip().casefold()) for term in normalized.target_region_terms
        }
        known = {term for term in terms if term is not None}
    else:
        known = {"rural", "urban", "national"}.intersection(normalized.narrative_tokens)
    return sorted(known) if len(known) > 1 else []


def _geography_predicate(normalized: NormalizedPolicyIntent) -> UniversalGeographyPredicate | None:
    """Keep jurisdiction, geographic scope and narrative hints separate."""
    if (
        normalized.intervention_kinds
        or normalized.target_population_terms
        or normalized.target_region_terms
    ):
        declarations = {
            _REGION_ALIASES.get(term.strip().casefold()) for term in normalized.target_region_terms
        }
        return declarations.pop() if len(declarations) == 1 else None

    # Text-only profiles support compilation hints, never issuer-derived scope.
    if _conflicting_region_terms(normalized):
        return None
    for token in (
        "rural",
        "urban",
        "municipal",
        "city",
        "oblast",
        "region",
        "regions",
        "state",
        "national",
        "displacement_affected",
    ):
        if token in normalized.narrative_tokens:
            return _REGION_ALIASES[token]
    if {"displaced", "displacement"}.intersection(normalized.narrative_tokens):
        return "displacement_affected"
    return None


def _time_predicate(normalized: NormalizedPolicyIntent) -> UniversalTimePredicate | None:
    if normalized.has_any("phase", "phased", "rollout"):
        return "phased_rollout"
    if normalized.has_any("annual", "2026"):
        return "annual"
    if normalized.has_any("multi_year", "multi", "years"):
        return "multi_year"
    if normalized.has_any("trigger"):
        return "event_triggered"
    if normalized.has_any("retroactive"):
        return "retroactive"
    return None


__all__ = [
    "FACET_NAMES",
    "FacetDerivationResult",
    "derive_facets",
    "identification_mode_origin_for_rule",
]
