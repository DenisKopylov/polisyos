from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace

import numpy as np
import pytest

from polisyos.core.contracts.foundry import FoundryInputBindingRule
from polisyos.foundry.data_plane.bindings import (
    _recompute_registered_sql_state,
    prepare_input_bindings,
)
from polisyos.ir.kernel.slots import DEFAULT_SLOT_REGISTRY


def _rules() -> list[FoundryInputBindingRule]:
    return [
        FoundryInputBindingRule(
            binding_id="baseline",
            source_path="baseline",
            target_slot_id="agents.income",
            entity_id_source_path="agent_id",
        ),
        FoundryInputBindingRule(
            binding_id="scenario",
            source_path="scenario",
            target_slot_id="agents.reported_income",
            entity_id_source_path="agent_id",
        ),
    ]


def _materialize(payload: list[dict[str, object]]) -> dict[str, np.ndarray]:
    snapshot = SimpleNamespace(data_ref=SimpleNamespace(kind="fabric.tabular_payload"))
    encoded, _ = _recompute_registered_sql_state(
        None,  # The first-profile row-to-state path does not access CAS.
        snapshot=snapshot,
        payload=payload,
        slot_registry=DEFAULT_SLOT_REGISTRY,
        rules=_rules(),
    )
    with np.load(BytesIO(encoded), allow_pickle=False) as state:
        return {name: np.array(state[name], copy=True) for name in state.files}


def test_sql_state_vectors_align_rows_and_state_identity_by_explicit_key() -> None:
    payload = [
        {"agent_id": 9, "baseline": 90.0, "scenario": 99.0},
        {"agent_id": 2, "baseline": 20.0, "scenario": 21.0},
    ]

    state = _materialize(payload)

    np.testing.assert_array_equal(state["agents.agent_id"], [2, 9])
    np.testing.assert_array_equal(state["agents.income"], [20.0, 90.0])
    np.testing.assert_array_equal(state["agents.reported_income"], [21.0, 99.0])


def test_sql_state_vector_key_value_permutation_changes_replayed_state() -> None:
    original = _materialize(
        [
            {"agent_id": 9, "baseline": 90.0, "scenario": 99.0},
            {"agent_id": 2, "baseline": 20.0, "scenario": 21.0},
        ]
    )
    changed = _materialize(
        [
            {"agent_id": 9, "baseline": 90.0, "scenario": 21.0},
            {"agent_id": 2, "baseline": 20.0, "scenario": 99.0},
        ]
    )

    assert np.mean(original["agents.reported_income"]) == np.mean(changed["agents.reported_income"])
    np.testing.assert_array_equal(original["agents.agent_id"], changed["agents.agent_id"])
    assert not np.array_equal(original["agents.reported_income"], changed["agents.reported_income"])


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (
            [
                {"agent_id": 2, "baseline": 20.0, "scenario": 21.0},
                {"agent_id": 2, "baseline": 90.0, "scenario": 99.0},
            ],
            "registered_sql_state_vector_entity_id_duplicate",
        ),
        (
            [{"agent_id": True, "baseline": 20.0, "scenario": 21.0}],
            "registered_sql_state_vector_entity_id_invalid",
        ),
        (
            [{"agent_id": 2, "baseline": 20.0}],
            "registered_sql_state_vector_value_invalid",
        ),
        (
            [{"agent_id": 2, "baseline": float("nan"), "scenario": 21.0}],
            "registered_sql_state_vector_value_invalid",
        ),
        (
            [{"agent_id": 2, "baseline": 20.0, "scenario": 21.0, "agents": {}}],
            "registered_sql_state_vector_agent_identity_collision",
        ),
    ],
)
def test_sql_state_vector_replay_refuses_unproven_row_alignment(
    payload: list[dict[str, object]], error: str
) -> None:
    snapshot = SimpleNamespace(data_ref=SimpleNamespace(kind="fabric.tabular_payload"))

    with pytest.raises(ValueError, match=error):
        _recompute_registered_sql_state(
            None,
            snapshot=snapshot,
            payload=payload,
            slot_registry=DEFAULT_SLOT_REGISTRY,
            rules=_rules(),
        )


def test_sql_state_vector_replay_refuses_mixed_or_mutating_rules() -> None:
    snapshot = SimpleNamespace(data_ref=SimpleNamespace(kind="fabric.tabular_payload"))
    payload = [{"agent_id": 2, "baseline": 20.0, "scenario": 21.0}]
    mixed = _rules()
    mixed[1] = mixed[1].model_copy(update={"entity_id_source_path": None})

    with pytest.raises(ValueError, match="registered_sql_state_vector_mixed_rules_not_established"):
        _recompute_registered_sql_state(
            None,
            snapshot=snapshot,
            payload=payload,
            slot_registry=DEFAULT_SLOT_REGISTRY,
            rules=mixed,
        )

    mutating = _rules()
    mutating[0] = mutating[0].model_copy(
        update={"transforms": [{"op": "round", "params": {"digits": 0}}]}
    )
    with pytest.raises(ValueError, match="registered_sql_state_vector_rule_mutates_or_defaults"):
        _recompute_registered_sql_state(
            None,
            snapshot=snapshot,
            payload=payload,
            slot_registry=DEFAULT_SLOT_REGISTRY,
            rules=mutating,
        )


def test_keyed_sql_rules_require_registered_sql_admission_before_binding() -> None:
    with pytest.raises(ValueError, match="registered_sql_state_vector_admission_required"):
        prepare_input_bindings(
            None,  # The missing admission is rejected before any store access.
            data_snapshot_ref=None,
            registry_bundle_ref=None,
            rules=_rules(),
        )
