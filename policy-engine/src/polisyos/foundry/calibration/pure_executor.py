"""Run side-effect-free Foundry simulation scans for differentiable calibration.

This module separates synthetic dynamics from measurement loss. It compiles a
`ProgramGraph` and `ExecPlan` into a static in-memory bundle, applies trainable
parameter updates without mutating CAS artifacts, and replays mechanism
patches through `jax.lax.scan()` to produce trace tensors consumed by
`Calibrator.run()`.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

import equinox as eqx
import jax
import jax.numpy as jnp
from jax import custom_batching
from pydantic import TypeAdapter

from polisyos.core.contracts.foundry import ExecPlan, ProgramGraph
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.execute._internal.numeric import is_jax_tracer
from polisyos.foundry.methods.catalog.mechanism.runtime_registry import (
    create_mechanism_from_spec,
    read_mechanism_executable_binding,
)
from polisyos.foundry.methods.components.merge_engine import JAXMergeEngine
from polisyos.ir.governance.schedule import ScheduleSpec, schedule_range
from polisyos.ir.governance.selector_expr import (
    SelectorAll,
    SelectorAny,
    SelectorExpr,
    SelectorNot,
    SelectorPredicate,
)
from polisyos.ir.kernel import (
    MechanismTypeRegistry,
    MergeRuleKind,
    MergeRuleRegistry,
    SelectorFieldRegistry,
    SlotRegistry,
    SlotScope,
)
from polisyos.ir.model_layer.types import SelectorOperator

PendingPatchRecord = tuple[str, dict[str, Any]]


class _DefaultFidelity(StrEnum):
    RELAXED = "relaxed"


@dataclass
class PreparedNode:
    """Represent one precompiled mechanism/op node for pure in-memory replay.

    Attributes:
        node_id: Program-graph node ID used for diagnostics and rank ordering.
        mechanism_type: Runtime mechanism implementation to instantiate.
        rank: Deterministic tie-break rank used by priority merges.
        start: First active step for the node schedule.
        end: Last active step for the node schedule.
        mechanism: Instantiated mechanism object with current parameter values.
        outputs: Slot IDs that the node may patch.
        selector: Optional selector mask applied before patch emission.
        priority: Optional schedule priority propagated into merge records.
    """

    node_id: str
    mechanism_type: str
    rank: int
    start: int
    end: int
    mechanism: Any
    outputs: list[str]
    selector: SelectorExpr | None = None
    priority: int | None = None


@dataclass
class TrainableHandle:
    """Point to a mechanism field that can be updated during calibration."""

    node_index: int
    node_id: str
    mechanism_type: str
    field_name: str
    lower: float | None
    upper: float | None
    selector: SelectorExpr | None = None
    prior_mean: float | None = None
    prior_std: float | None = None


@dataclass
class StaticBundle:
    """Bundle immutable compile-time registries and prepared nodes for replay."""

    nodes: list[PreparedNode]
    incoming_dependencies: dict[str, tuple[str, ...]]
    slot_registry: SlotRegistry
    mechanism_registry: MechanismTypeRegistry
    merge_registry: MergeRuleRegistry
    selector_field_registry: SelectorFieldRegistry | None
    trainables: list[TrainableHandle]


def compile_program(
    program_graph: ProgramGraph,
    exec_plan: ExecPlan,
    *,
    mechanism_registry: MechanismTypeRegistry,
    slot_registry: SlotRegistry,
    merge_registry: MergeRuleRegistry,
    selector_field_registry: SelectorFieldRegistry | None = None,
    base_state: GlobalState | None = None,
    parameter_loader: Callable[[Any], dict[str, Any]] | None = None,
    force_fidelity: str | None = _DefaultFidelity.RELAXED,
    default_temperature: float | None = 1.0,
    force_override: bool = True,
) -> StaticBundle:
    """Compile `ProgramGraph` + `ExecPlan` into a pure replay bundle.

    The resulting `StaticBundle` is safe to reuse across optimizer steps: only
    trainable mechanism fields are replaced, while schedules, merge rules,
    selectors, and registry contracts remain static. `parameter_loader` is the
    only boundary callback and should be deterministic for a given `params_ref`
    or node payload.

    Args:
        program_graph: Compiled Foundry program graph.
        exec_plan: Execution plan that defines node order and runtime flags.
        mechanism_registry: Registry used to instantiate node mechanisms.
        slot_registry: Slot schema used by merge application.
        merge_registry: Merge-rule registry used to combine node patches.
        selector_field_registry: Optional selector-field mapping for mask
            evaluation.
        base_state: Optional state snapshot used to infer entity sizes during
            mechanism construction.
        parameter_loader: Optional callback returning `{"schedule": ..., "params": ...}`
            payloads for each node or `params_ref`.
        force_fidelity: Explicit calibration fidelity override. The omitted
            default retains the historical relaxed behavior for unpinned payloads.
        default_temperature: Default relaxed-mode temperature when the
            mechanism spec supports it.
        force_override: Whether forced fidelity/temperature should override
            explicit node parameters.

    Returns:
        `StaticBundle` with prepared nodes and trainable handles.

    Raises:
        ValueError: If selector payloads or schedules cannot be validated, or
            mechanism instantiation fails for invalid registry/parameter input.
    """
    order = exec_plan.order or [node.node_id for node in program_graph.nodes]
    node_map = {node.node_id: node for node in program_graph.nodes}

    n_agents = getattr(base_state.agents, "size", None) if base_state is not None else None
    if n_agents is None and base_state is not None:
        n_agents = int(base_state.agents.income.shape[0])
    n_firms = getattr(base_state.firms, "size", None) if base_state is not None else None
    if n_firms is None and base_state is not None:
        n_firms = int(base_state.firms.capital.shape[0])

    max_steps = int(exec_plan.max_steps or 0)
    prepared: list[PreparedNode] = []
    trainables: list[TrainableHandle] = []
    selector_adapter = TypeAdapter(SelectorExpr)
    mask_map: dict[str, SelectorExpr] = {}

    for node in program_graph.nodes:
        if node.node_kind != "op" or node.op is None:
            continue
        if node.op.op_kind != "make_mask":
            continue
        selector_payload = node.op.params.get("selector")
        if selector_payload is None:
            continue
        mask_map[node.node_id] = selector_adapter.validate_python(selector_payload)

    for node_id in order:
        node = node_map.get(node_id)
        if node is None:
            continue

        if node.node_kind not in {"mechanism", "op"}:
            continue

        mechanism_type = node.mechanism_type
        params_ref = node.params_ref
        selector = None
        mask_id = None
        if node.node_kind == "op" and node.op and node.op.op_kind == "apply_mechanism":
            mechanism_type = node.op.params.get("mechanism_type") or mechanism_type
            params_ref = node.op.params.get("params_ref") or params_ref
            selector = node.op.params.get("selector")
            mask_id = node.op.params.get("mask_id")
        if mechanism_type is None:
            continue

        payload: dict[str, Any] = {}
        if parameter_loader is not None:
            payload = parameter_loader(params_ref or node) or {}
        schedule_payload = payload.get("schedule")
        if schedule_payload is None:
            if max_steps <= 0:
                raise ValueError(
                    "compile_program requires exec_plan.max_steps > 0 when parameter_loader "
                    f"does not provide schedule for node '{node_id}'"
                )
            schedule = ScheduleSpec(start_step=0, duration_steps=max_steps)
        else:
            schedule = ScheduleSpec.model_validate(schedule_payload)
        start, end = schedule_range(schedule)
        params = dict(payload.get("params", {}))
        priority = payload.get("priority")
        mech_spec = mechanism_registry.mechanisms.get(mechanism_type)
        executable = read_mechanism_executable_binding(payload)
        forced_mode = force_fidelity
        if executable is not None and forced_mode is _DefaultFidelity.RELAXED:
            forced_mode = None
        fidelity_value = "hard" if forced_mode == "discrete" else forced_mode
        override_applied = False
        if forced_mode and mech_spec and "fidelity" in mech_spec.params:
            override_applied = force_override or "fidelity" not in params
            if override_applied:
                params["fidelity"] = fidelity_value
            effective_fidelity = params.get("fidelity")
            if effective_fidelity == "discrete":
                effective_fidelity = "hard"
                if force_override or "fidelity" not in params:
                    params["fidelity"] = effective_fidelity
            # В "discrete" режиме (=> hard) температура не должна влиять на исполнение.
            # Но если пользователь явно задал hard+temperature и override выключен,
            # мы сохраняем температуру (см. тест compile_respects_no_override).
            if force_override and forced_mode == "discrete":
                params.pop("temperature", None)
            if (
                effective_fidelity == "relaxed"
                and "temperature" in mech_spec.params
                and "temperature" not in params
                and default_temperature is not None
            ):
                params["temperature"] = float(default_temperature)
        mechanism = create_mechanism_from_spec(
            mechanism_type,
            params,
            n_agents=n_agents,
            n_firms=n_firms,
            mechanism_spec=mech_spec,
            selected_fidelity=(
                (fidelity_value if override_applied else payload.get("selected_fidelity"))
                if executable is not None
                else None
            ),
            executable_binding=executable,
        )
        selector_payload = selector
        if selector_payload is None and mask_id in mask_map:
            selector_payload = mask_map[mask_id]
        if selector_payload is None:
            selector_payload = payload.get("target")
        selector_expr = (
            selector_adapter.validate_python(selector_payload)
            if selector_payload is not None
            else None
        )
        if selector_expr is not None:
            _validate_selector_structure(
                selector_expr,
                selector_field_registry=selector_field_registry,
                base_state=base_state,
            )
        prepared.append(
            PreparedNode(
                node_id=node_id,
                mechanism_type=mechanism_type,
                rank=-1,
                start=int(start),
                end=int(end),
                mechanism=mechanism,
                outputs=list(node.outputs),
                selector=selector_expr,
                priority=priority,
            )
        )

        mech_spec = mechanism_registry.mechanisms.get(mechanism_type)
        if mech_spec is None:
            continue
        for param_key, param_spec in mech_spec.params.items():
            if not param_spec.trainable:
                continue
            lower = float(param_spec.min_value) if param_spec.min_value is not None else None
            upper = float(param_spec.max_value) if param_spec.max_value is not None else None
            trainables.append(
                TrainableHandle(
                    node_index=len(prepared) - 1,
                    node_id=node_id,
                    mechanism_type=mechanism_type,
                    field_name=param_key,
                    lower=lower,
                    upper=upper,
                    selector=selector_expr,
                    prior_mean=float(param_spec.prior_mean)
                    if param_spec.prior_mean is not None
                    else None,
                    prior_std=float(param_spec.prior_std)
                    if param_spec.prior_std is not None
                    else None,
                )
            )

    sorted_ids = sorted(node.node_id for node in prepared)
    rank_map = {node_id: idx for idx, node_id in enumerate(sorted_ids)}
    prepared = [replace(node, rank=rank_map.get(node.node_id, 0)) for node in prepared]

    return StaticBundle(
        nodes=prepared,
        incoming_dependencies=_incoming_dependencies(program_graph),
        slot_registry=slot_registry,
        mechanism_registry=mechanism_registry,
        merge_registry=merge_registry,
        selector_field_registry=selector_field_registry,
        trainables=trainables,
    )


def _get_state_path(obj: Any, path: str) -> Any:
    current = obj
    for part in path.split("."):
        current = getattr(current, part)
    return current


def _set_state_path(obj: Any, path: str, value: Any) -> Any:
    parts = path.split(".")
    if len(parts) == 1:
        return obj.replace(**{parts[0]: value})
    head, tail = parts[0], parts[1:]
    child = getattr(obj, head)
    updated = _set_state_path(child, ".".join(tail), value)
    return obj.replace(**{head: updated})


def _coerce_selector_scalar(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lower() in {"true", "false"}:
            return text.lower() == "true"
        try:
            return float(Decimal(text))
        except InvalidOperation:
            return value
    return value


def _selector_field_values(
    state: Any,
    field_id: str,
    *,
    selector_field_registry: SelectorFieldRegistry | None,
) -> tuple[jnp.ndarray, SlotScope]:
    if field_id in {"id", "agent_id"}:
        n_agents = getattr(state.agents, "size", None)
        if n_agents is None:
            n_agents = int(state.agents.income.shape[0])
        return jnp.arange(n_agents), SlotScope.PER_AGENT
    if selector_field_registry is None:
        raise ValueError(f"Selector field '{field_id}' requires registry mapping")
    spec = selector_field_registry.fields.get(field_id)
    if spec is None:
        raise ValueError(f"Unknown selector field '{field_id}'")
    if spec.state_path is None:
        raise ValueError(f"Selector field '{field_id}' missing state_path")
    return _get_state_path(state, spec.state_path), spec.scope


# The admission and numerical paths use one supported operator/value law.
_SELECTOR_OPERATORS: dict[SelectorOperator, tuple[str, Callable[[Any, Any], Any]]] = {
    SelectorOperator.EQUALS: ("scalar", lambda values, value: values == value),
    SelectorOperator.NOT_EQUALS: ("scalar", lambda values, value: values != value),
    SelectorOperator.GREATER_THAN: ("scalar", lambda values, value: values > value),
    SelectorOperator.LESS_THAN: ("scalar", lambda values, value: values < value),
    SelectorOperator.GREATER_EQUAL: ("scalar", lambda values, value: values >= value),
    SelectorOperator.LESS_EQUAL: ("scalar", lambda values, value: values <= value),
    SelectorOperator.IN: ("list", lambda values, value: jnp.isin(values, value)),
    SelectorOperator.NOT_IN: ("list", lambda values, value: ~jnp.isin(values, value)),
    SelectorOperator.CONTAINS: ("list", lambda values, value: jnp.isin(values, value)),
    SelectorOperator.BETWEEN: (
        "pair",
        lambda values, value: (values >= value[0]) & (values <= value[1]),
    ),
}


def _validate_selector_operand(operator: SelectorOperator, value: Any) -> None:
    entry = _SELECTOR_OPERATORS.get(operator)
    if entry is None:
        raise ValueError(f"Unsupported selector operator/value: {operator}")
    kind, _ = entry
    sequence = isinstance(value, list)
    if (kind == "scalar" and sequence) or (kind != "scalar" and not sequence):
        raise ValueError(f"Unsupported selector operator/value: {operator} requires {kind}")
    if kind == "pair" and len(value) != 2:
        raise ValueError("Unsupported selector operator/value: between requires two values")


def _apply_operator(values: jnp.ndarray, operator: SelectorOperator, value: Any) -> jnp.ndarray:
    _validate_selector_operand(operator, value)
    coerced = (
        jnp.asarray([_coerce_selector_scalar(item) for item in value])
        if isinstance(value, list)
        else _coerce_selector_scalar(value)
    )
    return _SELECTOR_OPERATORS[operator][1](values, coerced)


def _validate_selector_structure(
    selector: SelectorExpr,
    *,
    selector_field_registry: SelectorFieldRegistry | None,
    base_state: GlobalState | None,
) -> SlotScope:
    """Admit selector structure without evaluating runtime state values."""
    if isinstance(selector, SelectorPredicate):
        if selector.field in {"id", "agent_id"}:
            scope = SlotScope.PER_AGENT
        else:
            if selector_field_registry is None:
                raise ValueError(f"Selector field '{selector.field}' requires registry mapping")
            spec = selector_field_registry.fields.get(selector.field)
            if spec is None:
                raise ValueError(f"Unknown selector field '{selector.field}'")
            if spec.state_path is None:
                raise ValueError(f"Selector field '{selector.field}' missing state_path")
            scope = spec.scope
            if scope not in {SlotScope.PER_AGENT, SlotScope.PER_FIRM}:
                raise ValueError(f"Selector scope '{scope}' is unsupported by pure execution")
            if base_state is None:
                raise ValueError("Selector field requires base_state for structural admission")
            try:
                value = _get_state_path(base_state, spec.state_path)
            except AttributeError as exc:
                raise ValueError(
                    f"Selector field '{selector.field}' state_path is unavailable: "
                    f"{spec.state_path}"
                ) from exc
            size = base_state.agents.size if scope == SlotScope.PER_AGENT else base_state.firms.size
            if getattr(value, "shape", None) != (size,):
                raise ValueError(
                    f"Selector field '{selector.field}' requires one value per {scope}"
                )
        _validate_selector_operand(selector.operator, selector.value)
        return scope
    if isinstance(selector, SelectorNot):
        return _validate_selector_structure(
            selector.clause,
            selector_field_registry=selector_field_registry,
            base_state=base_state,
        )
    if isinstance(selector, (SelectorAll, SelectorAny)):
        scopes = {
            _validate_selector_structure(
                clause,
                selector_field_registry=selector_field_registry,
                base_state=base_state,
            )
            for clause in selector.clauses
        }
        if len(scopes) != 1:
            raise ValueError("Selector mixes scopes; cannot evaluate")
        return scopes.pop()
    raise ValueError(
        f"Unsupported selector expression kind: {getattr(selector, 'kind', type(selector).__name__)}"
    )


def _evaluate_selector(
    node: SelectorExpr,
    state: Any,
    *,
    selector_field_registry: SelectorFieldRegistry | None,
) -> tuple[jnp.ndarray, SlotScope]:
    if isinstance(node, SelectorPredicate):
        values, scope = _selector_field_values(
            state, node.field, selector_field_registry=selector_field_registry
        )
        if isinstance(node.value, str) and node.value.strip().lower() in {"all", "any"}:
            return jnp.ones_like(values, dtype=bool), scope
        return _apply_operator(values, node.operator, node.value), scope
    if isinstance(node, SelectorNot):
        mask, scope = _evaluate_selector(
            node.clause, state, selector_field_registry=selector_field_registry
        )
        return ~mask, scope
    if isinstance(node, (SelectorAll, SelectorAny)):
        masks = []
        scopes: set[SlotScope] = set()
        clauses = node.clauses if isinstance(node, (SelectorAll, SelectorAny)) else []
        for clause in clauses:
            mask, scope = _evaluate_selector(
                clause, state, selector_field_registry=selector_field_registry
            )
            masks.append(mask)
            scopes.add(scope)
        if len(scopes) != 1:
            raise ValueError("Selector mixes scopes; cannot evaluate")
        scope = scopes.pop() if scopes else SlotScope.PER_AGENT
        if not masks:
            return jnp.ones(1, dtype=bool), scope
        if isinstance(node, SelectorAll):
            combined = masks[0]
            for mask in masks[1:]:
                combined = combined & mask
            return combined, scope
        combined = masks[0]
        for mask in masks[1:]:
            combined = combined | mask
        return combined, scope
    raise ValueError("Invalid selector expression")


def apply_trainable_values(bundle: StaticBundle, values: Sequence[Any]) -> StaticBundle:
    """Return a copy of `bundle` with trainable mechanism fields replaced."""
    if not bundle.trainables:
        return bundle
    updated_nodes = list(bundle.nodes)
    for handle, value in zip(bundle.trainables, values):
        node = updated_nodes[handle.node_index]
        mech = eqx.tree_at(lambda m: getattr(m, handle.field_name), node.mechanism, value)
        updated_nodes[handle.node_index] = replace(node, mechanism=mech)
    return replace(bundle, nodes=updated_nodes)


def extract_trainable_values(bundle: StaticBundle) -> list[Any]:
    """Extract current trainable parameter values in `bundle.trainables` order."""
    values: list[Any] = []
    for handle in bundle.trainables:
        mech = bundle.nodes[handle.node_index].mechanism
        values.append(getattr(mech, handle.field_name))
    return values


def _concrete_bool(value: Any) -> bool | None:
    """Return a scalar predicate when it is concrete, otherwise ``None``.

    ``apply_nodes`` is also called from a traced ``lax.scan``.  Converting a
    tracer to ``bool`` would make the schedule Python-dependent and fail under
    JIT/gradient transforms, so only eager scalar predicates take the direct
    path.  The traced path below uses ``lax.cond`` instead.
    """
    if is_jax_tracer(value):
        return None
    try:
        return bool(value)
    except (TypeError, ValueError):
        return None


def _neutral_patch_map(
    state: GlobalState,
    node: PreparedNode,
    *,
    bundle: StaticBundle,
    template: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Build a shape-preserving, semantically inactive patch map.

    The runtime emitter is intentionally not called on the inactive branch.
    During conditional tracing, abstract evaluation supplies the actual patch
    tree, including empty maps, multiple records and record dtypes. It performs
    no numerical emission. Concrete inactive calls retain the declared-slot
    fallback and never invoke an emitter, even for abstract evaluation. Merge
    masks make either form inert for every supported merge rule.
    """
    if template is not None:
        # Array zeros retain declared shapes/dtypes. The actual conditional
        # join is checked below because weak scalar leaves can become strong.
        return jax.tree.map(lambda leaf: jnp.zeros(leaf.shape, dtype=leaf.dtype), template)
    patch_map: dict[str, list[dict[str, Any]]] = {}
    for slot_id in node.outputs:
        slot_spec = bundle.slot_registry.slots.get(slot_id)
        if slot_spec is None or not slot_spec.state_path:
            raise ValueError(f"Slot '{slot_id}' missing state_path for execution")
        base_value = _get_state_path(state, slot_spec.state_path)
        rule = bundle.merge_registry.rules.get(slot_spec.merge_rule.rule_id)
        if rule is None:
            raise ValueError(f"Unknown merge rule '{slot_spec.merge_rule.rule_id}' for '{slot_id}'")

        if rule.kind == MergeRuleKind.SUM:
            record = {"delta": jnp.zeros_like(base_value)}
        else:
            # OVERRIDE, PRIORITY, and ERROR all consume a value.  The record
            # is masked inactive before merge, so the exact neutral value is
            # never selected or counted as a writer.
            record = {"value": jnp.zeros_like(base_value)}
        patch_map.setdefault(slot_id, []).append(record)
    return patch_map


