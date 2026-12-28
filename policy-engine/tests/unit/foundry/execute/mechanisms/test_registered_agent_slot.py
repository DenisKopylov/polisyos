from __future__ import annotations

import jax
import jax.numpy as jnp
import numpy as np
import pytest

from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.execute.mechanisms import RegisteredAgentBooleanSlotSetMechanism
from polisyos.foundry.methods.catalog.mechanism.runtime_registry import (
    create_mechanism_from_spec,
    get_mechanism_descriptor,
)
from polisyos.ir.kernel.mechanisms import (
    DEFAULT_MECHANISM_REGISTRY,
    resolve_mechanism_slots,
)


def test_registered_agent_slot_set_emits_value_and_exact_mask() -> None:
    state = GlobalState.empty(n_agents=4, n_firms=1)
    key = jax.random.PRNGKey(7)
    target_mask = jnp.asarray([False, True, False, True], dtype=jnp.bool_)
    mechanism = RegisteredAgentBooleanSlotSetMechanism(
        slot_id="outcome.service_completed",
        value=True,
    )

    initialized_state, initialized_key = mechanism.init_state(state, key)
    patch_map, next_key = mechanism.emit_patches(
        initialized_state,
        initialized_key,
        target_mask=target_mask,
    )

    assert initialized_state is state
    assert np.array_equal(np.asarray(initialized_key), np.asarray(key))
    assert np.array_equal(np.asarray(next_key), np.asarray(key))
    assert patch_map.keys() == {"outcome.service_completed"}
    assert len(patch_map["outcome.service_completed"]) == 1
    record = patch_map["outcome.service_completed"][0]
    assert record["value"] is True
    assert np.array_equal(np.asarray(record["active"]), np.asarray(target_mask))


def test_registered_agent_slot_set_preserves_false_as_a_value() -> None:
    state = GlobalState.empty(n_agents=3, n_firms=1)
    mechanism = RegisteredAgentBooleanSlotSetMechanism(
        slot_id="outcome.service_completed",
        value=False,
    )

    patch_map, _ = mechanism.emit_patches(
        state,
        jax.random.PRNGKey(11),
        target_mask=jnp.asarray([True, False, True], dtype=jnp.bool_),
    )

    assert patch_map["outcome.service_completed"][0]["value"] is False
    assert np.array_equal(
        np.asarray(patch_map["outcome.service_completed"][0]["active"]),
        np.asarray([True, False, True]),
    )


@pytest.mark.parametrize(
    ("slot_id", "value", "code"),
    [
        ("", True, "registered_agent_slot_set_slot_id_invalid"),
        (" outcome.service_completed ", True, "registered_agent_slot_set_slot_id_invalid"),
        ("outcome.service_completed", 1, "registered_agent_slot_set_value_must_be_bool"),
    ],
)
def test_registered_agent_slot_set_rejects_untyped_params(
    slot_id: str,
    value: object,
    code: str,
) -> None:
    with pytest.raises(ValueError, match=code):
        RegisteredAgentBooleanSlotSetMechanism(slot_id=slot_id, value=value)  # type: ignore[arg-type]


def test_registered_agent_slot_set_rejects_absent_or_malformed_target_mask() -> None:
    state = GlobalState.empty(n_agents=3, n_firms=1)
    mechanism = RegisteredAgentBooleanSlotSetMechanism(
        slot_id="outcome.service_completed",
        value=True,
    )
    key = jax.random.PRNGKey(13)

    with pytest.raises(ValueError, match="registered_agent_slot_set_target_mask_required"):
        mechanism.emit_patches(state, key)
    with pytest.raises(ValueError, match="registered_agent_slot_set_target_mask_shape_mismatch"):
        mechanism.emit_patches(state, key, target_mask=jnp.asarray([True, False]))
    with pytest.raises(ValueError, match="registered_agent_slot_set_target_mask_must_be_bool"):
        mechanism.emit_patches(state, key, target_mask=jnp.asarray([1, 0, 1]))


def test_registered_agent_slot_set_is_registered_and_declares_dynamic_slot_write() -> None:
    params = {"slot_id": "outcome.service_completed", "value": True}
    spec = DEFAULT_MECHANISM_REGISTRY.mechanisms["registered_agent_slot_set"]

    resolved_slots = resolve_mechanism_slots(spec, params)
    descriptor = get_mechanism_descriptor("registered_agent_slot_set")
    mechanism = create_mechanism_from_spec(
        "registered_agent_slot_set",
        params,
        n_agents=3,
        n_firms=0,
        mechanism_spec=spec,
        selected_fidelity="fluid",
    )

    assert resolved_slots == (
        ["outcome.service_completed"],
        ["outcome.service_completed"],
    )
    assert descriptor.mechanism_type == "registered_agent_slot_set"
    assert type(mechanism) is RegisteredAgentBooleanSlotSetMechanism


def test_registered_agent_slot_set_compilation_refuses_missing_slot_identity() -> None:
    spec = DEFAULT_MECHANISM_REGISTRY.mechanisms["registered_agent_slot_set"]

    with pytest.raises(ValueError, match="registered_agent_slot_set_slot_id_required"):
        resolve_mechanism_slots(spec, {"value": False})
    with pytest.raises(ValueError, match="registered_agent_slot_set_slot_id_required"):
        resolve_mechanism_slots(spec, {"slot_id": " outcome.service_completed ", "value": False})
