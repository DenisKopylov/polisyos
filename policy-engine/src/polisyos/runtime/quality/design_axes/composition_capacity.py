"""Resolve the trusted participant budget for a selected native composition."""

from __future__ import annotations

from polisyos.core.contracts import ResolvedLimit

NATIVE_COMPOSITION_OPERATION = "native_composition_participants"
NATIVE_COMPOSITION_UNIT = "participants"
LEGACY_DISCOVERY_MODULES = 40
COUPLING_GRAPH_WIRE_MODULES = 80


def require_composition_capacity(
    profile: ResolvedLimit | None, participants: int
) -> ResolvedLimit | None:
    """Check the independently selected participant budget and current graph contract.

    The legacy route accepts up to 40. A larger selected set requires an
    executor-supplied profile. The existing coupling-graph wire contract is a
    separate limit of 80; this function does not treat a higher budget as an
    extension of that contract or as evidence of independent interactions.
    """
    if type(participants) is not int or participants < 0:
        raise ValueError("composition_participant_count_invalid")
    if participants > COUPLING_GRAPH_WIRE_MODULES:
        raise ValueError("composition_coupling_graph_wire_capacity_exceeded")
    if profile is None:
        if participants > LEGACY_DISCOVERY_MODULES:
            raise ValueError("composition_participant_profile_required")
        return None
    checked = ResolvedLimit.model_validate(profile.model_dump(mode="python"))
    if checked.operation != NATIVE_COMPOSITION_OPERATION or checked.unit != NATIVE_COMPOSITION_UNIT:
        raise ValueError("composition_participant_profile_scope_mismatch")
    if checked.reason != "bounded" or checked.effective is None:
        raise ValueError("composition_participant_capacity_not_established")
    if participants > checked.effective:
        raise ValueError("composition_participant_budget_exceeded")
    return checked