def _emit_node_patches(
    state: GlobalState,
    key: jax.Array,
    node: PreparedNode,
    *,
    target_mask: jax.Array | None,
) -> tuple[dict[str, Any], jax.Array]:
    """Emit one active node's patches after deriving its deterministic subkey."""
    _, sub = jax.random.split(key)
    patch_map, next_key = node.mechanism.emit_patches(
        state,
        sub,
        target_mask=target_mask,
    )
    if patch_map is None:
        raise ValueError(f"Mechanism '{node.mechanism_type}' did not emit patches")
    return patch_map, next_key


@custom_batching.custom_vmap
def _admit_schedule_predicate(active: jax.Array) -> jax.Array:
    """Keep scalar schedules; refuse batching that erases conditional execution."""
    return active


@_admit_schedule_predicate.def_vmap
def _batch_schedule_predicate(
    axis_size: int,
    in_batched: Sequence[bool],
    active: jax.Array,
) -> tuple[jax.Array, bool]:
    del axis_size
    if in_batched[0]:
        # JAX batches a cond with mapped predicates into select, evaluating
        # the emitter even for inactive rows. Refuse mapped numerical execution.
        # A scalar jitted call may already have been traced before this rule
        # runs. Boolean admission is independent of differentiable state/parameters.
        raise ValueError(
            "apply_nodes does not support mapped schedule predicates; "
            "use scalar schedules with vmap or jax.lax.map for per-row schedules"
        )
    return active, False


