"""Authority-profile binding for universal policy grammar compilation."""

from __future__ import annotations

from polisyos.core import contracts

UniversalAuthorityProfile = contracts.UniversalAuthorityProfile
UniversalPolicyAuthorityPurpose = contracts.UniversalPolicyAuthorityPurpose
UniversalPolicyGrammarAuthorityEnvelope = contracts.UniversalPolicyGrammarAuthorityEnvelope
UniversalPolicyGrammarStatus = contracts.UniversalPolicyGrammarStatus

_LLM_PROTECTED_PURPOSES: tuple[UniversalPolicyAuthorityPurpose, ...] = (
    "legal_authority",
    "data_authority",
    "method_authority",
    "closeout_authority",
    "publication_authority",
)
COMPILATION_ONLY_PURPOSES: frozenset[UniversalPolicyAuthorityPurpose] = frozenset(
    {"compilation_facets", "projection_diagnostic"}
)


def withheld_authority_purposes(
    profile: UniversalAuthorityProfile,
) -> tuple[UniversalPolicyAuthorityPurpose, ...]:
    """Identify requested purposes a compilation-only producer cannot establish."""
    return _dedupe(
        tuple(
            purpose
            for purpose in profile.authoritative_for
            if purpose not in COMPILATION_ONLY_PURPOSES
        )
    )


def bind_authority_profile(
    profile: UniversalAuthorityProfile,
) -> UniversalPolicyGrammarAuthorityEnvelope:
    """Bind a request authority profile into a compiler authority envelope."""
    withheld = withheld_authority_purposes(profile)
    may_not_use_for = _dedupe((*profile.may_not_use_for, *_llm_may_not_use_for(profile), *withheld))
    return UniversalPolicyGrammarAuthorityEnvelope(
        profile_id=profile.profile_id,
        authority_type=profile.authority_type,
        source_classification=profile.source_classification,
        authoritative_for=tuple(
            purpose for purpose in profile.authoritative_for if purpose in COMPILATION_ONLY_PURPOSES
        ),
        may_not_use_for=may_not_use_for,
        rule_version_ref=profile.rule_version_ref,
    )


def status_for_authority_profile(
    profile: UniversalAuthorityProfile,
    *,
    blocked: bool,
    has_candidate: bool,
) -> UniversalPolicyGrammarStatus:
    """Return the local grammar status implied by blockers and source classification."""
    if blocked:
        return "blocked"
    if has_candidate or profile.source_classification.startswith("llm_"):
        return "candidate_unverified"
    return "compiled"


def _llm_may_not_use_for(
    profile: UniversalAuthorityProfile,
) -> tuple[UniversalPolicyAuthorityPurpose, ...]:
    if profile.source_classification.startswith("llm_"):
        return _LLM_PROTECTED_PURPOSES
    return ()


def _dedupe(
    values: tuple[UniversalPolicyAuthorityPurpose, ...],
) -> tuple[UniversalPolicyAuthorityPurpose, ...]:
    deduped: list[UniversalPolicyAuthorityPurpose] = []
    for value in values:
        if value in deduped:
            continue
        deduped.append(value)
    return tuple(deduped)


__all__ = ["bind_authority_profile", "status_for_authority_profile"]
