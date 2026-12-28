"""Select a candidate domain without assigning semantic or source authority."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class CandidateDomainSelection:
    """Selected candidate label and the unresolved source of that selection."""

    name: str
    status: Literal["unknown", "candidate", "contested"]
    source: Literal["unresolved", "user_hint", "llm_candidate"]


def candidate_domain_name(value: str | None) -> str | None:
    """Return a declared name, keeping reserved unknown labels unresolved."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("candidate domain name must be text or None")
    cleaned = value.strip()
    return (
        cleaned
        if cleaned and cleaned.casefold() not in {"custom", "unknown", "unspecified"}
        else None
    )


def select_candidate_domain(
    user_hint: str | None,
    llm_candidate: str | None,
) -> CandidateDomainSelection:
    """Preserve an explicit hint and mark a conflicting model name as contested.

    The selected label is a candidate description. It cannot establish an
    ontology mapping, source authority, or admissibility by itself.
    """
    declared = candidate_domain_name(user_hint)
    proposed = candidate_domain_name(llm_candidate)
    if declared is not None:
        status: Literal["candidate", "contested"] = (
            "contested" if proposed and proposed.casefold() != declared.casefold() else "candidate"
        )
        return CandidateDomainSelection(name=declared, status=status, source="user_hint")
    if proposed is not None:
        return CandidateDomainSelection(name=proposed, status="candidate", source="llm_candidate")
    return CandidateDomainSelection(name="custom", status="unknown", source="unresolved")
