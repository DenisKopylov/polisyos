"""Downstream consumer guards for compiled universal policy design cases."""

from __future__ import annotations

from polisyos.core import contracts

from .authority import COMPILATION_ONLY_PURPOSES
from .facets import identification_mode_origin_for_rule

UniversalPolicyAuthorityPurpose = contracts.UniversalPolicyAuthorityPurpose
UniversalPolicyDesignCase = contracts.UniversalPolicyDesignCase


class PolicyGrammarConsumerError(ValueError):
    """Raised when a compiled grammar artifact cannot be consumed safely."""


def require_compiled_universal_policy_design_case(
    case: UniversalPolicyDesignCase,
) -> UniversalPolicyDesignCase:
    """Return a case only when W6.A facets are present and consumer-safe."""
    if case.status == "blocked":
        raise PolicyGrammarConsumerError("universal policy design case is blocked")
    if case.status == "candidate_unverified":
        raise PolicyGrammarConsumerError("candidate_unverified case cannot feed obligations")
    if case.facets is None and not case.components:
        raise PolicyGrammarConsumerError("universal policy design case has no compiled facets")
    return case


def facet_snapshots_for_obligation_graph(
    case: UniversalPolicyDesignCase,
) -> tuple[dict[str, object], ...]:
    """Project W6.A facets into the W6.C parallel interface schema.

    The obligation graph consumes field-level facet snapshots instead of the
    policy-grammar implementation. Keeping the bridge here gives downstream
    compilers stable semantic grounding without duplicating facet derivation.
    """

    compiled = require_compiled_universal_policy_design_case(case)
    facets = compiled.facets
    warnings = _grammar_warnings(compiled)
    limitation_metadata: dict[str, object] = (
        {
            "grammar_limitations": tuple(blocker.code for blocker in warnings),
            "grammar_limitation_messages": tuple(blocker.message for blocker in warnings),
            "grammar_limitation_details": tuple(blocker.details for blocker in warnings),
            "semantic_scope_provenance": "not_established",
        }
        if warnings
        else {}
    )
    if compiled.components:
        component_rows: list[dict[str, object]] = []
        for component in compiled.components:
            component_facets = component.facets
            scope = ":".join(
                (
                    _facet_value(component_facets.population_predicate),
                    _facet_value(component_facets.geography_predicate),
                )
            )
            for facet in component_facets.iter_facets():
                component_rows.append(
                    {
                        "facet_id": (
                            f"{compiled.case_id}:component:{component.component_id}:"
                            f"{facet.facet_name}"
                        ),
                        "facet_type": facet.facet_name,
                        "value": _facet_value(facet),
                        "concept_ref": facet.concept_spine_refs[0],
                        "scope": scope,
                        "authority_profile": compiled.authority_profile.profile_id,
                        "temporal_window": _facet_value(component_facets.time_predicate),
                        "metadata": {
                            "component_id": component.component_id,
                            "source_intervention_sha256": component.source_intervention_sha256,
                            "source_intent_sha256": compiled.source_intent_sha256,
                            "grammar_case_schema_version": compiled.schema_version,
                            "case_id": compiled.case_id,
                            "intent_id": compiled.intent_id,
                            "concept_spine_refs": list(facet.concept_spine_refs),
                            "source_vocabulary_refs": list(facet.source_vocabulary_refs),
                            "derivation_rule_ref": facet.derivation_rule_ref,
                            **_method_origin_metadata(facet.facet_name, facet.derivation_rule_ref),
                            "source_contract_refs": list(component.source_contract_refs),
                            "component_limitations": tuple(blocker.code for blocker in warnings),
                            "component_limitation_messages": tuple(
                                blocker.message for blocker in warnings
                            ),
                            **limitation_metadata,
                        },
                    }
                )
        return tuple(component_rows)
    if facets is None:
        raise PolicyGrammarConsumerError("universal policy design case has no compiled facets")
    scope = ":".join(
        (
            _facet_value(facets.population_predicate),
            _facet_value(facets.geography_predicate),
        )
    )
    authority_profile = compiled.authority_profile.profile_id
    temporal_window = _facet_value(facets.time_predicate)
    rows: list[dict[str, object]] = []
    for facet in facets.iter_facets():
        rows.append(
            {
                "facet_id": f"{compiled.case_id}:{facet.facet_name}",
                "facet_type": facet.facet_name,
                "value": _facet_value(facet),
                "concept_ref": facet.concept_spine_refs[0],
                "scope": scope,
                "authority_profile": authority_profile,
                "temporal_window": temporal_window,
                "metadata": {
                    "case_id": compiled.case_id,
                    "intent_id": compiled.intent_id,
                    "concept_spine_refs": list(facet.concept_spine_refs),
                    "source_vocabulary_refs": list(facet.source_vocabulary_refs),
                    "derivation_rule_ref": facet.derivation_rule_ref,
                    **_method_origin_metadata(facet.facet_name, facet.derivation_rule_ref),
                    **limitation_metadata,
                    **(
                        {
                            "source_intent_sha256": compiled.source_intent_sha256,
                            "grammar_case_schema_version": compiled.schema_version,
                        }
                        if compiled.schema_version == "policyos.universal_policy_design_case.v2"
                        else {}
                    ),
                },
            }
        )
    return tuple(rows)


def assert_authority_slot_eligible(
    case: UniversalPolicyDesignCase,
    purpose: UniversalPolicyAuthorityPurpose,
) -> UniversalPolicyDesignCase:
    """Fail closed when a compiled case is read as unsupported authority."""
    require_compiled_universal_policy_design_case(case)
    if purpose in case.authority_envelope.may_not_use_for:
        raise PolicyGrammarConsumerError(f"case may_not_use_for {purpose}")
    if purpose not in case.authority_envelope.authoritative_for:
        raise PolicyGrammarConsumerError(f"case is not authoritative_for {purpose}")
    if purpose not in COMPILATION_ONLY_PURPOSES:
        # Projections label every grammar warning as unestablished scope.
        if _grammar_warnings(case):
            raise PolicyGrammarConsumerError(f"semantic scope is not established for {purpose}")
        # A grammar case is compilation-only. A profile naming a protected
        # purpose does not supply independent, content-bound authority evidence.
        raise PolicyGrammarConsumerError(f"compilation-only case cannot establish {purpose}")
    return case


def _grammar_warnings(
    case: UniversalPolicyDesignCase,
) -> tuple[contracts.UniversalPolicyGrammarBlocker, ...]:
    """Use the same unresolved-scope signal in projections and authority checks."""
    return tuple(blocker for blocker in case.blockers if blocker.severity == "warning")


def _facet_value(facet: object) -> str:
    value = getattr(facet, "value", facet)
    enum_value = getattr(value, "value", value)
    text = str(enum_value).strip()
    if not text:
        raise PolicyGrammarConsumerError("facet snapshot value is empty")
    return text


def _method_origin_metadata(facet_name: str, rule_ref: str) -> dict[str, str]:
    if facet_name != "method_need":
        return {}
    return {"identification_mode_origin": identification_mode_origin_for_rule(rule_ref)}


__all__ = [
    "PolicyGrammarConsumerError",
    "assert_authority_slot_eligible",
    "facet_snapshots_for_obligation_graph",
    "require_compiled_universal_policy_design_case",
]
