"""Feasibility probes for pre-simulation critic checks."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from io import BytesIO
from types import SimpleNamespace
from typing import Any, Literal, Protocol, runtime_checkable

import numpy as np

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.fabric import DataSnapshot
from polisyos.core.contracts.foundry import StateSnapshot
from polisyos.ir.governance.selector_expr import (
    SelectorAll,
    SelectorAny,
    SelectorExpr,
    SelectorNot,
    SelectorPredicate,
)
from polisyos.ir.kernel import SelectorFieldRegistry
from polisyos.ir.kernel.values import MoneyValue
from polisyos.ir.model_layer.types import SelectorOperator

ProbeMeasurementStatus = Literal["measured", "unknown"]


@dataclass(frozen=True, slots=True)
class PopulationQueryResult:
    """Result of evaluating a selector against a concrete population snapshot."""

    matching_count: int
    total_count: int
    match_ratio: float
    snapshot_ref: str
    query_description: str
    confidence: float = 1.0
    status: ProbeMeasurementStatus = "measured"


@dataclass(frozen=True, slots=True)
class BudgetImpactResult:
    """Estimated budget impact for selector-targeted per-agent payout."""

    estimated_total_cost: float | None
    matching_count: int
    total_count: int
    budget_limit: float | None
    feasible: bool | None
    snapshot_ref: str
    query_description: str
    confidence: float = 1.0
    status: ProbeMeasurementStatus = "measured"
    currency: str | None = None
    nominal_year: int | None = None


@dataclass(frozen=True, slots=True)
class _BudgetMoneyInputs:
    """Comparable money input values or a fail-closed explanation."""

    amount_per_agent: float | None
    budget_limit: float | None
    currency: str | None
    nominal_year: int | None
    failure_reason: str | None = None


def _finite_nonnegative_number(value: object) -> float | None:
    """Return a finite non-negative numeric input, rejecting booleans and coercion failures."""
    if isinstance(value, bool):
        return None
    try:
        normalized = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return normalized if math.isfinite(normalized) and normalized >= 0.0 else None


def _normalize_budget_money_inputs(
    amount_per_agent: object,
    budget_limit: object | None,
) -> _BudgetMoneyInputs:
    """Resolve typed, finite, dimension-matched amounts for budget arithmetic."""
    if not isinstance(amount_per_agent, MoneyValue):
        return _BudgetMoneyInputs(None, None, None, None, "per-agent amount is not typed money")

    currency = amount_per_agent.currency
    nominal_year = amount_per_agent.nominal_year
    amount = _finite_nonnegative_number(amount_per_agent.amount)
    if amount is None:
        return _BudgetMoneyInputs(
            None,
            None,
            currency,
            nominal_year,
            "per-agent amount is negative or non-finite",
        )
    if nominal_year is None:
        return _BudgetMoneyInputs(
            None,
            None,
            currency,
            nominal_year,
            "per-agent amount has no nominal year",
        )
    if budget_limit is None:
        return _BudgetMoneyInputs(amount, None, currency, nominal_year)
    if not isinstance(budget_limit, MoneyValue):
        return _BudgetMoneyInputs(
            None,
            None,
            currency,
            nominal_year,
            "budget limit is not typed money",
        )
    if budget_limit.currency != currency:
        return _BudgetMoneyInputs(
            None,
            None,
            currency,
            nominal_year,
            "amount and budget limit use different currencies",
        )
    if budget_limit.nominal_year is None or budget_limit.nominal_year != nominal_year:
        return _BudgetMoneyInputs(
            None,
            None,
            currency,
            nominal_year,
            "amount and budget limit do not share an explicit nominal year",
        )
    normalized_limit = _finite_nonnegative_number(budget_limit.amount)
    if normalized_limit is None:
        return _BudgetMoneyInputs(
            None,
            None,
            currency,
            nominal_year,
            "budget limit is negative or non-finite",
        )
    return _BudgetMoneyInputs(amount, normalized_limit, currency, nominal_year)


def _unknown_budget_impact(
    *,
    data_snapshot_ref: str,
    reason: str,
    matching_count: int = -1,
    total_count: int = -1,
    budget_limit: float | None = None,
    currency: str | None = None,
    nominal_year: int | None = None,
) -> BudgetImpactResult:
    """Represent an unmeasured budget result without converting uncertainty to zero."""
    return BudgetImpactResult(
        estimated_total_cost=None,
        matching_count=matching_count,
        total_count=total_count,
        budget_limit=budget_limit,
        feasible=None,
        snapshot_ref=data_snapshot_ref,
        query_description=f"budget impact unknown: {reason}",
        confidence=0.0,
        status="unknown",
        currency=currency,
        nominal_year=nominal_year,
    )


@runtime_checkable
class FeasibilityProbe(Protocol):
    """Minimal read-only contract for feasibility checks."""

    async def count_matching_agents(
        self,
        *,
        selector_expr: SelectorExpr,
        data_snapshot_ref: str,
    ) -> PopulationQueryResult: ...

    async def check_attribute_exists(
        self,
        *,
        attribute_name: str,
        data_snapshot_ref: str,
    ) -> bool | None: ...

    async def estimate_budget_impact(
        self,
        *,
        selector_expr: SelectorExpr,
        amount_per_agent: MoneyValue,
        data_snapshot_ref: str,
        budget_limit: MoneyValue | None,
    ) -> BudgetImpactResult: ...


class NullFeasibilityProbe:
    """Fallback implementation when snapshot access is unavailable."""

    async def count_matching_agents(
        self,
        *,
        selector_expr: SelectorExpr,
        data_snapshot_ref: str,
    ) -> PopulationQueryResult:
        del selector_expr
        return PopulationQueryResult(
            matching_count=-1,
            total_count=-1,
            match_ratio=-1.0,
            snapshot_ref=data_snapshot_ref,
            query_description="Feasibility probe unavailable",
            confidence=0.0,
            status="unknown",
        )

    async def check_attribute_exists(
        self,
        *,
        attribute_name: str,
        data_snapshot_ref: str,
    ) -> bool | None:
        del attribute_name, data_snapshot_ref
        return None

    async def estimate_budget_impact(
        self,
        *,
        selector_expr: SelectorExpr,
        amount_per_agent: MoneyValue,
        data_snapshot_ref: str,
        budget_limit: MoneyValue | None,
    ) -> BudgetImpactResult:
        del selector_expr
        return BudgetImpactResult(
            estimated_total_cost=None,
            matching_count=-1,
            total_count=-1,
            budget_limit=(
                None
                if not isinstance(budget_limit, MoneyValue)
                else _finite_nonnegative_number(budget_limit.amount)
            ),
            feasible=None,
            snapshot_ref=data_snapshot_ref,
            query_description="Feasibility probe unavailable",
            confidence=0.0,
            status="unknown",
            currency=(
                amount_per_agent.currency if isinstance(amount_per_agent, MoneyValue) else None
            ),
            nominal_year=(
                amount_per_agent.nominal_year if isinstance(amount_per_agent, MoneyValue) else None
            ),
        )


class StateSnapshotFeasibilityProbe:
    """Feasibility probe that evaluates selectors directly on Foundry state snapshots."""

    def __init__(
        self,
        cas: FileSystemCAS,
        *,
        selector_field_registry: SelectorFieldRegistry | None = None,
    ) -> None:
        self._cas = cas
        self._selector_field_registry = selector_field_registry

    async def count_matching_agents(
        self,
        *,
        selector_expr: SelectorExpr,
        data_snapshot_ref: str,
    ) -> PopulationQueryResult:
        try:
            state = self._load_state_for_snapshot(data_snapshot_ref)
            mask = self._evaluate_selector(selector_expr, state)
            active = self._active_mask(state, mask.shape[0])
            total = int(np.sum(active))
            matching = int(np.sum(mask & active))
            ratio = float(matching / total) if total > 0 else 0.0
            return PopulationQueryResult(
                matching_count=matching,
                total_count=total,
                match_ratio=ratio,
                snapshot_ref=data_snapshot_ref,
                query_description=f"selector matched {matching}/{total} agents",
            )
        except Exception as exc:
            return PopulationQueryResult(
                matching_count=-1,
                total_count=-1,
                match_ratio=-1.0,
                snapshot_ref=data_snapshot_ref,
                query_description=f"selector evaluation failed: {exc}",
                confidence=0.0,
                status="unknown",
            )

    async def check_attribute_exists(
        self,
        *,
        attribute_name: str,
        data_snapshot_ref: str,
    ) -> bool | None:
        try:
            state = self._load_state_for_snapshot(data_snapshot_ref)
        except Exception:
            return None

        try:
            _ = self._field_values(state, attribute_name)
        except (AttributeError, KeyError, TypeError, ValueError):
            return False
        except Exception:
            return None
        else:
            return True

    async def estimate_budget_impact(
        self,
        *,
        selector_expr: SelectorExpr,
        amount_per_agent: MoneyValue,
        data_snapshot_ref: str,
        budget_limit: MoneyValue | None,
    ) -> BudgetImpactResult:
        money_inputs = _normalize_budget_money_inputs(amount_per_agent, budget_limit)
        if money_inputs.failure_reason is not None or money_inputs.amount_per_agent is None:
            return _unknown_budget_impact(
                data_snapshot_ref=data_snapshot_ref,
                reason=money_inputs.failure_reason or "per-agent amount is not established",
                currency=money_inputs.currency,
                nominal_year=money_inputs.nominal_year,
            )
        amount = money_inputs.amount_per_agent
        normalized_limit = money_inputs.budget_limit

        population = await self.count_matching_agents(
            selector_expr=selector_expr,
            data_snapshot_ref=data_snapshot_ref,
        )

        if (
            population.status == "unknown"
            or population.matching_count < 0
            or population.total_count < population.matching_count
        ):
            return _unknown_budget_impact(
                data_snapshot_ref=data_snapshot_ref,
                reason="population count is unavailable or inconsistent",
                matching_count=population.matching_count,
                total_count=population.total_count,
                budget_limit=normalized_limit,
                currency=money_inputs.currency,
                nominal_year=money_inputs.nominal_year,
            )

        estimated = amount * float(population.matching_count)
        if not math.isfinite(estimated):
            return _unknown_budget_impact(
                data_snapshot_ref=data_snapshot_ref,
                reason="estimated total cost is non-finite",
                matching_count=population.matching_count,
                total_count=population.total_count,
                budget_limit=normalized_limit,
                currency=money_inputs.currency,
                nominal_year=money_inputs.nominal_year,
            )
        feasible = None if normalized_limit is None else estimated <= normalized_limit
        return BudgetImpactResult(
            estimated_total_cost=estimated,
            matching_count=population.matching_count,
            total_count=population.total_count,
            budget_limit=normalized_limit,
            feasible=feasible,
            snapshot_ref=data_snapshot_ref,
            query_description=(
                f"estimated_total_cost={estimated:.4f} for {population.matching_count}"
                f" agents at amount={amount:.4f}"
                + (
                    "; affordability not assessed because no limit was supplied"
                    if feasible is None
                    else ""
                )
            ),
            currency=money_inputs.currency,
            nominal_year=money_inputs.nominal_year,
        )

    def _load_state_for_snapshot(self, data_snapshot_ref: str) -> Any:
        from polisyos.core.artifacts import (
            load_core_json_artifact,
            validate_core_model_json_artifact,
        )

        try:
            from polisyos.foundry.execute import SnapshotStateLayoutError
            from polisyos.foundry.execute.executor import load_state_snapshot
        except ModuleNotFoundError as exc:  # pragma: no cover - optional dependency
            load_state_snapshot = None
            SnapshotStateLayoutError = None
            _ = exc

        data_snapshot_id = ArtifactID.model_validate(data_snapshot_ref)
        snapshot = validate_core_model_json_artifact(
            DataSnapshot,
            self._cas,
            data_snapshot_id,
        )

        state_ref = snapshot.data_ref
        if state_ref.kind != "foundry.state_snapshot":
            raise ValueError(
                "DataSnapshot.data_ref.kind must be 'foundry.state_snapshot', "
                f"got '{state_ref.kind}'"
            )
        if load_state_snapshot is not None:
            try:
                return load_state_snapshot(self._cas, snapshot_ref=state_ref.artifact_id)
            except SnapshotStateLayoutError:
                # Some legacy/agent_sim snapshots have a valid NPZ but are not
                # compatible with strict contracts-state dataclass reconstruction.
                pass
        return self._load_raw_state_snapshot(state_ref.artifact_id)

    def _load_raw_state_snapshot(self, snapshot_artifact_id: str | ArtifactID) -> Any:
        from polisyos.core.artifacts import load_core_json_artifact

        snapshot_payload = load_core_json_artifact(self._cas, snapshot_artifact_id)
        snapshot = StateSnapshot.model_validate(snapshot_payload)
        if snapshot.layout is not None:
            raise ValueError("Method-input StateSnapshot cannot be reconstructed as agent state")
        blob = np.load(BytesIO(self._cas.get_bytes(snapshot.state_ref)))
        flat = {key: np.asarray(blob[key]) for key in blob.files}
        return self._to_namespace(self._nest_state(flat))

    def _evaluate_selector(self, selector_expr: SelectorExpr, state: Any) -> np.ndarray:
        if isinstance(selector_expr, SelectorPredicate):
            values = self._field_values(state, selector_expr.field)
            if isinstance(selector_expr.value, str) and selector_expr.value.strip().lower() in {
                "all",
                "any",
            }:
                return np.ones(values.shape[0], dtype=bool)
            return self._apply_operator(values, selector_expr.operator, selector_expr.value)

        if isinstance(selector_expr, SelectorNot):
            return ~self._evaluate_selector(selector_expr.clause, state)

        if isinstance(selector_expr, SelectorAll):
            masks = [self._evaluate_selector(clause, state) for clause in selector_expr.clauses]
            if not masks:
                return np.ones(self._agent_count(state), dtype=bool)
            mask = masks[0]
            for item in masks[1:]:
                mask = mask & item
            return mask

        if isinstance(selector_expr, SelectorAny):
            masks = [self._evaluate_selector(clause, state) for clause in selector_expr.clauses]
            if not masks:
                return np.ones(self._agent_count(state), dtype=bool)
            mask = masks[0]
            for item in masks[1:]:
                mask = mask | item
            return mask

        raise ValueError(f"Unsupported selector node: {type(selector_expr)}")

    def _field_values(self, state: Any, field_name: str) -> np.ndarray:
        if field_name in {"id", "agent_id"}:
            return np.arange(self._agent_count(state), dtype=np.int64)

        # Direct lookup on state.agents first.
        agents = getattr(state, "agents", None)
        if agents is not None and hasattr(agents, field_name):
            return np.asarray(getattr(agents, field_name))

        # Registry mapping fallback.
        if self._selector_field_registry is not None:
            spec = self._selector_field_registry.fields.get(field_name)
            if spec and spec.state_path:
                return np.asarray(self._state_path(state, spec.state_path))

        # Explicit dotted-path fallback.
        if "." in field_name:
            return np.asarray(self._state_path(state, field_name))

        raise ValueError(f"Selector field '{field_name}' not available")

    def _active_mask(self, state: Any, expected_size: int) -> np.ndarray:
        agents = getattr(state, "agents", None)
        if agents is not None and hasattr(agents, "active"):
            active = np.asarray(agents.active).astype(bool)
            if active.shape[0] == expected_size:
                return active
        return np.ones(expected_size, dtype=bool)

    def _agent_count(self, state: Any) -> int:
        agents = getattr(state, "agents", None)
        if agents is None:
            raise ValueError("State has no 'agents' attribute")
        if hasattr(agents, "size"):
            return int(agents.size)
        # Fallback to wealth length if available.
        if hasattr(agents, "wealth"):
            return int(np.asarray(agents.wealth).shape[0])
        raise ValueError("Unable to infer agent count")

    @staticmethod
    def _state_path(state: Any, path: str) -> Any:
        current = state
        for part in path.split("."):
            if isinstance(current, dict):
                current = current[part]
            else:
                current = getattr(current, part)
        return current

    @staticmethod
    def _nest_state(flat: dict[str, np.ndarray]) -> dict[str, Any]:
        nested: dict[str, Any] = {}
        for key, value in flat.items():
            parts = key.split(".")
            current = nested
            for part in parts[:-1]:
                current = current.setdefault(part, {})
            current[parts[-1]] = value
        return nested

    @classmethod
    def _to_namespace(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return SimpleNamespace(**{k: cls._to_namespace(v) for k, v in value.items()})
        return value

    @staticmethod
    def _coerce_scalar(value: Any) -> Any:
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
                return text
        return value

    def _apply_operator(
        self, values: np.ndarray, operator: SelectorOperator, raw_value: Any
    ) -> np.ndarray:
        value = raw_value
        if isinstance(value, list):
            coerced_list = [self._coerce_scalar(item) for item in value]
            if operator == SelectorOperator.IN:
                return np.isin(values, np.asarray(coerced_list))
            if operator == SelectorOperator.NOT_IN:
                return ~np.isin(values, np.asarray(coerced_list))
            if operator == SelectorOperator.BETWEEN and len(coerced_list) == 2:
                lower, upper = coerced_list
                return (values >= lower) & (values <= upper)
            if operator == SelectorOperator.CONTAINS:
                return np.isin(values, np.asarray(coerced_list))

        scalar = self._coerce_scalar(value)
        if operator == SelectorOperator.EQUALS:
            return values == scalar
        if operator == SelectorOperator.NOT_EQUALS:
            return values != scalar
        if operator == SelectorOperator.GREATER_THAN:
            return values > scalar
        if operator == SelectorOperator.LESS_THAN:
            return values < scalar
        if operator == SelectorOperator.GREATER_EQUAL:
            return values >= scalar
        if operator == SelectorOperator.LESS_EQUAL:
            return values <= scalar
        if operator == SelectorOperator.CONTAINS:
            return np.isin(values, np.asarray([scalar]))

        raise ValueError(f"Unsupported selector operator: {operator}")


__all__ = [
    "BudgetImpactResult",
    "FeasibilityProbe",
    "NullFeasibilityProbe",
    "PopulationQueryResult",
    "StateSnapshotFeasibilityProbe",
]
