"""Selector evaluation, constraint checking, and patch-op application."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import jax.numpy as jnp
import numpy as np

from polisyos.core.artifacts.protocol import ArtifactStore
from polisyos.core.contracts.foundry import LoweredConstraint, PatchOp
from polisyos.foundry.execute._internal.models import get_state_path, load_tensor, set_state_path
from polisyos.foundry.methods.exceptions import SelectorCoercionError, SelectorEvaluationError
from polisyos.ir.governance.selector_expr import (
    SelectorAll,
    SelectorAny,
    SelectorExpr,
    SelectorNot,
    SelectorPredicate,
)
from polisyos.ir.kernel import (
    ConstraintRegistry,
    MergeRuleKind,
    MergeRuleRegistry,
    SelectorFieldRegistry,
    SlotRegistry,
    SlotScope,
)
from polisyos.ir.kernel.values import CountValue, DurationValue, MoneyValue, RateValue
from polisyos.ir.model_layer.types import SelectorOperator

if TYPE_CHECKING:
    from polisyos.foundry.execute.patch_vm import ModelStatePatchContext

__all__ = [
    "apply_op",
    "apply_operator",
    "apply_ops_for_slot",
    "apply_ops_to_state",
    "check_constraints",
    "coerce_number",
    "coerce_selector_scalar",
    "evaluate_selector",
    "selector_field_values",
    "validate_ops_compatibility",
]


# ---------------------------------------------------------------------------
# Selector helpers
# ---------------------------------------------------------------------------


def coerce_selector_scalar(value: Any) -> Any:
    """Convert selector literal values into comparable scalar types."""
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


def _require_numeric_selector_value(
    value: Any,
    *,
    operator: SelectorOperator,
    field_id: str | None,
) -> int | float:
    if isinstance(value, bool):
        raise SelectorCoercionError(
            field_id,
            "boolean value is not valid for numeric comparison",
            operator=operator.value,
            value=value,
        )
    if isinstance(value, (int, float)):
        # A Python float would promote the whole int32 column to float32.
        # Adjacent identifiers above 2**24 must remain distinct.
        return value
    raise SelectorCoercionError(
        field_id,
        "value is not numeric for ordered comparison",
        operator=operator.value,
        value=value,
    )


def selector_field_values(
    state: Any,
    field_id: str,
    *,
    selector_field_registry: SelectorFieldRegistry | None,
) -> tuple[jnp.ndarray, SlotScope]:
    """Resolve selector field values from state and return their slot scope."""
    if field_id in {"id", "agent_id"}:
        n_agents = getattr(state.agents, "size", None)
        if n_agents is None:
            n_agents = int(state.agents.income.shape[0])
        return jnp.arange(int(n_agents)), SlotScope.PER_AGENT
    if selector_field_registry is None:
        raise SelectorEvaluationError(field_id, "requires selector field registry")
    spec = selector_field_registry.fields.get(field_id)
    if spec is None:
        raise SelectorEvaluationError(field_id, "unknown selector field")
    if spec.state_path is None:
        raise SelectorEvaluationError(field_id, "missing state_path")
    return get_state_path(state, spec.state_path), spec.scope


def _integer_selector(
    values: jnp.ndarray, operator: SelectorOperator, value: Any, field_id: str | None
) -> jnp.ndarray:
    """Compare discrete states without converting the column or literals to floats."""
    limits = jnp.iinfo(values.dtype)

    def number(item: Any) -> Decimal:
        result = coerce_number(item)
        if result is None or not result.is_finite():
            raise SelectorCoercionError(
                field_id,
                "expected a finite numeric literal, not a boolean or label",
                operator=operator.value,
                value=item,
            )
        return result

    def member(item: Decimal) -> bool:
        return limits.min <= item <= limits.max and item == item.to_integral_value()

    def bound(item: Any, *, lower: bool, strict: bool = False) -> jnp.ndarray:
        cutoff = number(item)
        # Reduce a fractional cutoff to an inclusive bound on this integer lattice.
        # Keep huge out-of-range decimals away from int() and array construction.
        if cutoff < limits.min or cutoff > limits.max:
            return jnp.full_like(values, (cutoff < limits.min) == lower, dtype=bool)
        rounding = ROUND_CEILING if lower != strict else ROUND_FLOOR
        target = int(cutoff.to_integral_value(rounding=rounding))
        if strict:
            target += 1 if lower else -1
        if not limits.min <= target <= limits.max:
            return jnp.zeros_like(values, dtype=bool)
        limit = jnp.asarray(target, dtype=values.dtype)
        return values >= limit if lower else values <= limit

    if isinstance(value, list):
        if operator in {SelectorOperator.IN, SelectorOperator.NOT_IN, SelectorOperator.CONTAINS}:
            members = [int(x) for x in map(number, value) if member(x)]
            mask = jnp.isin(values, jnp.asarray(members, dtype=values.dtype))
            return ~mask if operator == SelectorOperator.NOT_IN else mask
        if operator == SelectorOperator.BETWEEN and len(value) == 2:
            return bound(value[0], lower=True) & bound(value[1], lower=False)
    elif operator in {SelectorOperator.EQUALS, SelectorOperator.NOT_EQUALS}:
        exact = number(value)
        mask = (
            values == jnp.asarray(int(exact), dtype=values.dtype)
            if member(exact)
            else jnp.zeros_like(values, dtype=bool)
        )
        return ~mask if operator == SelectorOperator.NOT_EQUALS else mask
    elif operator in {SelectorOperator.GREATER_EQUAL, SelectorOperator.GREATER_THAN}:
        return bound(value, lower=True, strict=operator == SelectorOperator.GREATER_THAN)
    elif operator in {SelectorOperator.LESS_EQUAL, SelectorOperator.LESS_THAN}:
        return bound(value, lower=False, strict=operator == SelectorOperator.LESS_THAN)
    raise SelectorCoercionError(
        field_id, "invalid integer selector operand", operator=operator.value, value=value
    )


def apply_operator(
    values: jnp.ndarray,
    operator: SelectorOperator,
    value: Any,
    *,
    field_id: str | None = None,
) -> jnp.ndarray:
    """Evaluate one selector operator against an array of resolved values."""
    if jnp.issubdtype(values.dtype, jnp.integer):
        return _integer_selector(values, operator, value, field_id)
    if isinstance(value, list):
        coerced = [coerce_selector_scalar(item) for item in value]
    else:
        coerced = coerce_selector_scalar(value)
    if isinstance(coerced, list):
        arr = jnp.asarray(coerced)
        if operator == SelectorOperator.IN:
            return jnp.isin(values, arr)
        if operator == SelectorOperator.NOT_IN:
            return ~jnp.isin(values, arr)
        if operator == SelectorOperator.BETWEEN and len(coerced) == 2:
            lower = _require_numeric_selector_value(
                coerced[0], operator=operator, field_id=field_id
            )
            upper = _require_numeric_selector_value(
                coerced[1], operator=operator, field_id=field_id
            )
            return (values >= lower) & (values <= upper)
        if operator == SelectorOperator.BETWEEN:
            raise SelectorCoercionError(
                field_id,
                "BETWEEN expects exactly two values",
                operator=operator.value,
                value=value,
            )
    if operator == SelectorOperator.EQUALS:
        return jnp.equal(values, jnp.asarray(coerced))
    if operator == SelectorOperator.NOT_EQUALS:
        return jnp.not_equal(values, jnp.asarray(coerced))
    if operator == SelectorOperator.GREATER_THAN:
        return values > _require_numeric_selector_value(
            coerced, operator=operator, field_id=field_id
        )
    if operator == SelectorOperator.LESS_THAN:
        return values < _require_numeric_selector_value(
            coerced, operator=operator, field_id=field_id
        )
    if operator == SelectorOperator.GREATER_EQUAL:
        return values >= _require_numeric_selector_value(
            coerced, operator=operator, field_id=field_id
        )
    if operator == SelectorOperator.LESS_EQUAL:
        return values <= _require_numeric_selector_value(
            coerced, operator=operator, field_id=field_id
        )
    if operator == SelectorOperator.CONTAINS:
        if isinstance(coerced, list):
            return jnp.isin(values, jnp.asarray(coerced))
        raise SelectorCoercionError(
            field_id,
            "CONTAINS expects a list value",
            operator=operator.value,
            value=value,
        )
    raise SelectorEvaluationError(
        field_id,
        "unsupported selector operator/value",
        operator=operator.value,
        value=value,
    )


def evaluate_selector(
    node: SelectorExpr,
    state: Any,
    *,
    selector_field_registry: SelectorFieldRegistry | None,
) -> tuple[jnp.ndarray, SlotScope]:
    """Evaluate a selector expression tree into a boolean mask and scope."""
    if isinstance(node, SelectorPredicate):
        values, scope = selector_field_values(
            state, node.field, selector_field_registry=selector_field_registry
        )
        if isinstance(node.value, str) and node.value.strip().lower() in {"all", "any"}:
            if node.field not in {"id", "agent_id"} or node.operator != SelectorOperator.EQUALS:
                raise SelectorEvaluationError(
                    node.field, "universal selector requires identifier equality"
                )
            return jnp.ones_like(values, dtype=bool), scope
        return apply_operator(values, node.operator, node.value, field_id=node.field), scope
    if isinstance(node, SelectorNot):
        mask, scope = evaluate_selector(
            node.clause, state, selector_field_registry=selector_field_registry
        )
        return ~mask, scope
    if isinstance(node, (SelectorAll, SelectorAny)):
        masks = []
        scopes: set[SlotScope] = set()
        clauses = node.clauses if isinstance(node, (SelectorAll, SelectorAny)) else []
        for clause in clauses:
            mask, scope = evaluate_selector(
                clause, state, selector_field_registry=selector_field_registry
            )
            masks.append(mask)
            scopes.add(scope)
        if not masks:
            raise SelectorEvaluationError(None, "selector has no clauses")
        if len(scopes) != 1:
            raise SelectorEvaluationError(None, "selector mixes scopes; cannot evaluate")
        scope = scopes.pop()
        if isinstance(node, SelectorAll):
            combined = masks[0]
            for mask in masks[1:]:
                combined = combined & mask
            return combined, scope
        combined = masks[0]
        for mask in masks[1:]:
            combined = combined | mask
        return combined, scope
    raise SelectorEvaluationError(None, "invalid selector expression")


# ---------------------------------------------------------------------------
# Constraint checking
# ---------------------------------------------------------------------------


def coerce_number(value: Any) -> Decimal | None:
    """Convert numeric IR value wrappers and literals into Decimal values."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value)
        except InvalidOperation:
            return None
    if isinstance(value, MoneyValue):
        return value.amount
    if isinstance(value, RateValue):
        return value.as_ratio()
    if isinstance(value, CountValue):
        return Decimal(value.value)
    if isinstance(value, DurationValue):
        return Decimal(value.value)
    return None


