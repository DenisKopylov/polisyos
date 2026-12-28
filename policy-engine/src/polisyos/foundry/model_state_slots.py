"""Host-side access to registered model state slots carried in ``GlobalState``.

Call this module before entering JAX-transformed code. Semantic slot IDs and
artifact references remain in selected host-side layouts; only fixed-shape
arrays and explicit presence bits enter the JAX pytree.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import jax.numpy as jnp
import numpy as np

from polisyos.core.artifacts import (
    ArtifactRef,
    CoreJSONArtifactStore,
    PutOptions,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.contracts import (
    ModelAgentBooleanStateLayout,
    ModelAgentBooleanStateLayoutRef,
    ModelAgentBooleanStateSeed,
    ModelAgentBooleanStateSeedRef,
    ModelAgentBooleanStateSlot,
    ModelScalarStateLayout,
    ModelScalarStateLayoutRef,
    ModelScalarStateSlot,
    StateSnapshotRef,
    model_agent_boolean_state_layout_digest,
    model_scalar_state_layout_digest,
    model_scalar_state_slot_spec_digest,
)
from polisyos.core.registry import load_registry_bundle_content
from polisyos.foundry.contracts.state import (
    GlobalState,
    ModelAgentBooleanState,
    ModelScalarState,
)
from polisyos.ir.kernel import SlotKind, SlotScope, SlotValueType


class ModelScalarStateAccessError(ValueError):
    """Typed refusal for missing, mismatched, or invalid registered model state."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def build_model_agent_boolean_state_layout(
    *,
    store: CoreJSONArtifactStore,
    registry_bundle_ref: ArtifactRef,
    slot_ids: tuple[str, ...],
) -> ModelAgentBooleanStateLayout:
    """Build the exact layout for registered per-agent Boolean stock slots.

    The registry bundle is opened through its selected CAS view. Slot meaning,
    Boolean type, scope, stock semantics, and nonphysical storage are all
    recomputed from that registry; callers cannot provide layout descriptors.
    """

    if (
        not slot_ids
        or any(type(slot_id) is not str for slot_id in slot_ids)
        or len(set(slot_ids)) != len(slot_ids)
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_slot_selection_invalid")
    try:
        selected_registry = load_registry_bundle_content(store, registry_bundle_ref)
    except Exception as exc:
        raise ModelScalarStateAccessError(
            "model_agent_boolean_state_registry_bundle_unavailable"
        ) from exc
    if artifact_ref_identity_key(selected_registry.bundle_ref) != artifact_ref_identity_key(
        registry_bundle_ref
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_registry_bundle_mismatch")

    descriptors: list[ModelAgentBooleanStateSlot] = []
    for slot_id in sorted(slot_ids):
        spec = selected_registry.slot_registry.slots.get(slot_id)
        if spec is None:
            raise ModelScalarStateAccessError("model_agent_boolean_state_slot_unregistered")
        if (
            spec.state_path is not None
            or spec.scope is not SlotScope.PER_AGENT
            or spec.kind is not SlotKind.STOCK
            or spec.value_type is not SlotValueType.BOOL
            or spec.dtype != "bool"
            or spec.shape not in (None, [])
        ):
            raise ModelScalarStateAccessError("model_agent_boolean_state_slot_profile_unsupported")
        descriptors.append(
            ModelAgentBooleanStateSlot(
                slot_id=slot_id,
                index=len(descriptors),
                slot_spec_sha256=model_scalar_state_slot_spec_digest(spec),
            )
        )
    slot_tuple = tuple(descriptors)
    return ModelAgentBooleanStateLayout(
        registry_bundle_ref=registry_bundle_ref,
        slots=slot_tuple,
        layout_sha256=model_agent_boolean_state_layout_digest(
            registry_bundle_ref=registry_bundle_ref,
            slots=slot_tuple,
        ),
    )


def build_model_scalar_state_layout(
    *,
    store: CoreJSONArtifactStore,
    registry_bundle_ref: ArtifactRef,
    slot_ids: tuple[str, ...],
) -> ModelScalarStateLayout:
    """Open a selected registry bundle and build its scalar GLOBAL stock layout.

    The canonical registry loader resolves the slot definitions from the exact
    selected bundle. This is the sole production layout factory; callers cannot
    supply independent slot descriptors or claim a registry-to-layout mapping.
    """

    if (
        not slot_ids
        or any(type(slot_id) is not str for slot_id in slot_ids)
        or len(set(slot_ids)) != len(slot_ids)
    ):
        raise ModelScalarStateAccessError("model_scalar_state_slot_selection_invalid")
    try:
        selected_registry = load_registry_bundle_content(store, registry_bundle_ref)
    except Exception as exc:
        raise ModelScalarStateAccessError("model_scalar_state_registry_bundle_unavailable") from exc
    if artifact_ref_identity_key(selected_registry.bundle_ref) != artifact_ref_identity_key(
        registry_bundle_ref
    ):
        raise ModelScalarStateAccessError("model_scalar_state_registry_bundle_mismatch")

    descriptors: list[ModelScalarStateSlot] = []
    for slot_id in sorted(slot_ids):
        spec = selected_registry.slot_registry.slots.get(slot_id)
        if spec is None:
            raise ModelScalarStateAccessError("model_scalar_state_slot_unregistered")
        if (
            spec.state_path is not None
            or spec.scope is not SlotScope.GLOBAL
            or spec.kind is not SlotKind.STOCK
            or spec.value_type is not SlotValueType.DECIMAL
            or spec.unit is None
            or spec.dtype != "float32"
            or spec.shape != []
        ):
            raise ModelScalarStateAccessError("model_scalar_state_slot_profile_unsupported")
        descriptors.append(
            ModelScalarStateSlot(
                slot_id=slot_id,
                index=len(descriptors),
                slot_spec_sha256=model_scalar_state_slot_spec_digest(spec),
            )
        )
    slot_tuple = tuple(descriptors)
    return ModelScalarStateLayout(
        registry_bundle_ref=registry_bundle_ref,
        slots=slot_tuple,
        layout_sha256=model_scalar_state_layout_digest(
            registry_bundle_ref=registry_bundle_ref,
            slots=slot_tuple,
        ),
    )


@dataclass(frozen=True, slots=True)
class BoundModelState:
    """Host-side binding of state to its exact selected typed slot layouts.

    This wrapper is intentionally not a JAX pytree. Pass ``state`` alone into
    numerical transforms, then reattach it to this same binding after return.
    Persistent snapshot admission reconstructs each selected layout from exact
    snapshot lineage; never manufacture a binding from an unqualified blob.
    """

    state: GlobalState
    layout: ModelScalarStateLayout | None = None
    layout_ref: ModelScalarStateLayoutRef | None = None
    source_snapshot_ref: StateSnapshotRef | None = None
    agent_boolean_layout: ModelAgentBooleanStateLayout | None = None
    agent_boolean_layout_ref: ModelAgentBooleanStateLayoutRef | None = None

    def __post_init__(self) -> None:
        if type(self.state) is not GlobalState:
            raise ModelScalarStateAccessError("model_scalar_state_global_state_required")
        if self.layout is None and self.agent_boolean_layout is None:
            raise ModelScalarStateAccessError("model_state_selected_layout_required")
        if self.layout is not None:
            _validate_carrier_shape(self.state.model_scalar_state, len(self.layout.slots))
            _validate_carrier_values(self.state.model_scalar_state)
        elif self.state.model_scalar_state is not None:
            raise ModelScalarStateAccessError("model_scalar_state_layout_binding_required")
        if self.agent_boolean_layout is not None:
            _validate_boolean_carrier_shape(
                self.state.model_agent_boolean_state,
                len(self.agent_boolean_layout.slots),
                self.state.agents.size,
            )
            _validate_boolean_carrier_values(self.state.model_agent_boolean_state)
        elif self.state.model_agent_boolean_state is not None:
            raise ModelScalarStateAccessError("model_agent_boolean_state_layout_binding_required")
        if self.layout is not None and self.layout_ref is not None:
            _validate_layout_ref(self.layout_ref, self.layout)
        if self.agent_boolean_layout is not None and self.agent_boolean_layout_ref is not None:
            _validate_boolean_layout_ref(self.agent_boolean_layout_ref, self.agent_boolean_layout)
        if (
            self.layout is not None
            and self.agent_boolean_layout is not None
            and (
                artifact_ref_identity_key(self.layout.registry_bundle_ref)
                != artifact_ref_identity_key(self.agent_boolean_layout.registry_bundle_ref)
            )
        ):
            raise ModelScalarStateAccessError("model_state_registry_bundle_mismatch")
        if self.source_snapshot_ref is not None and (
            self.source_snapshot_ref.kind != "foundry.state_snapshot"
            or self.source_snapshot_ref.media_type != "application/json"
            or self.source_snapshot_ref.manifest_profile_sha256 is None
        ):
            raise ModelScalarStateAccessError("model_scalar_state_source_snapshot_ref_invalid")

    @property
    def selected_registry_bundle_ref(self) -> ArtifactRef:
        """Return the one exact registry bundle selected for these layouts."""

        if self.layout is not None:
            return self.layout.registry_bundle_ref
        if self.agent_boolean_layout is not None:
            return self.agent_boolean_layout.registry_bundle_ref
        raise ModelScalarStateAccessError("model_state_selected_layout_required")

    @property
    def layout_fingerprint(self) -> str:
        """Return a deterministic fingerprint for all selected state layouts."""

        payload = {
            "scalar": None if self.layout is None else self.layout.model_dump(mode="json"),
            "agent_boolean": (
                None
                if self.agent_boolean_layout is None
                else self.agent_boolean_layout.model_dump(mode="json")
            ),
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    @property
    def agent_row_count(self) -> int:
        """Return row count for the exact bound state, without inventing entity IDs."""

        return self.state.agents.size


def empty_model_scalar_state(layout: ModelScalarStateLayout) -> ModelScalarState:
    """Create the fixed-shape absent carrier for one selected verified layout."""

    return ModelScalarState.empty(len(layout.slots))


def empty_model_agent_boolean_state(
    layout: ModelAgentBooleanStateLayout,
    *,
    n_agents: int,
) -> ModelAgentBooleanState:
    """Create an absent carrier for one selected registered Boolean layout."""

    if type(layout) is not ModelAgentBooleanStateLayout:
        raise ModelScalarStateAccessError("model_agent_boolean_state_layout_required")
    return ModelAgentBooleanState.empty(len(layout.slots), n_agents)


def bind_model_state(
    state: GlobalState,
    *,
    selected_registry_bundle_ref: ArtifactRef,
    store: CoreJSONArtifactStore,
    slot_ids: tuple[str, ...],
) -> BoundModelState:
    """Initialize model state from an empty GlobalState and a selected CAS bundle.

    The layout is derived from the opened registry bundle here; callers cannot
    provide an independently asserted layout at the initialization boundary.
    """

    layout = build_model_scalar_state_layout(
        store=store,
        registry_bundle_ref=selected_registry_bundle_ref,
        slot_ids=slot_ids,
    )
    _validate_selected_layout(
        layout,
        selected_registry_bundle_ref=selected_registry_bundle_ref,
        selected_layout_sha256=layout.layout_sha256,
    )
    if type(state) is not GlobalState:
        raise ModelScalarStateAccessError("model_scalar_state_global_state_required")
    if state.model_scalar_state is not None:
        raise ModelScalarStateAccessError("model_scalar_state_initial_binding_requires_empty_state")
    state = state.replace(model_scalar_state=empty_model_scalar_state(layout))
    _validate_carrier_shape(state.model_scalar_state, len(layout.slots))
    return BoundModelState(state=state, layout=layout)


def bind_model_agent_boolean_state(
    state: GlobalState | BoundModelState,
    *,
    selected_registry_bundle_ref: ArtifactRef,
    store: CoreJSONArtifactStore,
    slot_ids: tuple[str, ...],
) -> BoundModelState:
    """Attach absent per-agent Boolean slots from the exact selected registry.

    Row positions retain the exact ordering already present in ``state``. This
    operation does not infer a participant identity or value from another field.
    """

    layout = build_model_agent_boolean_state_layout(
        store=store,
        registry_bundle_ref=selected_registry_bundle_ref,
        slot_ids=slot_ids,
    )
    existing_bound = state if type(state) is BoundModelState else None
    payload_state = existing_bound.state if existing_bound is not None else state
    if type(payload_state) is not GlobalState:
        raise ModelScalarStateAccessError("model_scalar_state_global_state_required")
    if existing_bound is not None and existing_bound.agent_boolean_layout is not None:
        raise ModelScalarStateAccessError(
            "model_agent_boolean_state_initial_binding_requires_empty_state"
        )
    if payload_state.model_agent_boolean_state is not None:
        raise ModelScalarStateAccessError(
            "model_agent_boolean_state_initial_binding_requires_empty_state"
        )
    payload_state = payload_state.replace(
        model_agent_boolean_state=empty_model_agent_boolean_state(
            layout,
            n_agents=payload_state.agents.size,
        )
    )
    return BoundModelState(
        state=payload_state,
        layout=None if existing_bound is None else existing_bound.layout,
        layout_ref=None if existing_bound is None else existing_bound.layout_ref,
        source_snapshot_ref=None if existing_bound is None else existing_bound.source_snapshot_ref,
        agent_boolean_layout=layout,
    )


def reattach_model_state_after_execution(
    bound_state: BoundModelState,
    executed_state: GlobalState,
) -> BoundModelState:
    """Reattach selected layouts after checking per-agent row identity.

    Registered per-agent state is indexed by the exact row ordering of the
    admitted state. A same-sized state with different occupants cannot inherit
    those values. When durable IDs are unavailable, the only verifiable
    reattachment is one that retains the identical agent-state object.
    """

    if type(bound_state) is not BoundModelState or type(executed_state) is not GlobalState:
        raise ModelScalarStateAccessError("model_scalar_state_execution_binding_invalid")
    if bound_state.layout is not None:
        _validate_carrier_shape(executed_state.model_scalar_state, len(bound_state.layout.slots))
    if bound_state.agent_boolean_layout is not None:
        _validate_agent_boolean_row_identity(
            bound_state.state.agents,
            executed_state.agents,
        )
        _validate_boolean_carrier_shape(
            executed_state.model_agent_boolean_state,
            len(bound_state.agent_boolean_layout.slots),
            executed_state.agents.size,
        )
    return BoundModelState(
        state=executed_state,
        layout=bound_state.layout,
        layout_ref=bound_state.layout_ref,
        source_snapshot_ref=bound_state.source_snapshot_ref,
        agent_boolean_layout=bound_state.agent_boolean_layout,
        agent_boolean_layout_ref=bound_state.agent_boolean_layout_ref,
    )


def _validate_agent_boolean_row_identity(previous_agents: Any, next_agents: Any) -> None:
    """Reject reattachment when the ordered population identity is unproved."""

    previous_ids = getattr(previous_agents, "agent_id", None)
    next_ids = getattr(next_agents, "agent_id", None)
    if previous_ids is None and next_ids is None:
        if next_agents is previous_agents:
            return
        raise ModelScalarStateAccessError("model_agent_boolean_state_agent_identity_unavailable")
    if previous_ids is None or next_ids is None:
        raise ModelScalarStateAccessError("model_agent_boolean_state_agent_identity_unavailable")
    try:
        previous_array = np.asarray(previous_ids)
        next_array = np.asarray(next_ids)
    except (TypeError, ValueError) as exc:
        raise ModelScalarStateAccessError(
            "model_agent_boolean_state_agent_identity_invalid"
        ) from exc
    if (
        previous_array.ndim != 1
        or next_array.ndim != 1
        or previous_array.shape != (int(previous_agents.size),)
        or next_array.shape != (int(next_agents.size),)
        or previous_array.dtype.kind not in {"i", "u"}
        or next_array.dtype.kind not in {"i", "u"}
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_agent_identity_invalid")
    try:
        previous_active = np.asarray(previous_agents.active)
        next_active = np.asarray(next_agents.active)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ModelScalarStateAccessError(
            "model_agent_boolean_state_agent_identity_invalid"
        ) from exc
    if (
        previous_active.shape != previous_array.shape
        or next_active.shape != next_array.shape
        or previous_active.dtype != np.dtype(np.bool_)
        or next_active.dtype != np.dtype(np.bool_)
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_agent_identity_invalid")
    if np.unique(previous_array[previous_active]).size != int(
        np.count_nonzero(previous_active)
    ) or np.unique(next_array[next_active]).size != int(np.count_nonzero(next_active)):
        raise ModelScalarStateAccessError("model_agent_boolean_state_agent_identity_not_unique")
    if not np.array_equal(previous_array, next_array):
        raise ModelScalarStateAccessError("model_agent_boolean_state_agent_identity_changed")


def read_model_scalar_state_slot(
    bound_state: BoundModelState,
    *,
    slot_id: str,
    selected_registry_bundle_ref: ArtifactRef,
    selected_layout_sha256: str,
) -> jnp.ndarray:
    """Read a present finite scalar after checking its selected host-side identity.

    The returned scalar array may be passed as an ordinary JAX argument. This
    function itself must not be called from inside ``jit``, ``scan``, or another
    transformed numerical function.
    """

    _validate_bound_context(
        bound_state,
        selected_registry_bundle_ref=selected_registry_bundle_ref,
        selected_layout_sha256=selected_layout_sha256,
    )
    layout = bound_state.layout
    if layout is None:
        raise ModelScalarStateAccessError("model_scalar_state_layout_required")
    carrier = bound_state.state.model_scalar_state
    assert carrier is not None
    _validate_carrier_shape(carrier, len(layout.slots))
    descriptor = _slot_descriptor(layout, slot_id)
    present = np.asarray(carrier.present[descriptor.index])
    value = np.asarray(carrier.values[descriptor.index])
    if present.shape != () or present.dtype != np.dtype(np.bool_):
        raise ModelScalarStateAccessError("model_scalar_state_presence_invalid")
    if not bool(present.item()):
        raise ModelScalarStateAccessError("model_scalar_state_slot_absent")
    if value.shape != () or value.dtype != np.dtype(np.float32):
        raise ModelScalarStateAccessError("model_scalar_state_value_invalid")
    if not bool(np.isfinite(value).item()):
        raise ModelScalarStateAccessError("model_scalar_state_value_nonfinite")
    return carrier.values[descriptor.index]


def write_model_scalar_state_slot(
    bound_state: BoundModelState,
    *,
    slot_id: str,
    value: Any,
    selected_registry_bundle_ref: ArtifactRef,
    selected_layout_sha256: str,
) -> BoundModelState:
    """Return state with one finite scalar slot present and written.

    Callers must be the existing authorized binding owner or patch VM after
    validating ownership and merge semantics. This primitive validates the
    selected layout and numeric representation; it does not grant authority.
    """

    _validate_bound_context(
        bound_state,
        selected_registry_bundle_ref=selected_registry_bundle_ref,
        selected_layout_sha256=selected_layout_sha256,
    )
    layout = bound_state.layout
    if layout is None:
        raise ModelScalarStateAccessError("model_scalar_state_layout_required")
    descriptor = _slot_descriptor(layout, slot_id)
    scalar = np.asarray(value)
    if scalar.shape != () or scalar.dtype.hasobject or scalar.dtype.kind not in {"i", "u", "f"}:
        raise ModelScalarStateAccessError("model_scalar_state_write_requires_numeric_scalar")
    if not bool(np.isfinite(scalar).item()):
        raise ModelScalarStateAccessError("model_scalar_state_write_nonfinite")
    converted = np.asarray(scalar, dtype=np.float32)
    if not bool(np.isfinite(converted).item()):
        raise ModelScalarStateAccessError("model_scalar_state_write_out_of_range")

    carrier = bound_state.state.model_scalar_state
    assert carrier is not None
    _validate_carrier_shape(carrier, len(layout.slots))
    updated = ModelScalarState(
        values=carrier.values.at[descriptor.index].set(jnp.asarray(converted, dtype=jnp.float32)),
        present=carrier.present.at[descriptor.index].set(True),
    )
    return BoundModelState(
        state=bound_state.state.replace(model_scalar_state=updated),
        layout=layout,
        layout_ref=bound_state.layout_ref,
        source_snapshot_ref=bound_state.source_snapshot_ref,
        agent_boolean_layout=bound_state.agent_boolean_layout,
        agent_boolean_layout_ref=bound_state.agent_boolean_layout_ref,
    )


def read_model_agent_boolean_state_slot(
    bound_state: BoundModelState,
    *,
    slot_id: str,
    selected_registry_bundle_ref: ArtifactRef,
    selected_layout_sha256: str,
) -> tuple[np.ndarray, np.ndarray]:
    """Read one registered slot as ``(values, present)`` aligned to state rows.

    A false presence bit means unknown/absent. The value at that row is a
    canonical storage bit and must not be used as an observed ``False``.
    """

    layout = bound_state.agent_boolean_layout
    if layout is None:
        raise ModelScalarStateAccessError("model_agent_boolean_state_layout_required")
    _validate_boolean_bound_context(
        bound_state,
        selected_registry_bundle_ref=selected_registry_bundle_ref,
        selected_layout_sha256=selected_layout_sha256,
    )
    carrier = bound_state.state.model_agent_boolean_state
    assert carrier is not None
    _validate_boolean_carrier_shape(carrier, len(layout.slots), bound_state.agent_row_count)
    descriptor = _boolean_slot_descriptor(layout, slot_id)
    values = np.asarray(carrier.values[descriptor.index]).copy()
    present = np.asarray(carrier.present[descriptor.index]).copy()
    if values.shape != (bound_state.agent_row_count,) or values.dtype != np.dtype(np.bool_):
        raise ModelScalarStateAccessError("model_agent_boolean_state_value_invalid")
    if present.shape != values.shape or present.dtype != np.dtype(np.bool_):
        raise ModelScalarStateAccessError("model_agent_boolean_state_presence_invalid")
    return values, present


def write_model_agent_boolean_state_slot(
    bound_state: BoundModelState,
    *,
    slot_id: str,
    values: Any,
    present: Any,
    selected_registry_bundle_ref: ArtifactRef,
    selected_layout_sha256: str,
) -> BoundModelState:
    """Return state with one explicitly supplied Boolean vector and presence map."""

    _validate_boolean_bound_context(
        bound_state,
        selected_registry_bundle_ref=selected_registry_bundle_ref,
        selected_layout_sha256=selected_layout_sha256,
    )
    layout = bound_state.agent_boolean_layout
    if layout is None:
        raise ModelScalarStateAccessError("model_agent_boolean_state_layout_required")
    descriptor = _boolean_slot_descriptor(layout, slot_id)
    values_array = np.asarray(values)
    present_array = np.asarray(present)
    row_count = bound_state.agent_row_count
    if (
        values_array.shape != (row_count,)
        or values_array.dtype != np.dtype(np.bool_)
        or present_array.shape != (row_count,)
        or present_array.dtype != np.dtype(np.bool_)
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_write_vector_invalid")
    if bool(np.any(values_array[~present_array])):
        raise ModelScalarStateAccessError(
            "model_agent_boolean_state_absent_value_not_canonical_false"
        )
    carrier = bound_state.state.model_agent_boolean_state
    assert carrier is not None
    updated = ModelAgentBooleanState(
        values=carrier.values.at[descriptor.index].set(jnp.asarray(values_array)),
        present=carrier.present.at[descriptor.index].set(jnp.asarray(present_array)),
    )
    return BoundModelState(
        state=bound_state.state.replace(model_agent_boolean_state=updated),
        layout=bound_state.layout,
        layout_ref=bound_state.layout_ref,
        source_snapshot_ref=bound_state.source_snapshot_ref,
        agent_boolean_layout=layout,
        agent_boolean_layout_ref=bound_state.agent_boolean_layout_ref,
    )


def update_model_agent_boolean_state_slot(
    bound_state: BoundModelState,
    *,
    slot_id: str,
    active: Any,
    value: bool,
    selected_registry_bundle_ref: ArtifactRef,
    selected_layout_sha256: str,
) -> BoundModelState:
    """Set only selected state rows and preserve other values and knowledge bits."""

    if type(value) is not bool:
        raise ModelScalarStateAccessError("model_agent_boolean_state_write_requires_bool")
    old_values, old_present = read_model_agent_boolean_state_slot(
        bound_state,
        slot_id=slot_id,
        selected_registry_bundle_ref=selected_registry_bundle_ref,
        selected_layout_sha256=selected_layout_sha256,
    )
    active_mask = np.asarray(active)
    if active_mask.shape != (bound_state.agent_row_count,) or active_mask.dtype != np.dtype(
        np.bool_
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_active_mask_invalid")
    if bool(np.any(active_mask & ~np.asarray(bound_state.state.agents.active, dtype=np.bool_))):
        raise ModelScalarStateAccessError("model_agent_boolean_state_inactive_row_selected")
    values = old_values.copy()
    present = old_present.copy()
    values[active_mask] = value
    present[active_mask] = True
    return write_model_agent_boolean_state_slot(
        bound_state,
        slot_id=slot_id,
        values=values,
        present=present,
        selected_registry_bundle_ref=selected_registry_bundle_ref,
        selected_layout_sha256=selected_layout_sha256,
    )


def _validate_bound_context(
    bound_state: BoundModelState,
    *,
    selected_registry_bundle_ref: ArtifactRef,
    selected_layout_sha256: str,
) -> None:
    if type(bound_state) is not BoundModelState:
        raise ModelScalarStateAccessError("model_scalar_state_layout_binding_required")
    if bound_state.layout is None:
        raise ModelScalarStateAccessError("model_scalar_state_layout_required")
    _validate_selected_layout(
        bound_state.layout,
        selected_registry_bundle_ref=selected_registry_bundle_ref,
        selected_layout_sha256=selected_layout_sha256,
    )


def _validate_selected_layout(
    layout: ModelScalarStateLayout,
    *,
    selected_registry_bundle_ref: ArtifactRef,
    selected_layout_sha256: str,
) -> None:
    if type(layout) is not ModelScalarStateLayout:
        raise ModelScalarStateAccessError("model_scalar_state_layout_required")
    if not isinstance(selected_registry_bundle_ref, ArtifactRef):
        raise ModelScalarStateAccessError("model_scalar_state_selected_registry_ref_required")
    if artifact_ref_identity_key(layout.registry_bundle_ref) != artifact_ref_identity_key(
        selected_registry_bundle_ref
    ):
        raise ModelScalarStateAccessError("model_scalar_state_registry_bundle_mismatch")
    if layout.layout_sha256 != selected_layout_sha256:
        raise ModelScalarStateAccessError("model_scalar_state_layout_mismatch")


def _validate_layout_ref(
    layout_ref: ModelScalarStateLayoutRef,
    layout: ModelScalarStateLayout,
) -> None:
    if (
        type(layout_ref) is not ModelScalarStateLayoutRef
        or layout_ref.kind != "foundry.model_scalar_state_layout"
        or layout_ref.media_type != "application/json"
        or layout_ref.manifest_profile_sha256 is None
        or layout.registry_bundle_ref.manifest_profile_sha256 is None
    ):
        raise ModelScalarStateAccessError("model_scalar_state_layout_ref_invalid")


def _validate_boolean_bound_context(
    bound_state: BoundModelState,
    *,
    selected_registry_bundle_ref: ArtifactRef,
    selected_layout_sha256: str,
) -> None:
    if type(bound_state) is not BoundModelState:
        raise ModelScalarStateAccessError("model_agent_boolean_state_layout_binding_required")
    if bound_state.agent_boolean_layout is None:
        raise ModelScalarStateAccessError("model_agent_boolean_state_layout_required")
    _validate_boolean_selected_layout(
        bound_state.agent_boolean_layout,
        selected_registry_bundle_ref=selected_registry_bundle_ref,
        selected_layout_sha256=selected_layout_sha256,
    )


def _validate_boolean_selected_layout(
    layout: ModelAgentBooleanStateLayout,
    *,
    selected_registry_bundle_ref: ArtifactRef,
    selected_layout_sha256: str,
) -> None:
    if type(layout) is not ModelAgentBooleanStateLayout:
        raise ModelScalarStateAccessError("model_agent_boolean_state_layout_required")
    if not isinstance(selected_registry_bundle_ref, ArtifactRef):
        raise ModelScalarStateAccessError("model_agent_boolean_state_registry_ref_required")
    if artifact_ref_identity_key(layout.registry_bundle_ref) != artifact_ref_identity_key(
        selected_registry_bundle_ref
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_registry_bundle_mismatch")
    if layout.layout_sha256 != selected_layout_sha256:
        raise ModelScalarStateAccessError("model_agent_boolean_state_layout_mismatch")


def _validate_boolean_layout_ref(
    layout_ref: ModelAgentBooleanStateLayoutRef,
    layout: ModelAgentBooleanStateLayout,
) -> None:
    if (
        type(layout_ref) is not ModelAgentBooleanStateLayoutRef
        or layout_ref.kind != "foundry.model_agent_boolean_state_layout"
        or layout_ref.media_type != "application/json"
        or layout_ref.manifest_profile_sha256 is None
        or layout.registry_bundle_ref.manifest_profile_sha256 is None
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_layout_ref_invalid")


def _boolean_slot_descriptor(
    layout: ModelAgentBooleanStateLayout,
    slot_id: str,
) -> ModelAgentBooleanStateSlot:
    try:
        return layout.slot(slot_id)
    except (KeyError, TypeError) as exc:
        raise ModelScalarStateAccessError(
            "model_agent_boolean_state_slot_not_in_selected_layout"
        ) from exc


def _validate_boolean_carrier_shape(
    carrier: ModelAgentBooleanState,
    slot_count: int,
    agent_count: int,
) -> None:
    if type(carrier) is not ModelAgentBooleanState:
        raise ModelScalarStateAccessError("model_agent_boolean_state_carrier_invalid")
    expected_shape = (slot_count, agent_count)
    if (
        tuple(carrier.values.shape) != expected_shape
        or carrier.values.dtype != jnp.bool_
        or tuple(carrier.present.shape) != expected_shape
        or carrier.present.dtype != jnp.bool_
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_layout_shape_mismatch")


def _validate_boolean_carrier_values(carrier: ModelAgentBooleanState) -> None:
    """Require canonical bytes for absent entries without assigning them meaning."""

    values = np.asarray(carrier.values)
    present = np.asarray(carrier.present)
    if not bool(np.equal(values[~present], False).all()):
        raise ModelScalarStateAccessError(
            "model_agent_boolean_state_absent_value_not_canonical_false"
        )


def persist_model_agent_boolean_state_seed(
    store: CoreJSONArtifactStore,
    *,
    seed: ModelAgentBooleanStateSeed,
) -> ModelAgentBooleanStateSeedRef:
    """Persist one candidate seed with exact data, registry, and source lineage."""

    if type(seed) is not ModelAgentBooleanStateSeed:
        raise ModelScalarStateAccessError("model_agent_boolean_state_seed_required")
    build_model_agent_boolean_state_layout(
        store=store,
        registry_bundle_ref=seed.registry_bundle_ref,
        slot_ids=tuple(item.slot_id for item in seed.slots),
    )
    inputs = [
        input_ref_from_artifact_ref(seed.source_ref, role="source"),
        input_ref_from_artifact_ref(seed.data_snapshot_ref, role="data_snapshot"),
        input_ref_from_artifact_ref(seed.registry_bundle_ref, role="registry_bundle"),
    ]
    ref = store.put_json(
        seed,
        PutOptions(
            kind="foundry.model_agent_boolean_state_seed",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.core.ModelAgentBooleanStateSeed",
                version=seed.schema_version,
            ),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )
    try:
        return ModelAgentBooleanStateSeedRef.model_validate(ref.model_dump(mode="python"))
    except Exception as exc:
        raise ModelScalarStateAccessError("model_agent_boolean_state_seed_ref_unselected") from exc


def load_model_agent_boolean_state_seed(
    store: CoreJSONArtifactStore,
    *,
    seed_ref: ModelAgentBooleanStateSeedRef,
) -> ModelAgentBooleanStateSeed:
    """Reopen a seed only when its CAS identity and complete lineage match."""

    if (
        type(seed_ref) is not ModelAgentBooleanStateSeedRef
        or seed_ref.manifest_profile_sha256 is None
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_seed_selected_ref_required")
    try:
        manifest = store.get_manifest(seed_ref)
        payload = load_core_json_artifact(store, seed_ref)
        seed = ModelAgentBooleanStateSeed.model_validate_json(
            json.dumps(payload, sort_keys=True, separators=(",", ":"))
        )
    except Exception as exc:
        raise ModelScalarStateAccessError("model_agent_boolean_state_seed_unavailable") from exc
    expected_inputs = [
        input_ref_from_artifact_ref(seed.source_ref, role="source"),
        input_ref_from_artifact_ref(seed.data_snapshot_ref, role="data_snapshot"),
        input_ref_from_artifact_ref(seed.registry_bundle_ref, role="registry_bundle"),
    ]
    if (
        manifest.kind != "foundry.model_agent_boolean_state_seed"
        or manifest.media_type != "application/json"
        or manifest.artifact_schema
        != SchemaInfo(name="polisyos.core.ModelAgentBooleanStateSeed", version="1.0")
        or manifest.inputs != expected_inputs
        or str(seed_ref.artifact_id) != str(manifest.artifact_id)
        or artifact_manifest_profile_sha256(manifest) != seed_ref.manifest_profile_sha256
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_seed_lineage_mismatch")
    return seed


def seed_model_agent_boolean_state(
    bound_state: BoundModelState,
    *,
    seed: ModelAgentBooleanStateSeed,
    selected_data_snapshot_ref: ArtifactRef,
    selected_base: GlobalState,
) -> BoundModelState:
    """Apply row positions only to the population selected by the input-binding owner.

    The data snapshot identifies the ordering used when producing the seed.
    The selected base is its materialized Foundry population. Its snapshot
    reference is a distinct artifact and cannot stand in for the data ref.
    """
    if artifact_ref_identity_key(seed.data_snapshot_ref) != artifact_ref_identity_key(
        selected_data_snapshot_ref
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_seed_data_snapshot_mismatch")
    _validate_agent_boolean_row_identity(selected_base.agents, bound_state.state.agents)

    layout = bound_state.agent_boolean_layout
    if layout is None:
        raise ModelScalarStateAccessError("model_agent_boolean_state_layout_required")
    if seed.agent_count != bound_state.agent_row_count:
        raise ModelScalarStateAccessError("model_agent_boolean_state_seed_row_count_mismatch")
    if artifact_ref_identity_key(seed.registry_bundle_ref) != artifact_ref_identity_key(
        layout.registry_bundle_ref
    ):
        raise ModelScalarStateAccessError("model_agent_boolean_state_seed_registry_mismatch")
    if tuple(slot.slot_id for slot in seed.slots) != tuple(slot.slot_id for slot in layout.slots):
        raise ModelScalarStateAccessError("model_agent_boolean_state_seed_layout_mismatch")
    seeded = bound_state
    for slot_seed in seed.slots:
        values = np.zeros((bound_state.agent_row_count,), dtype=np.bool_)
        present = np.zeros((bound_state.agent_row_count,), dtype=np.bool_)
        present[list(slot_seed.present_rows)] = True
        values[list(slot_seed.true_rows)] = True
        seeded = write_model_agent_boolean_state_slot(
            seeded,
            slot_id=slot_seed.slot_id,
            values=values,
            present=present,
            selected_registry_bundle_ref=layout.registry_bundle_ref,
            selected_layout_sha256=layout.layout_sha256,
        )
    return seeded


def _slot_descriptor(layout: ModelScalarStateLayout, slot_id: str):
    try:
        return layout.slot(slot_id)
    except (KeyError, TypeError) as exc:
        raise ModelScalarStateAccessError("model_scalar_state_slot_not_in_selected_layout") from exc


def _validate_carrier_shape(carrier: ModelScalarState, slot_count: int) -> None:
    if type(carrier) is not ModelScalarState:
        raise ModelScalarStateAccessError("model_scalar_state_carrier_invalid")
    if (
        tuple(carrier.values.shape) != (slot_count,)
        or carrier.values.dtype != jnp.float32
        or tuple(carrier.present.shape) != (slot_count,)
        or carrier.present.dtype != jnp.bool_
    ):
        raise ModelScalarStateAccessError("model_scalar_state_layout_shape_mismatch")


def _validate_carrier_values(carrier: ModelScalarState) -> None:
    """Validate host-visible numeric values without entering a JAX transform."""

    values = np.asarray(carrier.values)
    present = np.asarray(carrier.present)
    if not bool(np.isfinite(values).all()):
        raise ModelScalarStateAccessError("model_scalar_state_value_nonfinite")
    if not bool(np.equal(values[~present], np.float32(0.0)).all()):
        raise ModelScalarStateAccessError("model_scalar_state_absent_value_not_canonical_zero")
