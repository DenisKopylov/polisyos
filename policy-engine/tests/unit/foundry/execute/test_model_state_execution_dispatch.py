from __future__ import annotations

import numpy as np
import pytest

from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.contracts.foundry import StateSnapshot
from polisyos.core.contracts.resource_policy import ModelStateResourceLimits
from polisyos.core.registry import build_registry_bundle
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.execute._internal.snapshots import put_state_snapshot
from polisyos.foundry.execute.api import (
    _is_model_state_snapshot_manifest,
    _load_execution_base_state,
    _model_state_snapshot_payload_version,
)
from polisyos.foundry.model_state_slots import (
    ModelScalarStateAccessError,
    bind_model_agent_boolean_state,
    bind_model_state,
    read_model_scalar_state_slot,
    write_model_agent_boolean_state_slot,
    write_model_scalar_state_slot,
)
from polisyos.ir.kernel import (
    DEFAULT_MERGE_RULE_REGISTRY,
    ConstraintRegistry,
    MechanismTypeRegistry,
)
from polisyos.ir.kernel.merge_rules import MergeRuleRef
from polisyos.ir.kernel.slots import SlotKind, SlotRegistry, SlotScope, SlotSpec, SlotValueType
from polisyos.ir.kernel.units import UnitRef

_SCALAR_SLOT = "model.reserve"
_BOOLEAN_SLOT = "outcome.service_completed"


def _registry(store: FileSystemCAS, *, boolean_slot_id: str = _BOOLEAN_SLOT):
    slots = {
        _SCALAR_SLOT: SlotSpec(
            slot_id=_SCALAR_SLOT,
            scope=SlotScope.GLOBAL,
            kind=SlotKind.STOCK,
            value_type=SlotValueType.DECIMAL,
            unit=UnitRef(unit_id="usd"),
            merge_rule=MergeRuleRef(rule_id="sum"),
            dtype="float32",
            shape=[],
        ),
        boolean_slot_id: SlotSpec(
            slot_id=boolean_slot_id,
            scope=SlotScope.PER_AGENT,
            kind=SlotKind.STOCK,
            value_type=SlotValueType.BOOL,
            merge_rule=MergeRuleRef(rule_id="override"),
            dtype="bool",
            shape=[],
        ),
    }
    return build_registry_bundle(
        store,
        slot_registry=SlotRegistry(slots=slots),
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=MechanismTypeRegistry(),
        constraint_registry=ConstraintRegistry(),
        return_selected_profile=True,
    )


def _large_mixed_registry(store: FileSystemCAS, scalar_slot_ids: tuple[str, ...]):
    slots = {
        slot_id: SlotSpec(
            slot_id=slot_id,
            scope=SlotScope.GLOBAL,
            kind=SlotKind.STOCK,
            value_type=SlotValueType.DECIMAL,
            unit=UnitRef(unit_id="usd"),
            merge_rule=MergeRuleRef(rule_id="sum"),
            dtype="float32",
            shape=[],
        )
        for slot_id in scalar_slot_ids
    }
    slots[_BOOLEAN_SLOT] = SlotSpec(
        slot_id=_BOOLEAN_SLOT,
        scope=SlotScope.PER_AGENT,
        kind=SlotKind.STOCK,
        value_type=SlotValueType.BOOL,
        merge_rule=MergeRuleRef(rule_id="override"),
        dtype="bool",
        shape=[],
    )
    return build_registry_bundle(
        store,
        slot_registry=SlotRegistry(slots=slots),
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=MechanismTypeRegistry(),
        constraint_registry=ConstraintRegistry(),
        return_selected_profile=True,
    )


def _snapshot_case(tmp_path, layout_kind: str):
    store = FileSystemCAS(tmp_path)
    registry = _registry(store)
    state = GlobalState.empty(n_agents=3, n_firms=1)
    bound = state
    if layout_kind in {"scalar", "mixed"}:
        bound = bind_model_state(
            bound,
            store=store,
            selected_registry_bundle_ref=registry.bundle_ref,
            slot_ids=(_SCALAR_SLOT,),
        )
    if layout_kind in {"boolean", "mixed"}:
        bound = bind_model_agent_boolean_state(
            bound,
            store=store,
            selected_registry_bundle_ref=registry.bundle_ref,
            slot_ids=(_BOOLEAN_SLOT,),
        )
    if layout_kind in {"scalar", "mixed"}:
        assert bound.layout is not None
        bound = write_model_scalar_state_slot(
            bound,
            slot_id=_SCALAR_SLOT,
            value=np.float32(6.5),
            selected_registry_bundle_ref=registry.bundle_ref,
            selected_layout_sha256=bound.layout.layout_sha256,
        )
    if layout_kind in {"boolean", "mixed"}:
        assert bound.agent_boolean_layout is not None
        bound = write_model_agent_boolean_state_slot(
            bound,
            slot_id=_BOOLEAN_SLOT,
            values=np.asarray([True, False, False], dtype=np.bool_),
            present=np.asarray([True, True, False], dtype=np.bool_),
            selected_registry_bundle_ref=registry.bundle_ref,
            selected_layout_sha256=bound.agent_boolean_layout.layout_sha256,
        )
    snapshot_ref = put_state_snapshot(store, state=bound, return_selected_profile=True)
    return store, registry, snapshot_ref


