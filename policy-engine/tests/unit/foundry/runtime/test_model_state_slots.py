from __future__ import annotations

from hashlib import sha256

import jax
import jax.numpy as jnp
import numpy as np
import pytest

from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.contracts import (
    ModelAgentBooleanStateSeed,
    ModelAgentBooleanStateSeedSlot,
    ModelStateResourceLimits,
    resolve_model_state_resource_limits,
)
from polisyos.core.registry.builder import build_registry_bundle
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.model_state_slots import (
    BoundModelState,
    ModelScalarStateAccessError,
    bind_model_agent_boolean_state,
    bind_model_state,
    build_model_agent_boolean_state_layout,
    build_model_scalar_state_layout,
    load_model_agent_boolean_state_seed,
    persist_model_agent_boolean_state_seed,
    read_model_agent_boolean_state_slot,
    read_model_scalar_state_slot,
    reattach_model_state_after_execution,
    seed_model_agent_boolean_state,
    update_model_agent_boolean_state_slot,
    write_model_agent_boolean_state_slot,
    write_model_scalar_state_slot,
)
from polisyos.ir.kernel import (
    DEFAULT_MERGE_RULE_REGISTRY,
    ConstraintRegistry,
    MechanismTypeRegistry,
    MergeRuleRegistry,
)
from polisyos.ir.kernel.merge_rules import MergeRuleRef
from polisyos.ir.kernel.slots import SlotKind, SlotRegistry, SlotScope, SlotSpec, SlotValueType
from polisyos.ir.kernel.units import UnitRef


def _bundle(tmp_path, label: str, slot_id: str) -> tuple[FileSystemCAS, ArtifactRef]:
    store = FileSystemCAS(tmp_path / label)
    slot = SlotSpec(
        slot_id=slot_id,
        scope=SlotScope.GLOBAL,
        kind=SlotKind.STOCK,
        value_type=SlotValueType.DECIMAL,
        unit=UnitRef(unit_id="usd"),
        merge_rule=MergeRuleRef(rule_id="sum"),
        dtype="float32",
        shape=[],
    )
    bundle = build_registry_bundle(
        store,
        slot_registry=SlotRegistry(slots={slot_id: slot}),
        merge_registry=MergeRuleRegistry(),
        mechanism_registry=MechanismTypeRegistry(),
        constraint_registry=ConstraintRegistry(),
        return_selected_profile=True,
    )
    return store, bundle.bundle_ref


def _boolean_bundle(
    tmp_path,
    label: str,
    slot_ids: tuple[str, ...],
    *,
    state_path: str | None = None,
) -> tuple[FileSystemCAS, ArtifactRef]:
    store = FileSystemCAS(tmp_path / label)
    slots = {
        slot_id: SlotSpec(
            slot_id=slot_id,
            scope=SlotScope.PER_AGENT,
            kind=SlotKind.STOCK,
            value_type=SlotValueType.BOOL,
            merge_rule=MergeRuleRef(rule_id="override"),
            state_path=state_path,
            dtype="bool",
            shape=[],
        )
        for slot_id in slot_ids
    }
    bundle = build_registry_bundle(
        store,
        slot_registry=SlotRegistry(slots=slots),
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=MechanismTypeRegistry(),
        constraint_registry=ConstraintRegistry(),
        return_selected_profile=True,
    )
    return store, bundle.bundle_ref


def _bind(
    state: GlobalState,
    store: FileSystemCAS,
    registry_bundle_ref: ArtifactRef,
    slot_id: str,
) -> BoundModelState:
    return bind_model_state(
        state,
        store=store,
        selected_registry_bundle_ref=registry_bundle_ref,
        slot_ids=(slot_id,),
    )