def check_constraints(
    constraint_ids: list[Any],
    *,
    constraint_registry: ConstraintRegistry,
    constraint_values: dict[str, Any],
    slot_registry: SlotRegistry,
    state: Any,
    events: list[dict[str, Any]] | None = None,
) -> Any:
    """Lower policy constraint ids and fail closed on hard constraint violations."""
    from polisyos.foundry.validation.constraints_engine import (
        check_constraints as evaluate_lowered_constraints,
    )

    lowered_constraints: list[LoweredConstraint] = []
    for constraint_id in constraint_ids:
        if not isinstance(constraint_id, str):
            continue
        spec = constraint_registry.constraints.get(constraint_id)
        if spec is None or spec.slot_id is None or spec.operator is None:
            continue
        value = constraint_values.get(constraint_id)
        if value is None:
            raise ValueError(f"Constraint '{constraint_id}' missing value in policy")
        numeric = coerce_number(value)
        if numeric is None:
            raise ValueError(f"Constraint '{constraint_id}' has non-numeric value")
        lowered_constraints.append(
            LoweredConstraint(
                constraint_id=constraint_id,
                severity="hard",
                slot_id=spec.slot_id,
                operator=spec.operator,
                expected=str(numeric),
                unit_id=spec.unit_id,
            )
        )

    report = evaluate_lowered_constraints(
        constraints=lowered_constraints,
        slot_registry=slot_registry,
        state=state,
    )
    if events is not None:
        for verdict in report.violations:
            events.extend(verdict.events)
    if report.hard_fail:
        failed = next((item for item in report.violations if item.violated), None)
        if failed is not None:
            raise ValueError(
                f"Constraint '{failed.constraint_id}' violated: "
                f"{failed.actual} vs {failed.operator} {failed.expected}"
            )
        raise ValueError("Hard constraint violated")
    return report