@pytest.mark.parametrize(
    ("layout_kind", "expected_schema"),
    [("scalar", "2.4"), ("boolean", "2.5"), ("mixed", "2.5")],
)
def test_execution_dispatch_reopens_each_typed_model_state_layout(
    tmp_path, layout_kind: str, expected_schema: str
) -> None:
    store, registry, snapshot_ref = _snapshot_case(tmp_path, layout_kind)
    manifest = store.get_manifest(snapshot_ref)
    assert _is_model_state_snapshot_manifest(manifest)
    assert manifest.artifact_schema == SchemaInfo(
        name="polisyos.core.StateSnapshot",
        version=StateSnapshot.SCHEMA_MANIFEST_VERSION_BY_PAYLOAD_VERSION[expected_schema],
    )

    state, context = _load_execution_base_state(
        store,
        snapshot_ref=snapshot_ref,
        registry_bundle_ref=registry.bundle_ref,
    )

    assert context is not None
    assert state is context.bound_state.state
    assert (context.bound_state.layout is not None) == (layout_kind in {"scalar", "mixed"})
    assert (context.bound_state.layout_ref is not None) == (layout_kind in {"scalar", "mixed"})
    assert (context.bound_state.agent_boolean_layout is not None) == (
        layout_kind in {"boolean", "mixed"}
    )
    assert (context.bound_state.agent_boolean_layout_ref is not None) == (
        layout_kind in {"boolean", "mixed"}
    )
    assert _model_state_snapshot_payload_version(context) == expected_schema
    if layout_kind in {"scalar", "mixed"}:
        assert (
            float(
                read_model_scalar_state_slot(
                    context.bound_state,
                    slot_id=_SCALAR_SLOT,
                    selected_registry_bundle_ref=registry.bundle_ref,
                    selected_layout_sha256=context.bound_state.layout.layout_sha256,
                )
            )
            == 6.5
        )
    if layout_kind in {"boolean", "mixed"}:
        values, present = context.read_agent_boolean_slot(_BOOLEAN_SLOT)
        np.testing.assert_array_equal(values, np.asarray([True, False, False], dtype=np.bool_))
        np.testing.assert_array_equal(present, np.asarray([True, True, False], dtype=np.bool_))


def test_execution_dispatch_reopens_expanded_mixed_layout_with_selected_capacity(
    tmp_path,
) -> None:
    scalar_slot_ids = tuple(f"model.reserve_{index:03d}" for index in range(257))
    limits = ModelStateResourceLimits(max_layout_slots=512, max_seed_slots=512)
    store = FileSystemCAS(tmp_path)
    registry = _large_mixed_registry(store, scalar_slot_ids)
    bound = bind_model_state(
        GlobalState.empty(n_agents=3, n_firms=1),
        store=store,
        selected_registry_bundle_ref=registry.bundle_ref,
        slot_ids=scalar_slot_ids,
        limits=limits,
    )
    bound = bind_model_agent_boolean_state(
        bound,
        store=store,
        selected_registry_bundle_ref=registry.bundle_ref,
        slot_ids=(_BOOLEAN_SLOT,),
        limits=limits,
    )
    assert bound.layout is not None and bound.agent_boolean_layout is not None
    assert bound.layout.schema_version == "2.0"
    assert bound.agent_boolean_layout.schema_version == "1.0"
    selected_scalar = scalar_slot_ids[-1]
    bound = write_model_scalar_state_slot(
        bound,
        slot_id=selected_scalar,
        value=np.float32(6.5),
        selected_registry_bundle_ref=registry.bundle_ref,
        selected_layout_sha256=bound.layout.layout_sha256,
        limits=limits,
    )
    bound = write_model_agent_boolean_state_slot(
        bound,
        slot_id=_BOOLEAN_SLOT,
        values=np.asarray([True, False, False], dtype=np.bool_),
        present=np.asarray([True, True, False], dtype=np.bool_),
        selected_registry_bundle_ref=registry.bundle_ref,
        selected_layout_sha256=bound.agent_boolean_layout.layout_sha256,
        limits=limits,
    )
    snapshot_ref = put_state_snapshot(
        store,
        state=bound,
        return_selected_profile=True,
        limits=limits,
    )

    state, context = _load_execution_base_state(
        store,
        snapshot_ref=snapshot_ref,
        registry_bundle_ref=registry.bundle_ref,
        limits=limits,
    )
    assert context is not None
    assert context.limits == limits
    assert state is context.bound_state.state
    assert context.bound_state.layout is not None
    assert len(context.bound_state.layout.slots) == 257
    assert context.bound_state.agent_boolean_layout is not None
    assert len(context.bound_state.agent_boolean_layout.slots) == 1
    assert (
        _model_state_snapshot_payload_version(context) == StateSnapshot.MODEL_STATE_SCHEMA_VERSION
    )
    assert float(context.read_slot(selected_scalar)) == 6.5
    values, present = context.read_agent_boolean_slot(_BOOLEAN_SLOT)
    np.testing.assert_array_equal(values, np.asarray([True, False, False], dtype=np.bool_))
    np.testing.assert_array_equal(present, np.asarray([True, True, False], dtype=np.bool_))

    with pytest.raises(ValueError):
        _load_execution_base_state(
            store,
            snapshot_ref=snapshot_ref,
            registry_bundle_ref=registry.bundle_ref,
            limits=ModelStateResourceLimits(max_layout_slots=256, max_seed_slots=256),
        )
    with pytest.raises(ValueError, match="model_state_resource_limits_invalid"):
        _load_execution_base_state(
            store,
            snapshot_ref=snapshot_ref,
            registry_bundle_ref=registry.bundle_ref,
            limits=limits.model_copy(update={"max_layout_slots": 0}),
        )

    changed_state = context.write_slot(selected_scalar, np.float32(11.5))
    changed_context = context.with_state(changed_state)
    poststate_ref = put_state_snapshot(
        store,
        state=changed_context.bound_state,
        return_selected_profile=True,
        limits=changed_context.limits,
    )
    _, reopened = _load_execution_base_state(
        store,
        snapshot_ref=poststate_ref,
        registry_bundle_ref=registry.bundle_ref,
        limits=limits,
    )
    assert reopened is not None
    assert float(reopened.read_slot(selected_scalar)) == 11.5
    next_values, next_present = reopened.read_agent_boolean_slot(_BOOLEAN_SLOT)
    np.testing.assert_array_equal(next_values, values)
    np.testing.assert_array_equal(next_present, present)