def _read(
    bound: BoundModelState,
    *,
    slot_id: str,
    registry_ref: ArtifactRef | None = None,
    layout_sha256: str | None = None,
) -> jnp.ndarray:
    return read_model_scalar_state_slot(
        bound,
        slot_id=slot_id,
        selected_registry_bundle_ref=registry_ref or bound.layout.registry_bundle_ref,
        selected_layout_sha256=layout_sha256 or bound.layout.layout_sha256,
    )


def _write(
    bound: BoundModelState,
    *,
    slot_id: str,
    value: object,
) -> BoundModelState:
    return write_model_scalar_state_slot(
        bound,
        slot_id=slot_id,
        value=value,
        selected_registry_bundle_ref=bound.layout.registry_bundle_ref,
        selected_layout_sha256=bound.layout.layout_sha256,
    )


def test_two_unrelated_stock_slots_use_one_generic_accessor_without_name_branches(tmp_path) -> None:
    bundle_a_store, bundle_a = _bundle(tmp_path, "finance-model", "finance.cash_stock")
    bundle_b_store, bundle_b = _bundle(tmp_path, "health-model", "health.staff_stock")
    first_step = GlobalState.empty(n_agents=1, n_firms=1)

    # The same generic sequence handles unrelated model-defined names.
    for layout, slot_id, amount in (
        ((bundle_a_store, bundle_a), "finance.cash_stock", 12.5),
        ((bundle_b_store, bundle_b), "health.staff_stock", 3.0),
    ):
        store, ref = layout
        selected_state = _bind(first_step, store, ref, slot_id)
        selected_state = _write(selected_state, slot_id=slot_id, value=np.float32(amount))
        next_step_state = reattach_model_state_after_execution(
            selected_state,
            selected_state.state,
        )
        observed = _read(next_step_state, slot_id=slot_id)
        assert observed.dtype == jnp.float32
        assert float(observed) == amount


def test_absent_zero_and_present_zero_are_distinct(tmp_path) -> None:
    store, bundle = _bundle(tmp_path, "model", "finance.cash_stock")
    selected_state = _bind(
        GlobalState.empty(n_agents=1, n_firms=1), store, bundle, "finance.cash_stock"
    )

    with pytest.raises(ModelScalarStateAccessError, match="slot_absent"):
        _read(selected_state, slot_id="finance.cash_stock")

    selected_state = _write(selected_state, slot_id="finance.cash_stock", value=np.float32(0.0))
    assert float(_read(selected_state, slot_id="finance.cash_stock")) == 0.0
    assert bool(selected_state.state.model_scalar_state.present[0])


def test_unrelated_layouts_reuse_one_fixed_shape_jit_trace(tmp_path) -> None:
    store_a, bundle_a = _bundle(tmp_path, "model-a", "finance.cash_stock")
    store_b, bundle_b = _bundle(tmp_path, "model-b", "health.staff_stock")
    first = _write(
        _bind(GlobalState.empty(n_agents=1, n_firms=1), store_a, bundle_a, "finance.cash_stock"),
        slot_id="finance.cash_stock",
        value=np.float32(5.0),
    )
    second = _write(
        _bind(GlobalState.empty(n_agents=1, n_firms=1), store_b, bundle_b, "health.staff_stock"),
        slot_id="health.staff_stock",
        value=np.float32(7.0),
    )
    traces: list[None] = []

    @jax.jit
    def sum_present(state: GlobalState) -> jnp.ndarray:
        traces.append(None)
        carrier = state.model_scalar_state
        assert carrier is not None
        return jnp.sum(jnp.where(carrier.present, carrier.values, jnp.float32(0.0)))

    assert float(sum_present(first.state)) == 5.0
    assert float(sum_present(second.state)) == 7.0
    assert traces == [None]


