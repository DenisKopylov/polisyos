"""Candidate-only assignment to one registered per-agent Boolean slot."""

from __future__ import annotations

from typing import Any

import jax
import jax.numpy as jnp

from polisyos.foundry.contracts.fidelity import FidelityLevel
from polisyos.foundry.contracts.mechanism import ComplexMechanism, PatchMap
from polisyos.foundry.contracts.state import GlobalState


class RegisteredAgentBooleanSlotSetMechanism(ComplexMechanism):
    """Emit a typed candidate assignment for selected agents in a registered slot.

    The mechanism only emits a state patch. It does not create an observed event,
    establish a service outcome, or grant policy authority. The selected slot's
    registry contract and persisted presence are checked by the patch consumer.
    """

    slot_id: str
    value: bool

    def __init__(
        self,
        *,
        slot_id: str,
        value: bool,
        fidelity: FidelityLevel = FidelityLevel.SURROGATE_FLUID,
        debug_mode: bool = False,
    ) -> None:
        if type(slot_id) is not str or not slot_id or slot_id.strip() != slot_id:
            raise ValueError("registered_agent_slot_set_slot_id_invalid")
        if type(value) is not bool:
            raise ValueError("registered_agent_slot_set_value_must_be_bool")
        if type(debug_mode) is not bool:
            raise ValueError("registered_agent_slot_set_debug_mode_invalid")
        self.slot_id = slot_id
        self.value = value
        self.fidelity = fidelity
        self.debug_mode = debug_mode

    def init_state(self, state: GlobalState, key: jax.Array) -> tuple[GlobalState, jax.Array]:
        """Return the supplied state and random key unchanged."""
        return state, key

    def emit_patches(
        self,
        state: GlobalState,
        key: jax.Array,
        *,
        target_mask: Any = None,
    ) -> tuple[PatchMap, jax.Array]:
        """Emit the Boolean value and exact per-agent selection mask.

        An absent selector is refused: callers must use an explicit selector or
        an empty actuation selection. ``active`` is carried to the patch VM so
        unselected agents retain both their value and presence bit.
        """
        if target_mask is None:
            raise ValueError("registered_agent_slot_set_target_mask_required")
        mask = jnp.asarray(target_mask)
        expected_shape = (int(state.agents.size),)
        if mask.ndim != 1 or mask.shape != expected_shape:
            raise ValueError("registered_agent_slot_set_target_mask_shape_mismatch")
        if mask.dtype != jnp.dtype(jnp.bool_):
            raise ValueError("registered_agent_slot_set_target_mask_must_be_bool")
        return {self.slot_id: [{"value": self.value, "active": mask}]}, key


__all__ = ["RegisteredAgentBooleanSlotSetMechanism"]