def apply_nodes(
    state: GlobalState,
    key: jax.Array,
    *,
    bundle: StaticBundle,
    t: jax.Array,
) -> tuple[GlobalState, jax.Array]:
    """Apply active nodes for one scalar schedule step and merge their patches.

    State/parameter rows may be vectorized with a shared scalar schedule.
    Mapping the schedule predicate itself is unsupported, including a mapped
    array of equal steps: JAX cannot establish that homogeneity while tracing.
    Callers needing per-row schedules must retain scalar branches with
    ``jax.lax.map`` rather than ``jax.vmap``.

    Traced branches require a fixed receiving-state shape and dtype. Abstract
    producer/merge evaluation admits that contract without numerically running
    an inactive mechanism; callers must explicitly supply a compatible state
    profile when an active producer would otherwise promote its dtype.

    Raises:
        ValueError: If a schedule predicate is mapped by ``jax.vmap`` or an
            active branch would change a receiving-state shape or dtype.
    """
    visible_state = state
    cur_key = key
    pending_records: tuple[PendingPatchRecord, ...] = ()
    executed_mutating_nodes: tuple[str, ...] = ()

    for node in bundle.nodes:
        if pending_records and _depends_on_executed_mutation(
            node.node_id,
            incoming_dependencies=bundle.incoming_dependencies,
            executed_mutating_nodes=executed_mutating_nodes,
        ):
            visible_state, pending_records = _flush_pending_records(
                visible_state,
                pending_records,
                bundle=bundle,
            )
        active = _admit_schedule_predicate((t >= node.start) & (t <= node.end))
        concrete_active = _concrete_bool(active)
        if concrete_active is True:
            # Keep eager execution observable: an active mechanism still gets
            # its real refusal/finite guards and its real PRNG substream.
            target_mask = None
            if node.selector is not None:
                mask, mask_scope = _evaluate_selector(
                    node.selector,
                    visible_state,
                    selector_field_registry=bundle.selector_field_registry,
                )
                if mask_scope in {SlotScope.PER_AGENT, SlotScope.PER_FIRM}:
                    target_mask = mask
            patch_map, next_key = _emit_node_patches(
                visible_state,
                cur_key,
                node,
                target_mask=target_mask,
            )
        elif concrete_active is False:
            # A statically inactive node must not invoke the emitter at all.
            patch_map, next_key = (
                _neutral_patch_map(
                    visible_state,
                    node,
                    bundle=bundle,
                ),
                cur_key,
            )
        else:
            # Under scan/JIT ``active`` is a tracer.  Passing state and key as
            # operands keeps the emitter tracer-safe while ``lax.cond``
            # selects only one numerical branch.  Both branches return the
            # same patch structure and preserve the inactive PRNG carry.
            def _active_branch(operands: tuple[Any, jax.Array]):
                branch_state, branch_key = operands
                branch_mask = None
                if node.selector is not None:
                    mask, mask_scope = _evaluate_selector(
                        node.selector,
                        branch_state,
                        selector_field_registry=bundle.selector_field_registry,
                    )
                    if mask_scope in {SlotScope.PER_AGENT, SlotScope.PER_FIRM}:
                        branch_mask = mask
                return _emit_node_patches(
                    branch_state,
                    branch_key,
                    node,
                    target_mask=branch_mask,
                )

            def _inactive_branch(operands: tuple[Any, jax.Array]):
                branch_state, branch_key = operands
                return _neutral_patch_map(
                    branch_state, node, bundle=bundle, template=patch_template
                ), branch_key

            # Shape evaluation traces the real pure producer using the actual
            # operand structure. It does not execute callbacks, sample random
            # values, or substitute a fabricated future state. Receiver dtype
            # alone cannot describe e.g. integer count patches or empty output.
            patch_template, _ = jax.eval_shape(_active_branch, (visible_state, cur_key))

            def _conditional(operands, condition):
                return jax.lax.cond(condition, _active_branch, _inactive_branch, operands)

            # cond can join weak scalar branch leaves into a strong result.
            # Check the merged contract of that actual conditional output,
            # rather than assuming active-branch metadata survives the join.
            conditional_template, _ = jax.eval_shape(_conditional, (visible_state, cur_key), active)

            def _merged_contract(branch_state, patches):
                records = _patch_map_to_pending_records(
                    patches, node=node, active=jnp.asarray(True)
                )
                return _merge_patch_records_into_state(
                    branch_state, _group_pending_patch_records(records), bundle=bundle
                )

            receiver_template = jax.eval_shape(lambda value: value, visible_state)
            merged_template = jax.eval_shape(_merged_contract, visible_state, conditional_template)
            before_leaves = jax.tree.leaves(receiver_template)
            after_leaves = jax.tree.leaves(merged_template)
            if jax.tree.structure(receiver_template) != jax.tree.structure(merged_template) or any(
                before.shape != after.shape or before.dtype != after.dtype
                for before, after in zip(before_leaves, after_leaves, strict=True)
            ):
                raise ValueError(
                    f"Conditional mechanism '{node.mechanism_type}' changes receiving-state "
                    "shape or dtype; supply a compatible state profile"
                )

            patch_map, next_key = _conditional((visible_state, cur_key), active)
        cur_key = next_key
        pending_records = pending_records + _patch_map_to_pending_records(
            patch_map,
            node=node,
            active=active,
        )
        executed_mutating_nodes = (*executed_mutating_nodes, node.node_id)

    visible_state, _ = _flush_pending_records(
        visible_state,
        pending_records,
        bundle=bundle,
    )
    return visible_state, cur_key