# ---------------------------------------------------------------------------
# Patch-op validation and application
# ---------------------------------------------------------------------------


def validate_ops_compatibility(
    slot_id: str, rule_kind: MergeRuleKind, ops: Iterable[PatchOp]
) -> None:
    """Validate ops compatibility."""
    for op in ops:
        if op.op == "add" and rule_kind != MergeRuleKind.SUM:
            raise ValueError(f"Patch op 'add' incompatible with merge rule for '{slot_id}'")
        if op.op == "set" and rule_kind == MergeRuleKind.SUM:
            raise ValueError(f"Patch op 'set' incompatible with merge rule for '{slot_id}'")


def apply_ops_for_slot(store: ArtifactStore, base_value: Any, ops: Iterable[PatchOp]) -> Any:
    """Apply compatible patch operations for a single state slot."""
    ops_list = list(ops)
    if not ops_list:
        return base_value
    if len(ops_list) == 1:
        return apply_op(store, base_value, ops_list[0])
    if all(op.op == "add" for op in ops_list):
        total = None
        for op in ops_list:
            if op.value_ref is None:
                raise ValueError(f"Patch op 'add' missing value_ref for slot '{op.slot_id}'")
            value = jnp.asarray(load_tensor(store, op.value_ref))
            if op.mask_ref is not None:
                mask = jnp.asarray(load_tensor(store, op.mask_ref)).astype(bool)
                value = jnp.where(mask, value, jnp.asarray(0))
            total = value if total is None else total + value
        return base_value + (total if total is not None else jnp.asarray(0))
    raise ValueError("Multiple patch ops for a slot are not supported")