def test_layout_and_registry_profile_are_bound_across_same_shape_state(tmp_path) -> None:
    store_a, bundle_a = _bundle(tmp_path, "model-a", "finance.cash_stock")
    _store_b, bundle_b = _bundle(tmp_path, "model-b", "health.staff_stock")
    selected_state = _bind(
        GlobalState.empty(n_agents=1, n_firms=1), store_a, bundle_a, "finance.cash_stock"
    )
    layout_b = build_model_scalar_state_layout(
        store=_store_b,
        registry_bundle_ref=bundle_b,
        slot_ids=("health.staff_stock",),
    )
    selected_state = _write(selected_state, slot_id="finance.cash_stock", value=np.float32(5.0))

    with pytest.raises(ModelScalarStateAccessError, match="registry_bundle_mismatch"):
        _read(
            selected_state,
            slot_id="finance.cash_stock",
            registry_ref=bundle_b,
        )
    with pytest.raises(ModelScalarStateAccessError, match="layout_mismatch"):
        _read(
            selected_state,
            slot_id="finance.cash_stock",
            layout_sha256=layout_b.layout_sha256,
        )


def test_unknown_slot_dtype_nonfinite_and_nonempty_rebinding_fail_closed(tmp_path) -> None:
    store, bundle = _bundle(tmp_path, "model", "finance.cash_stock")
    selected_state = _bind(
        GlobalState.empty(n_agents=1, n_firms=1), store, bundle, "finance.cash_stock"
    )

    with pytest.raises(ModelScalarStateAccessError, match="slot_not_in_selected_layout"):
        _read(selected_state, slot_id="health.staff_stock")
    with pytest.raises(ModelScalarStateAccessError, match="write_nonfinite"):
        _write(selected_state, slot_id="finance.cash_stock", value=np.float32(np.inf))
    with pytest.raises(ModelScalarStateAccessError, match="initial_binding_requires_empty_state"):
        _bind(selected_state.state, store, bundle, "finance.cash_stock")


def test_registered_per_agent_boolean_slots_keep_unknown_distinct_from_false(tmp_path) -> None:
    slot_ids = ("outcome.alpha", "outcome.zeta")
    store, bundle = _boolean_bundle(tmp_path, "boolean-model", slot_ids)
    layout = build_model_agent_boolean_state_layout(
        store=store,
        registry_bundle_ref=bundle,
        slot_ids=slot_ids,
    )
    assert tuple(slot.slot_id for slot in layout.slots) == slot_ids
    bound = bind_model_agent_boolean_state(
        GlobalState.empty(n_agents=4, n_firms=1),
        store=store,
        selected_registry_bundle_ref=bundle,
        slot_ids=slot_ids,
    )
    values, present = read_model_agent_boolean_state_slot(
        bound,
        slot_id="outcome.zeta",
        selected_registry_bundle_ref=bundle,
        selected_layout_sha256=layout.layout_sha256,
    )
    assert np.array_equal(values, np.zeros(4, dtype=np.bool_))
    assert not present.any()

    bound = update_model_agent_boolean_state_slot(
        bound,
        slot_id="outcome.zeta",
        active=np.asarray([False, True, False, False], dtype=np.bool_),
        value=False,
        selected_registry_bundle_ref=bundle,
        selected_layout_sha256=layout.layout_sha256,
    )
    values, present = read_model_agent_boolean_state_slot(
        bound,
        slot_id="outcome.zeta",
        selected_registry_bundle_ref=bundle,
        selected_layout_sha256=layout.layout_sha256,
    )
    assert np.array_equal(values, np.zeros(4, dtype=np.bool_))
    assert np.array_equal(present, np.asarray([False, True, False, False], dtype=np.bool_))

    with pytest.raises(ModelScalarStateAccessError, match="slot_not_in_selected_layout"):
        read_model_agent_boolean_state_slot(
            bound,
            slot_id="outcome.unregistered",
            selected_registry_bundle_ref=bundle,
            selected_layout_sha256=layout.layout_sha256,
        )