def apply_nodes_batch(
    states: GlobalState,
    row_times: jax.Array,
    row_keys: jax.Array,
    *,
    bundle: StaticBundle,
) -> tuple[GlobalState, jax.Array]:
    """Apply one scalar executor step to ordered rows using ``jax.lax.map``.

    ``row_times[i]`` is that row's scalar schedule step (not a scan start), and
    ``row_keys[i]`` is the complete PRNG key for the same row. Callers wanting
    independent deterministic streams should pass ``jax.random.split`` output
    explicitly. Row order is semantic: states, times, and keys are aligned
    positionally and outputs retain that order.

    Raises:
        ValueError: If inputs are empty or their leading row dimensions/key
            shapes disagree.
    """
    times = jnp.asarray(row_times)
    keys = jnp.asarray(row_keys)
    if times.ndim != 1:
        raise ValueError("row_times must have shape (rows,)")
    rows = int(times.shape[0])
    if rows == 0:
        raise ValueError("apply_nodes_batch does not support empty inputs")
    if keys.shape != (rows, 2):
        raise ValueError(f"row_keys must have shape ({rows}, 2)")
    for leaf in jax.tree_util.tree_leaves(states):
        if getattr(leaf, "ndim", 0) == 0 or int(leaf.shape[0]) != rows:
            raise ValueError("every batched state leaf must have the same leading row count")

    def _apply(row: tuple[GlobalState, jax.Array, jax.Array]):
        state, time, key = row
        return apply_nodes(state, key, bundle=bundle, t=time)

    return jax.lax.map(_apply, (states, times, keys))