def apply_op(store: ArtifactStore, base_value: Any, op: PatchOp) -> Any:
    """Apply one CAS-backed patch operation to a slot value."""
    if op.value_ref is None:
        raise ValueError(f"Patch op '{op.op}' missing value_ref for slot '{op.slot_id}'")
    value = jnp.asarray(load_tensor(store, op.value_ref))
    if op.mask_ref is not None:
        mask = jnp.asarray(load_tensor(store, op.mask_ref)).astype(bool)
        if op.op == "add":
            value = jnp.where(mask, value, jnp.asarray(0))
        elif op.op == "set":
            return jnp.where(mask, value, base_value)
    if op.op == "add":
        return base_value + value
    if op.op == "set":
        return value
    raise ValueError(f"Unsupported patch op '{op.op}'")


def apply_ops_to_state(
    store: ArtifactStore,
    *,
    base_state: Any,
    ops: Iterable[PatchOp],
    slot_registry: SlotRegistry,
    merge_registry: MergeRuleRegistry,
    model_state_context: ModelStatePatchContext | None = None,
) -> Any:
    """Group patch operations by slot and apply them to a base state."""
    from polisyos.foundry.execute.patch_vm import _validate_model_state_patch_context

    _validate_model_state_patch_context(
        model_state_context,
        slot_registry=slot_registry,
        merge_registry=merge_registry,
        base_state=base_state,
        store=store,
    )
    ops_by_slot: dict[str, list[PatchOp]] = {}
    for op in ops:
        ops_by_slot.setdefault(op.slot_id, []).append(op)
    state = base_state
    for slot_id, slot_ops in sorted(ops_by_slot.items()):
        slot_spec = slot_registry.slots.get(slot_id)
        if (
            slot_spec is None
            or slot_spec.state_path == ""
            or (slot_spec.state_path is None and model_state_context is None)
        ):
            raise ValueError(f"Slot '{slot_id}' missing state_path for execution")
        rule = merge_registry.rules.get(slot_spec.merge_rule.rule_id)
        if rule is None:
            raise ValueError(f"Unknown merge rule '{slot_spec.merge_rule.rule_id}' for '{slot_id}'")
        validate_ops_compatibility(slot_id, rule.kind, slot_ops)
        current_context = (
            model_state_context._with_state_after_validation(state)
            if model_state_context is not None and slot_spec.state_path is None
            else None
        )
        if current_context is not None and current_context.is_agent_boolean_slot(slot_id):
            base_values, present = current_context.read_agent_boolean_slot(slot_id)
            selected = np.zeros((current_context.agent_row_count,), dtype=np.bool_)
            for op in slot_ops:
                if op.op != "set" or op.mask_ref is None or op.mask_scope != "per_agent":
                    raise ValueError("model_agent_boolean_state_patch_masked_set_required")
                mask = np.asarray(load_tensor(store, op.mask_ref))
                if mask.shape != selected.shape or mask.dtype != np.dtype(np.bool_):
                    raise ValueError("model_agent_boolean_state_patch_mask_invalid")
                if bool(np.any(mask & ~np.asarray(state.agents.active, dtype=np.bool_))):
                    raise ValueError("model_agent_boolean_state_inactive_row_selected")
                selected |= mask
            merged = np.asarray(apply_ops_for_slot(store, base_values, slot_ops))
            if merged.shape != selected.shape or merged.dtype != np.dtype(np.bool_):
                raise ValueError("model_agent_boolean_state_patch_values_invalid")
            state = current_context.write_agent_boolean_slot(
                slot_id,
                values=merged,
                present=np.asarray(present | selected, dtype=np.bool_),
            )
        else:
            base_value = (
                current_context.read_slot(slot_id)
                if current_context is not None
                else get_state_path(state, slot_spec.state_path)
            )
            merged = apply_ops_for_slot(store, base_value, slot_ops)
            state = (
                current_context.write_slot(slot_id, merged)
                if current_context is not None
                else set_state_path(state, slot_spec.state_path, merged)
            )
    return state