def test_execution_dispatch_applies_explicit_limits_to_legacy_v22_snapshot(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    registry = _registry(store)
    state = GlobalState.empty(n_agents=3, n_firms=1)
    snapshot_ref = put_state_snapshot(store, state=state, return_selected_profile=True)

    loaded, context = _load_execution_base_state(
        store,
        snapshot_ref=snapshot_ref,
        registry_bundle_ref=registry.bundle_ref,
        limits=ModelStateResourceLimits(max_array_elements=4096),
    )
    assert context is None
    np.testing.assert_array_equal(loaded.agents.active, state.agents.active)
    np.testing.assert_array_equal(loaded.firms.active, state.firms.active)

    with pytest.raises(ValueError, match="model_scalar_state_blob_size_limit_exceeded"):
        _load_execution_base_state(
            store,
            snapshot_ref=snapshot_ref,
            registry_bundle_ref=registry.bundle_ref,
            limits=ModelStateResourceLimits(max_blob_bytes=1),
        )


def test_execution_dispatch_keeps_legacy_snapshot_on_canonical_loader(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    registry = _registry(store)
    snapshot_ref = put_state_snapshot(
        store,
        state=GlobalState.empty(n_agents=2, n_firms=1),
        return_selected_profile=True,
    )

    manifest = store.get_manifest(snapshot_ref)
    assert not _is_model_state_snapshot_manifest(manifest)
    state, context = _load_execution_base_state(
        store,
        snapshot_ref=snapshot_ref,
        registry_bundle_ref=registry.bundle_ref,
    )

    assert context is None
    assert state.agents.size == 2
    assert _model_state_snapshot_payload_version(context) == "2.2"


def test_execution_dispatch_refuses_mismatched_registry_and_altered_layout_ref(tmp_path) -> None:
    store, registry, snapshot_ref = _snapshot_case(tmp_path / "selected", "boolean")
    other_registry = _registry(store, boolean_slot_id="outcome.other")
    with pytest.raises(
        ModelScalarStateAccessError, match="model_scalar_state_patch_registry_mismatch"
    ):
        _load_execution_base_state(
            store,
            snapshot_ref=snapshot_ref,
            registry_bundle_ref=other_registry.bundle_ref,
        )

    other_state = bind_model_agent_boolean_state(
        GlobalState.empty(n_agents=3, n_firms=1),
        store=store,
        selected_registry_bundle_ref=other_registry.bundle_ref,
        slot_ids=("outcome.other",),
    )
    other_ref = put_state_snapshot(store, state=other_state, return_selected_profile=True)
    original = StateSnapshot.model_validate_json(store.get_bytes(snapshot_ref))
    other = StateSnapshot.model_validate_json(store.get_bytes(other_ref))
    assert other.model_agent_boolean_state_layout_ref is not None
    altered = original.model_copy(
        update={"model_agent_boolean_state_layout_ref": other.model_agent_boolean_state_layout_ref}
    )
    altered_ref = store.put_json(
        altered,
        PutOptions(
            kind="foundry.state_snapshot",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.core.StateSnapshot",
                version=StateSnapshot.SCHEMA_MANIFEST_VERSION_BY_PAYLOAD_VERSION[
                    StateSnapshot.MODEL_STATE_SCHEMA_VERSION
                ],
            ),
            inputs=original.lineage_inputs or [],
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="lineage must bind layouts then state_blob"):
        _load_execution_base_state(
            store,
            snapshot_ref=altered_ref,
            registry_bundle_ref=registry.bundle_ref,
        )