def test_per_agent_boolean_reattachment_checks_the_ordered_agent_id_vector(tmp_path) -> None:
    store, bundle = _boolean_bundle(
        tmp_path,
        "boolean-reattachment-identity",
        ("outcome.service_completed",),
    )
    initial = GlobalState.empty(n_agents=3, n_firms=1)
    initial = initial.replace(
        agents=initial.agents.replace(agent_id=jnp.asarray([307, 101, 203], dtype=jnp.int32))
    )
    bound = bind_model_agent_boolean_state(
        initial,
        store=store,
        selected_registry_bundle_ref=bundle,
        slot_ids=("outcome.service_completed",),
    )
    assert bound.agent_boolean_layout is not None
    bound = write_model_agent_boolean_state_slot(
        bound,
        slot_id="outcome.service_completed",
        values=np.asarray([True, False, False], dtype=np.bool_),
        present=np.asarray([True, True, False], dtype=np.bool_),
        selected_registry_bundle_ref=bundle,
        selected_layout_sha256=bound.agent_boolean_layout.layout_sha256,
    )

    same_rows = bound.state.replace(
        agents=bound.state.agents.replace(age=jnp.asarray([21, 22, 23], dtype=jnp.int32))
    )
    reattached = reattach_model_state_after_execution(bound, same_rows)
    values, present = read_model_agent_boolean_state_slot(
        reattached,
        slot_id="outcome.service_completed",
        selected_registry_bundle_ref=bundle,
        selected_layout_sha256=bound.agent_boolean_layout.layout_sha256,
    )
    assert np.array_equal(values, np.asarray([True, False, False], dtype=np.bool_))
    assert np.array_equal(present, np.asarray([True, True, False], dtype=np.bool_))

    reordered_rows = same_rows.replace(
        agents=same_rows.agents.replace(agent_id=jnp.asarray([101, 307, 203], dtype=jnp.int32))
    )
    with pytest.raises(
        ModelScalarStateAccessError,
        match="model_agent_boolean_state_agent_identity_changed",
    ):
        reattach_model_state_after_execution(bound, reordered_rows)

    duplicate_ids = same_rows.replace(
        agents=same_rows.agents.replace(agent_id=jnp.asarray([307, 307, 203], dtype=jnp.int32))
    )
    with pytest.raises(
        ModelScalarStateAccessError,
        match="model_agent_boolean_state_agent_identity_not_unique",
    ):
        reattach_model_state_after_execution(bound, duplicate_ids)

    grown_agents = GlobalState.empty(n_agents=4, n_firms=1).agents.replace(
        agent_id=jnp.asarray([307, 101, 203, 409], dtype=jnp.int32)
    )
    grown_rows = bound.state.replace(agents=grown_agents)
    with pytest.raises(
        ModelScalarStateAccessError,
        match="model_agent_boolean_state_agent_identity_changed",
    ):
        reattach_model_state_after_execution(bound, grown_rows)


def test_per_agent_boolean_reattachment_without_ids_requires_the_same_agent_state_object(
    tmp_path,
) -> None:
    store, bundle = _boolean_bundle(
        tmp_path,
        "boolean-reattachment-no-identity",
        ("outcome.service_completed",),
    )
    bound = bind_model_agent_boolean_state(
        GlobalState.empty(n_agents=2, n_firms=1),
        store=store,
        selected_registry_bundle_ref=bundle,
        slot_ids=("outcome.service_completed",),
    )

    assert reattach_model_state_after_execution(bound, bound.state).state is bound.state
    replaced_rows = bound.state.replace(
        agents=bound.state.agents.replace(age=jnp.asarray([1, 2], dtype=jnp.int32))
    )
    with pytest.raises(
        ModelScalarStateAccessError,
        match="model_agent_boolean_state_agent_identity_unavailable",
    ):
        reattach_model_state_after_execution(bound, replaced_rows)