def _patch_map_to_pending_records(
    patch_map: dict[str, Any],
    *,
    node: PreparedNode,
    active: jax.Array,
) -> tuple[PendingPatchRecord, ...]:
    records: list[PendingPatchRecord] = []
    for slot_id, patches in patch_map.items():
        patch_list = patches if isinstance(patches, list) else [patches]
        for patch in patch_list:
            record = dict(patch)
            record["priority"] = node.priority
            record["rank"] = float(node.rank)
            record["active"] = active
            records.append((slot_id, record))
    return tuple(records)


def _flush_pending_records(
    state: GlobalState,
    pending_records: tuple[PendingPatchRecord, ...],
    *,
    bundle: StaticBundle,
) -> tuple[GlobalState, tuple[PendingPatchRecord, ...]]:
    if not pending_records:
        return state, ()
    return (
        _merge_patch_records_into_state(
            state,
            _group_pending_patch_records(pending_records),
            bundle=bundle,
        ),
        (),
    )


def _group_pending_patch_records(
    pending_records: tuple[PendingPatchRecord, ...],
) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for slot_id, record in pending_records:
        grouped.setdefault(slot_id, []).append(record)
    return grouped


def _merge_patch_records_into_state(
    state: GlobalState,
    patch_records: dict[str, list[dict[str, Any]]],
    *,
    bundle: StaticBundle,
) -> GlobalState:
    engine = JAXMergeEngine(bundle.slot_registry, bundle.merge_registry)
    next_state = state
    for slot_id, records in sorted(patch_records.items()):
        slot_spec = bundle.slot_registry.slots.get(slot_id)
        if slot_spec is None or not slot_spec.state_path:
            raise ValueError(f"Slot '{slot_id}' missing state_path for execution")
        rule = bundle.merge_registry.rules.get(slot_spec.merge_rule.rule_id)
        if rule is None:
            raise ValueError(f"Unknown merge rule '{slot_spec.merge_rule.rule_id}' for '{slot_id}'")
        if slot_spec.merge_override is not None:
            override = slot_spec.merge_override
            updates = {}
            if override.conflict_resolution is not None:
                updates["conflict_resolution"] = override.conflict_resolution
            if override.default_priority is not None:
                updates["default_priority"] = override.default_priority
            if updates:
                rule = rule.model_copy(update=updates)

        base_value = _get_state_path(next_state, slot_spec.state_path)
        if rule.kind == MergeRuleKind.SUM:
            deltas = []
            masks = []
            for record in records:
                delta = record.get("delta")
                if delta is None and "new_value" in record and "base_value" in record:
                    delta = record["new_value"] - record["base_value"]
                if delta is None:
                    raise ValueError(f"Missing delta for sum merge on slot '{slot_id}'")
                deltas.append(delta)
                masks.append(record["active"])
            new_value = engine.merge_sum_jax(base_value, deltas, masks)
        elif rule.kind == MergeRuleKind.OVERRIDE:
            values = []
            ranks = []
            masks = []
            for record in records:
                value = record.get("value", record.get("new_value"))
                if value is None:
                    raise ValueError(f"Missing value for override merge on slot '{slot_id}'")
                values.append(value)
                ranks.append(jnp.array(record["rank"]))
                masks.append(record["active"])
            new_value = engine.merge_override_jax(base_value, values, ranks, masks)
        elif rule.kind == MergeRuleKind.PRIORITY:
            values = []
            priorities = []
            ranks = []
            masks = []
            for record in records:
                value = record.get("value", record.get("new_value"))
                if value is None:
                    raise ValueError(f"Missing value for priority merge on slot '{slot_id}'")
                priority = record.get("priority")
                if priority is None:
                    if rule.default_priority is None:
                        raise ValueError(
                            f"Merge rule 'priority' requires priority for slot '{slot_id}'"
                        )
                    priority = rule.default_priority
                values.append(value)
                priorities.append(jnp.array(float(priority)))
                ranks.append(jnp.array(record["rank"]))
                masks.append(record["active"])
            new_value = engine.merge_priority_jax(base_value, values, priorities, ranks, masks)
        elif rule.kind == MergeRuleKind.ERROR:
            values = []
            masks = []
            for record in records:
                value = record.get("value", record.get("new_value"))
                if value is None:
                    raise ValueError(f"Missing value for error merge on slot '{slot_id}'")
                values.append(value)
                masks.append(record["active"])
            new_value = engine.merge_error_jax(base_value, values, masks, slot_id)
        else:
            raise ValueError(f"Unsupported merge rule '{rule.kind}' for '{slot_id}'")
        next_state = _set_state_path(next_state, slot_spec.state_path, new_value)
    return next_state


