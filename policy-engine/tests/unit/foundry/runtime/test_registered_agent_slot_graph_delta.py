from __future__ import annotations

import jax.numpy as jnp
import numpy as np
import pytest

import polisyos.foundry.agent_sim.population_executor as population_executor_module
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.registry import build_registry_bundle
from polisyos.foundry.agent_sim.graphs import EdgeList, create_fixed_size_graph
from polisyos.foundry.agent_sim.population import GraphSyncConfig, LifecycleConfig, PopulationConfig
from polisyos.foundry.agent_sim.population_executor import PopulationAwareExecutor
from polisyos.foundry.agent_sim.state import GlobalState as AgentSimGlobalState
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.execute._internal.graph import (
    _build_state_delta_ops,
    _model_state_contains_slot,
    _validate_model_state_execution_context,
)
from polisyos.foundry.execute._internal.models import load_tensor
from polisyos.foundry.execute._internal.ops import apply_ops_to_state
from polisyos.foundry.execute._internal.snapshots import put_state_snapshot
from polisyos.foundry.execute.patch_vm import ModelStatePatchContext
from polisyos.foundry.model_state_slots import (
    bind_model_agent_boolean_state,
    write_model_agent_boolean_state_slot,
)
from polisyos.ir.kernel import (
    DEFAULT_MERGE_RULE_REGISTRY,
    ConstraintRegistry,
    MechanismTypeRegistry,
)
from polisyos.ir.kernel.slots import SlotKind, SlotRegistry, SlotScope, SlotSpec, SlotValueType


def test_graph_state_delta_preserves_registered_boolean_value_and_presence_masks(tmp_path) -> None:
    slot_id = "outcome.service_completed"
    store = FileSystemCAS(tmp_path)
    registry = build_registry_bundle(
        store,
        slot_registry=SlotRegistry(
            slots={
                slot_id: SlotSpec(
                    slot_id=slot_id,
                    scope=SlotScope.PER_AGENT,
                    kind=SlotKind.STOCK,
                    value_type=SlotValueType.BOOL,
                    merge_rule={"rule_id": "override"},
                    dtype="bool",
                    shape=[],
                )
            }
        ),
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=MechanismTypeRegistry(),
        constraint_registry=ConstraintRegistry(),
        return_selected_profile=True,
    )
    bound = bind_model_agent_boolean_state(
        GlobalState.empty(n_agents=4, n_firms=1),
        store=store,
        selected_registry_bundle_ref=registry.bundle_ref,
        slot_ids=(slot_id,),
    )
    assert bound.agent_boolean_layout is not None
    bound = write_model_agent_boolean_state_slot(
        bound,
        slot_id=slot_id,
        values=np.asarray([True, True, False, False], dtype=np.bool_),
        present=np.asarray([True, True, False, True], dtype=np.bool_),
        selected_registry_bundle_ref=registry.bundle_ref,
        selected_layout_sha256=bound.agent_boolean_layout.layout_sha256,
    )
    base_ref = put_state_snapshot(store, state=bound, return_selected_profile=True)
    context = ModelStatePatchContext(
        store=store,
        base_ref=base_ref,
        registry_bundle_ref=registry.bundle_ref,
    )
    assert _model_state_contains_slot(context, slot_id)
    assert (
        _validate_model_state_execution_context(
            store,
            base_state=context.bound_state.state,
            base_ref=base_ref,
            registry_bundle_ref=registry.bundle_ref,
            slot_registry=context.registry.slot_registry,
            merge_registry=context.registry.merge_registry,
            model_state_context=context,
        )
        is context
    )
    with pytest.raises(ValueError, match="model_scalar_state_execution_context_required"):
        _validate_model_state_execution_context(
            store,
            base_state=context.bound_state.state,
            base_ref=base_ref,
            registry_bundle_ref=registry.bundle_ref,
            slot_registry=context.registry.slot_registry,
            merge_registry=context.registry.merge_registry,
            model_state_context=None,
        )
    final_state = context.update_agent_boolean_slot(
        slot_id,
        active=np.asarray([True, False, True, False], dtype=np.bool_),
        value=False,
    )

    ops = _build_state_delta_ops(
        store,
        base_state=context.bound_state.state,
        final_state=final_state,
        touched_slots={slot_id},
        slot_registry=context.registry.slot_registry,
        merge_registry=context.registry.merge_registry,
        model_state_context=context,
    )

    assert len(ops) == 1
    op = ops[0]
    assert op.slot_id == slot_id
    assert op.op == "set"
    assert op.mask_scope == "per_agent"
    assert op.value_ref is not None
    assert op.mask_ref is not None
    np.testing.assert_array_equal(
        load_tensor(store, op.value_ref), np.asarray([False, True, False, False], dtype=np.bool_)
    )
    np.testing.assert_array_equal(
        load_tensor(store, op.mask_ref), np.asarray([True, False, True, False], dtype=np.bool_)
    )

    applied = apply_ops_to_state(
        store,
        base_state=context.bound_state.state,
        ops=ops,
        slot_registry=context.registry.slot_registry,
        merge_registry=context.registry.merge_registry,
        model_state_context=context,
    )
    values, present = context.with_state(applied).read_agent_boolean_slot(slot_id)
    np.testing.assert_array_equal(values, np.asarray([False, True, False, False], dtype=np.bool_))
    np.testing.assert_array_equal(present, np.asarray([True, True, True, True], dtype=np.bool_))


def test_population_executor_removes_reused_slot_edges_after_death_and_birth(monkeypatch) -> None:
    state = AgentSimGlobalState.empty(n_agents=3, max_agents=3, seed=47)
    state = state.replace(
        agents=state.agents.replace(
            age=jnp.full((3,), 30 * 12, dtype=jnp.int32),
            fertility_rate=jnp.ones((3,), dtype=jnp.float32),
        )
    )
    edges = EdgeList(
        senders=jnp.asarray([0, 1, 2], dtype=jnp.int32),
        receivers=jnp.asarray([1, 2, 0], dtype=jnp.int32),
        weights=jnp.ones((3,), dtype=jnp.float32),
        edge_types=jnp.zeros((3,), dtype=jnp.int32),
        n_nodes=3,
        n_edges=3,
    )
    state = state.replace(
        graph=state.graph.replace(edges=create_fixed_size_graph(edges, max_edges=3))
    )

    monkeypatch.setattr(
        population_executor_module,
        "compute_death_mask",
        lambda _state, _key, **_kwargs: jnp.asarray([True, False, False], dtype=jnp.bool_),
    )
    executor = PopulationAwareExecutor(
        [],
        lifecycle_config=LifecycleConfig(
            population_config=PopulationConfig(base_fertility_rate=1.0),
            max_births_per_step=1,
            max_immigrants_per_step=0,
        ),
        graph_sync_config=GraphSyncConfig(connect_newborns_to_random=False),
        graph_update_frequency=0,
    )

    class NoMigration:
        def apply(self, current_state, _key, _fidelity):
            return current_state, {}

    executor.migration_mech = NoMigration()
    result, metrics = executor.step(state)

    assert int(metrics["death/n_deaths"]) == 1
    assert int(metrics["birth/n_births"]) == 1
    assert np.asarray(result.agents.agent_id).tolist() == [3, 1, 2]
    assert np.asarray(result.agents.active).tolist() == [True, True, True]
    assert np.asarray(result.graph.edges.active).tolist() == [False, True, False]
    assert int(result.graph.edges.n_active_edges) == 1
    assert np.asarray(result.graph.in_degrees).tolist() == [0, 0, 1]
    assert np.asarray(result.graph.out_degrees).tolist() == [0, 1, 0]