def test_model_agent_boolean_seed_is_selected_and_reopened_from_source_lineage(tmp_path) -> None:
    store, bundle = _boolean_bundle(tmp_path, "boolean-seed", ("outcome.service_completed",))
    data_ref = store.put_json(
        {"purpose": "synthetic-data-snapshot"},
        PutOptions(
            kind="test.synthetic_data_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="test.SyntheticDataSnapshot", version="1.0"),
        ),
        return_selected_profile=True,
    )
    source_ref = store.put_json(
        {"purpose": "synthetic-row-source"},
        PutOptions(
            kind="test.synthetic_row_source",
            media_type="application/json",
            schema=SchemaInfo(name="test.SyntheticRowSource", version="1.0"),
        ),
        return_selected_profile=True,
    )
    seed = ModelAgentBooleanStateSeed(
        registry_bundle_ref=bundle,
        data_snapshot_ref=data_ref,
        source_ref=source_ref,
        agent_count=4,
        valid_time_scope="synthetic-14-day-window",
        tx_time_scope="synthetic-local-run",
        slots=(
            ModelAgentBooleanStateSeedSlot(
                slot_id="outcome.service_completed",
                present_rows=(0, 1, 2),
                true_rows=(0,),
            ),
        ),
    )
    seed_ref = persist_model_agent_boolean_state_seed(store, seed=seed)
    reopened = load_model_agent_boolean_state_seed(store, seed_ref=seed_ref)
    assert reopened == seed

    initial = GlobalState.empty(n_agents=4, n_firms=1)
    initial = initial.replace(
        agents=initial.agents.replace(agent_id=jnp.asarray([401, 99, 21, 7], dtype=jnp.int32))
    )
    bound = bind_model_agent_boolean_state(
        initial,
        store=store,
        selected_registry_bundle_ref=bundle,
        slot_ids=("outcome.service_completed",),
    )
    with pytest.raises(ModelScalarStateAccessError, match="seed_data_snapshot_mismatch"):
        seed_model_agent_boolean_state(
            bound, seed=reopened, selected_data_snapshot_ref=source_ref, selected_base=initial
        )
    reordered = initial.replace(
        agents=initial.agents.replace(agent_id=jnp.asarray([99, 401, 21, 7], dtype=jnp.int32))
    )
    with pytest.raises(ModelScalarStateAccessError, match="agent_identity_changed"):
        seed_model_agent_boolean_state(
            bound, seed=reopened, selected_data_snapshot_ref=data_ref, selected_base=reordered
        )
    bound = seed_model_agent_boolean_state(
        bound, seed=reopened, selected_data_snapshot_ref=data_ref, selected_base=initial
    )
    values, present = read_model_agent_boolean_state_slot(
        bound,
        slot_id="outcome.service_completed",
        selected_registry_bundle_ref=bundle,
        selected_layout_sha256=bound.agent_boolean_layout.layout_sha256,
    )
    assert np.array_equal(values, np.asarray([True, False, False, False], dtype=np.bool_))
    assert np.array_equal(present, np.asarray([True, True, True, False], dtype=np.bool_))


def test_boolean_layout_v2_admits_257_slots_and_rejects_narrow_profile(tmp_path) -> None:
    slot_ids = tuple(f"model.state_{index:03d}" for index in range(257))
    store, bundle = _boolean_bundle(tmp_path, "boolean-v2-layout", slot_ids)
    layout = build_model_agent_boolean_state_layout(
        store=store,
        registry_bundle_ref=bundle,
        slot_ids=slot_ids,
    )

    assert layout.schema_version == "2.0"
    with pytest.raises(ModelScalarStateAccessError, match="layout_v1_slot_limit_exceeded"):
        build_model_agent_boolean_state_layout(
            store=store,
            registry_bundle_ref=bundle,
            slot_ids=slot_ids,
            schema_version="1.0",
        )
    with pytest.raises(ModelScalarStateAccessError, match="slot_capacity_exceeded"):
        build_model_agent_boolean_state_layout(
            store=store,
            registry_bundle_ref=bundle,
            slot_ids=slot_ids,
            limits=ModelStateResourceLimits(max_layout_slots=256),
        )