def _incoming_dependencies(program_graph: ProgramGraph) -> dict[str, tuple[str, ...]]:
    incoming: dict[str, list[str]] = {}
    for edge in program_graph.edges:
        incoming.setdefault(edge.dst, []).append(edge.src)
    return {node_id: tuple(sorted(srcs)) for node_id, srcs in incoming.items()}


def _depends_on_executed_mutation(
    node_id: str,
    *,
    incoming_dependencies: dict[str, tuple[str, ...]],
    executed_mutating_nodes: Collection[str],
) -> bool:
    return any(
        dependency in executed_mutating_nodes
        for dependency in incoming_dependencies.get(node_id, ())
    )


def run_pure_scan(
    initial_state: GlobalState,
    *,
    steps: int,
    root_key: jax.Array,
    bundle: StaticBundle,
    metric_paths: Sequence[str] | None = None,
    controls_seq: jnp.ndarray | None = None,
) -> tuple[GlobalState, dict[str, Any]]:
    """Run a pure multi-step simulation scan and collect requested trace tensors.

    Args:
        initial_state: Synthetic runtime state used as the scan carry.
        steps: Number of simulation steps to replay.
        root_key: Root PRNG key; node keys are derived deterministically per
            step.
        bundle: Prepared static execution bundle returned by `compile_program()`.
        metric_paths: Optional state paths to record after each step.
        controls_seq: Optional control sequence that only sets the scan length;
            current node dynamics still read schedules/selectors from `bundle`.

    Returns:
        `(final_state, traces)` where `traces[path]` is a time-indexed PyTree
        leaf for each requested metric path.

    Raises:
        ValueError: Propagates selector, merge-rule, and patch-shape failures
            raised by `apply_nodes()`.

    Example:
        ```python
        bundle = compile_program(program_graph, exec_plan, ...)
        final_state, traces = run_pure_scan(
            initial_state,
            steps=12,
            root_key=jax.random.PRNGKey(0),
            bundle=bundle,
            metric_paths=["agents.income", "government_balance"],
        )
        ```
    """
    metric_paths = tuple(metric_paths or ())
    seq = controls_seq if controls_seq is not None else jnp.arange(steps)

    def _body(carry, _):
        state, key, t = carry
        next_state, next_key = apply_nodes(state, key, bundle=bundle, t=t)
        metrics = {path: _get_state_path(next_state, path) for path in metric_paths}
        return (next_state, next_key, t + 1), metrics

    (final_state, _, _), traces = jax.lax.scan(
        _body,
        (initial_state, root_key, jnp.array(0, dtype=jnp.int32)),
        seq,
    )
    return final_state, traces
