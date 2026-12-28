from __future__ import annotations

import importlib

import polisyos.core.contracts as core_contracts
import polisyos.foundry as foundry


def test_foundry_model_state_facade_preserves_owner_objects() -> None:
    """Stable Foundry exports remain the exact model-state owner objects."""
    owner = importlib.import_module("polisyos.foundry.model_state_slots")
    names = {
        "BoundModelState",
        "ModelScalarStateAccessError",
        "bind_model_agent_boolean_state",
        "bind_model_state",
        "load_model_agent_boolean_state_seed",
        "read_model_agent_boolean_state_slot",
        "read_model_scalar_state_slot",
        "seed_model_agent_boolean_state",
        "write_model_scalar_state_slot",
    }

    assert names <= set(foundry.__all__)
    for name in names:
        assert getattr(foundry, name) is getattr(owner, name)


def test_core_contract_facade_preserves_deep_contract_owner_objects() -> None:
    """Runtime-facing contracts resolve through the stable Core facade."""
    foundry_contracts = importlib.import_module("polisyos.core.contracts.foundry")
    model_state_layout = importlib.import_module("polisyos.core.contracts.model_state_layout")
    names = {
        "FoundryInputBindings": foundry_contracts,
        "MethodArtifactOutputRef": foundry_contracts,
        "ModelAgentBooleanStateSeedRef": model_state_layout,
    }

    assert set(names) <= set(core_contracts.__all__)
    for name, owner in names.items():
        assert getattr(core_contracts, name) is getattr(owner, name)