def test_model_state_resource_profile_revalidates_copies_and_allows_operator_growth() -> None:
    larger = resolve_model_state_resource_limits(
        ModelStateResourceLimits(max_layout_slots=100_000, max_seed_slots=100_000)
    )
    assert larger.max_layout_slots == 100_000
    assert larger.max_seed_slots == 100_000

    copied = ModelStateResourceLimits().model_copy(update={"max_layout_slots": False})
    with pytest.raises(ValueError, match="resource_limits_invalid"):
        resolve_model_state_resource_limits(copied)

    constructed = ModelStateResourceLimits.model_construct(max_array_elements=float("nan"))
    with pytest.raises(ValueError, match="resource_limits_invalid"):
        resolve_model_state_resource_limits(constructed)


def test_boolean_seed_v2_roundtrips_and_applies_257_slots(tmp_path) -> None:
    slot_ids = tuple(f"model.seed_{index:03d}" for index in range(257))
    store, bundle = _boolean_bundle(tmp_path, "boolean-v2-seed", slot_ids)
    data_ref = store.put_json(
        {"purpose": "synthetic-data-snapshot"},
        PutOptions(
            kind="test.synthetic_data_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="test.SyntheticDataSnapshot", version="1.0"),
        ),
        return_selected_profile=True,
    )
    source_ref = store.put_json(
        {"purpose": "synthetic-row-source"},
        PutOptions(
            kind="test.synthetic_row_source",
            media_type="application/json",
            schema=SchemaInfo(name="test.SyntheticRowSource", version="1.0"),
        ),
        return_selected_profile=True,
    )
    seed = ModelAgentBooleanStateSeed(
        schema_version="2.0",
        registry_bundle_ref=bundle,
        data_snapshot_ref=data_ref,
        source_ref=source_ref,
        agent_count=2,
        valid_time_scope="synthetic-window",
        tx_time_scope="synthetic-run",
        slots=tuple(
            ModelAgentBooleanStateSeedSlot(
                slot_id=slot_id,
                present_rows=(0,) if index == 256 else (),
                true_rows=(0,) if index == 256 else (),
            )
            for index, slot_id in enumerate(slot_ids)
        ),
    )
    seed_ref = persist_model_agent_boolean_state_seed(store, seed=seed)
    reopened = load_model_agent_boolean_state_seed(store, seed_ref=seed_ref)
    assert reopened == seed

    initial = GlobalState.empty(n_agents=2, n_firms=1)
    bound = bind_model_agent_boolean_state(
        initial,
        store=store,
        selected_registry_bundle_ref=bundle,
        slot_ids=slot_ids,
    )
    seeded = seed_model_agent_boolean_state(
        bound,
        seed=reopened,
        selected_data_snapshot_ref=data_ref,
        selected_base=initial,
    )
    values, present = read_model_agent_boolean_state_slot(
        seeded,
        slot_id=slot_ids[256],
        selected_registry_bundle_ref=bundle,
        selected_layout_sha256=seeded.agent_boolean_layout.layout_sha256,
    )
    assert np.array_equal(values, np.asarray([True, False], dtype=np.bool_))
    assert np.array_equal(present, np.asarray([True, False], dtype=np.bool_))


def test_per_agent_boolean_layout_requires_explicit_nonphysical_registry_slot(tmp_path) -> None:
    store, physical_bundle = _boolean_bundle(
        tmp_path,
        "physical-bool",
        ("outcome.already_physical",),
        state_path="agents.is_employed",
    )
    with pytest.raises(ModelScalarStateAccessError, match="profile_unsupported"):
        build_model_agent_boolean_state_layout(
            store=store,
            registry_bundle_ref=physical_bundle,
            slot_ids=("outcome.already_physical",),
        )
