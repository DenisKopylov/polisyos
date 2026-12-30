"""Public optimization milp module API."""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Iterable, Mapping
from fractions import Fraction
from typing import Any, ClassVar, TypedDict

from polisyos.foundry.methods.backends.protocol import SolverStatus
from polisyos.foundry.methods.base import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodMetadata,
    MethodSignature,
    ParameterSpec,
    SlotSpec,
    SlotType,
    Unit,
    foundry_method,
)
from polisyos.ir.analytics.uncertainty import (
    IntervalSemantics,
    PropagationMethod,
    UncertaintyEnvelope,
    UncertaintySource,
)

from .protocols import (
    OptimizationProblem,
    OptimizationResult,
    ResourceConstraint,
    emit_optimization_metrics,
    parse_optimization_problem,
)

_ORTOOLS_AVAILABLE: bool | None = None
_OBJECTIVE_TOLERANCE = 1e-9

type _ExactNumber = int | Fraction


class _EqualityResidual(TypedDict):
    """Declared-decimal activity minus the equality bound."""

    constraint_index: int
    constraint_id: str
    signed_residual: str


class _UnverifiedCandidate(TypedDict):
    """Solver values for diagnostic review of failed continuous equalities."""

    reported_values: dict[str, float]
    equality_residuals: list[_EqualityResidual]


def _check_ortools() -> bool:
    global _ORTOOLS_AVAILABLE
    if _ORTOOLS_AVAILABLE is None:
        try:
            from ortools.linear_solver import pywraplp

            _ORTOOLS_AVAILABLE = True
        except Exception:
            _ORTOOLS_AVAILABLE = False
    return _ORTOOLS_AVAILABLE


def _decimal_value(value: int | float) -> _ExactNumber:
    if isinstance(value, int):
        return value
    # Common integer coefficients need no fraction. Larger floats use their decimal spelling.
    if abs(value) <= 2**53 and value.is_integer():
        return int(value)
    return Fraction(str(value))


def _linear_activity(
    terms: Iterable[tuple[str, float]], values: Mapping[str, _ExactNumber]
) -> _ExactNumber:
    return sum(
        _decimal_value(coefficient) * values[item_id]
        for item_id, coefficient in terms
        if values[item_id]
    )


def _constraint_ok(activity: _ExactNumber, sense: str, bound: float) -> bool:
    limit = _decimal_value(bound)
    if sense == "<=":
        return activity <= limit
    if sense == ">=":
        return activity >= limit
    return activity == limit


def _verify_incumbent(
    problem: OptimizationProblem, values: Mapping[str, float], objective_value: float
) -> tuple[dict[str, bool], bool, _UnverifiedCandidate | None]:
    if not all(math.isfinite(value) for value in values.values()):
        return {}, False, None

    decimal_values = {name: _decimal_value(value) for name, value in values.items()}
    constraints_ok: dict[str, bool] = {}
    if problem.budget is not None:
        spent = _linear_activity(
            ((item.item_id, item.cost) for item in problem.items), decimal_values
        )
        constraints_ok["budget"] = _constraint_ok(spent, "<=", problem.budget)

    diagnostic_possible = constraints_ok.get("budget", True)
    failed_equalities: list[tuple[int, ResourceConstraint, _ExactNumber]] = []
    for index, constraint in enumerate(problem.constraints):
        activity = _linear_activity(constraint.coefficients.items(), decimal_values)
        constraint_id = constraint.constraint_id
        satisfied = _constraint_ok(activity, constraint.sense, constraint.bound)
        constraints_ok[constraint_id] = constraints_ok.get(constraint_id, True) and satisfied
        if not satisfied:
            if constraint.sense == "==":
                residual = activity - _decimal_value(constraint.bound)
                failed_equalities.append((index, constraint, residual))
            else:
                diagnostic_possible = False

    if not diagnostic_possible:
        return constraints_ok, False, None

    for item in problem.items:
        units = decimal_values[item.item_id]
        if not _decimal_value(item.min_units) <= units <= _decimal_value(item.max_units) or (
            item.is_integer and units.denominator != 1
        ):
            return constraints_ok, False, None

    recomputed = sum(item.benefit * values[item.item_id] for item in problem.items)
    if not math.isfinite(objective_value) or not math.isclose(
        objective_value, recomputed, rel_tol=_OBJECTIVE_TOLERANCE, abs_tol=_OBJECTIVE_TOLERANCE
    ):
        return constraints_ok, False, None

    if all(constraints_ok.values()):
        return constraints_ok, True, None

    # Preserve a continuous equality mismatch for diagnosis after the other checks pass.
    continuous_ids = {
        item.item_id
        for item in problem.items
        if not item.is_integer and item.min_units < item.max_units
    }
    residuals: list[_EqualityResidual] = []
    for index, constraint, residual in failed_equalities:
        if not any(
            item_id in continuous_ids and coefficient != 0
            for item_id, coefficient in constraint.coefficients.items()
        ):
            return constraints_ok, False, None
        residuals.append(
            {
                "constraint_index": index,
                "constraint_id": constraint.constraint_id,
                "signed_residual": str(residual),
            }
        )
    return constraints_ok, False, {"reported_values": dict(values), "equality_residuals": residuals}


def _read_objective_bound(objective: Any, incumbent: float, *, maximize: bool) -> float | None:
    try:
        bound = float(objective.BestBound())
    except Exception:
        return None
    if not math.isfinite(bound) or (bound < incumbent if maximize else bound > incumbent):
        return None
    return bound


def _problem_fingerprint(problem: OptimizationProblem) -> str:
    """Bind the complete solver-relevant objective and constraint input."""
    payload = {
        "problem_id": problem.problem_id,
        "objective": problem.objective,
        "budget": problem.budget,
        "items": [
            {
                "item_id": item.item_id,
                "cost": item.cost,
                "benefit": item.benefit,
                "min_units": item.min_units,
                "max_units": item.max_units,
                "is_integer": item.is_integer,
            }
            for item in sorted(problem.items, key=lambda item: item.item_id)
        ],
        "constraints": [
            {
                "constraint_id": constraint.constraint_id,
                "coefficients": dict(sorted(constraint.coefficients.items())),
                "bound": constraint.bound,
                "sense": constraint.sense,
            }
            for constraint in sorted(
                problem.constraints, key=lambda constraint: constraint.constraint_id
            )
        ],
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _search_completion(status: SolverStatus) -> str:
    """Classify what solver status proves about search completion."""
    if status in {SolverStatus.OPTIMAL, SolverStatus.INFEASIBLE, SolverStatus.UNBOUNDED}:
        return "complete"
    if status in {SolverStatus.FEASIBLE, SolverStatus.TIMEOUT}:
        return "stopped"
    return "unresolved"


def _result_metadata(
    problem: OptimizationProblem,
    *,
    solver_id: str,
    time_limit_seconds: float,
    relative_gap: float,
    status: SolverStatus,
    objective_value: float | None = None,
    best_bound: float | None = None,
    unverified_candidate: _UnverifiedCandidate | None = None,
) -> dict[str, Any]:
    """Preserve exact task identity, limits, incumbent and open solver bound."""
    metadata: dict[str, Any] = {
        "method_fqn": BudgetMILP.signature.fqn,
        "method_version": BudgetMILP.signature.version,
        "problem_id": problem.problem_id,
        "problem_fingerprint": _problem_fingerprint(problem),
        "objective_sense": problem.objective,
        "search_completion": _search_completion(status),
        "incumbent_status": (
            "best_so_far"
            if status is SolverStatus.FEASIBLE
            else "optimal"
            if status is SolverStatus.OPTIMAL
            else "unavailable"
        ),
        "best_so_far": objective_value if status is SolverStatus.FEASIBLE else None,
        "objective_bound": best_bound,
        "objective_bound_status": (
            "exact"
            if status is SolverStatus.OPTIMAL
            else "available"
            if best_bound is not None
            else "unknown"
        ),
        "solver_id": solver_id,
        "time_limit_seconds": float(time_limit_seconds),
        "relative_gap_target": float(relative_gap),
        "num_variables": len(problem.items),
        "num_constraints": len(problem.constraints) + (1 if problem.budget is not None else 0),
    }
    if unverified_candidate is not None:
        metadata["unverified_candidate"] = unverified_candidate
    return metadata


@foundry_method(
    namespace="optimization.integer",
    version="1.0.0",
    tags={"optimization", "milp", "solver"},
)
class BudgetMILP:
    """Knapsack-style budget allocation via Mixed Integer Linear Programming."""

    runtime_stack: ClassVar[tuple[str, ...]] = ("ortools",)
    required_deps: ClassVar[tuple[str, ...]] = ("ortools",)

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="budget_milp",
        namespace="",
        version="0.0.0",
        input_slots=frozenset(
            {
                SlotSpec(
                    name="optimization_problem",
                    slot_type=SlotType.SCALAR,
                    unit=Unit("problem", "json"),
                    contract_id=OptimizationProblem.contract_id,
                )
            }
        ),
        output_slots=frozenset(
            {
                SlotSpec(
                    name="result",
                    slot_type=SlotType.SCALAR,
                    unit=Unit("result", "json"),
                    contract_id=OptimizationResult.contract_id,
                ),
                SlotSpec(
                    name="solver_info",
                    slot_type=SlotType.SCALAR,
                    unit=Unit("solver", "json"),
                ),
            }
        ),
        parameters=(
            ParameterSpec(name="solver_id", default="SCIP"),
            ParameterSpec(name="time_limit_seconds", default=60.0),
            ParameterSpec(name="relative_gap", default=0.01),
        ),
        fidelity=FidelityLevel.MEDIUM,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.SOLVER,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Budget allocation using MILP with optional integer variables.",
        tags=frozenset({"optimization", "milp", "solver"}),
        equations={
            "objective": "max sum_i benefit_i * x_i",
            "budget": "sum_i cost_i * x_i <= B",
        },
        when_to_use="Integer/binary decisions (facility location, portfolio, assignment); combinatorial policy design",
        when_not_to_use="Continuous relaxation acceptable; very large problem that can't be solved in time budget",
        output_interpretation=(
            "Feasible allocation and objective. The relative gap measures distance to the solver's "
            "objective bound when available. Optimality is scoped to the solver's numerical guarantees."
        ),
    )

    @staticmethod
    def pure_step(state: Any, params: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        problem = parse_optimization_problem(state)
        time_limit_seconds = float(params.get("time_limit_seconds", 60.0))
        relative_gap = max(0.0, float(params.get("relative_gap", 0.01)))
        solver_id = str(params.get("solver_id", "SCIP"))

        result, solver_info = BudgetMILP._solve(
            problem,
            time_limit_seconds=time_limit_seconds,
            relative_gap=relative_gap,
            solver_id=solver_id,
        )
        emit_optimization_metrics(
            method="budget_milp",
            status=result.status,
            duration_seconds=result.solver_time_seconds,
        )
        return result.to_payload(), solver_info

    @staticmethod
    def _solve(
        problem: OptimizationProblem,
        *,
        time_limit_seconds: float,
        relative_gap: float,
        solver_id: str,
    ) -> tuple[OptimizationResult, dict[str, Any]]:
        if not _check_ortools():
            result = OptimizationResult(
                status=SolverStatus.ERROR,
                objective_value=None,
                variables={},
                constraints_satisfied={},
                solver_iterations=0,
                solver_gap=None,
                solver_time_seconds=0.0,
                metadata={
                    **_result_metadata(
                        problem,
                        solver_id=solver_id,
                        time_limit_seconds=time_limit_seconds,
                        relative_gap=relative_gap,
                        status=SolverStatus.ERROR,
                    ),
                    "error": "ortools not installed; install policy-engine[solvers]",
                },
            )
            return result, {"status": result.status.value, "error": result.metadata["error"]}

        from ortools.linear_solver import pywraplp

        t0 = time.perf_counter()
        solver = pywraplp.Solver.CreateSolver(solver_id)
        if solver is None:
            result = OptimizationResult(
                status=SolverStatus.ERROR,
                objective_value=None,
                variables={},
                constraints_satisfied={},
                solver_iterations=0,
                solver_gap=None,
                solver_time_seconds=0.0,
                metadata={
                    **_result_metadata(
                        problem,
                        solver_id=solver_id,
                        time_limit_seconds=time_limit_seconds,
                        relative_gap=relative_gap,
                        status=SolverStatus.ERROR,
                    ),
                    "error": f"solver backend '{solver_id}' unavailable",
                },
            )
            return result, {"status": result.status.value, "error": result.metadata["error"]}

        solver.SetTimeLimit(int(max(0.0, time_limit_seconds) * 1000))
        # Zero is an explicit request. An unparameterized solve uses a positive MIP gap.
        parameters = pywraplp.MPSolverParameters()
        parameters.SetDoubleParam(pywraplp.MPSolverParameters.RELATIVE_MIP_GAP, relative_gap)

        variables: dict[str, Any] = {}
        for item in problem.items:
            if item.is_integer:
                variables[item.item_id] = solver.IntVar(
                    item.min_units,
                    item.max_units,
                    item.item_id,
                )
            else:
                variables[item.item_id] = solver.NumVar(
                    item.min_units,
                    item.max_units,
                    item.item_id,
                )

        objective = solver.Objective()
        for item in problem.items:
            objective.SetCoefficient(variables[item.item_id], float(item.benefit))
        if problem.objective == "maximize":
            objective.SetMaximization()
        else:
            objective.SetMinimization()

        if problem.budget is not None:
            budget_ct = solver.Constraint(-solver.infinity(), float(problem.budget), "budget")
            for item in problem.items:
                budget_ct.SetCoefficient(variables[item.item_id], float(item.cost))

        for constraint in problem.constraints:
            if constraint.sense == "<=":
                ct = solver.Constraint(
                    -solver.infinity(),
                    float(constraint.bound),
                    constraint.constraint_id,
                )
            elif constraint.sense == ">=":
                ct = solver.Constraint(
                    float(constraint.bound),
                    solver.infinity(),
                    constraint.constraint_id,
                )
            else:
                ct = solver.Constraint(
                    float(constraint.bound),
                    float(constraint.bound),
                    constraint.constraint_id,
                )
            for item_id, coefficient in constraint.coefficients.items():
                ct.SetCoefficient(variables[item_id], float(coefficient))

        status_code = solver.Solve(parameters)
        elapsed = time.perf_counter() - t0

        status_map = {
            pywraplp.Solver.OPTIMAL: SolverStatus.OPTIMAL,
            pywraplp.Solver.FEASIBLE: SolverStatus.FEASIBLE,
            pywraplp.Solver.INFEASIBLE: SolverStatus.INFEASIBLE,
            pywraplp.Solver.UNBOUNDED: SolverStatus.UNBOUNDED,
            pywraplp.Solver.NOT_SOLVED: SolverStatus.TIMEOUT,
            pywraplp.Solver.ABNORMAL: SolverStatus.ERROR,
        }
        status = status_map.get(status_code, SolverStatus.UNKNOWN)

        solved_values: dict[str, float] = {}
        constraints_ok: dict[str, bool] = {}
        objective_value: float | None = None
        gap: float | None = None
        best_bound: float | None = None
        unverified_candidate: _UnverifiedCandidate | None = None

        if status in {SolverStatus.OPTIMAL, SolverStatus.FEASIBLE}:
            objective_value = float(objective.Value())
            solved_values = {name: float(var.solution_value()) for name, var in variables.items()}
            constraints_ok, incumbent_verified, unverified_candidate = _verify_incumbent(
                problem,
                solved_values,
                objective_value,
            )

            if incumbent_verified:
                best_bound = _read_objective_bound(
                    objective, objective_value, maximize=problem.objective == "maximize"
                )
                if best_bound is not None:
                    relative_difference = abs(objective_value - best_bound) / max(
                        abs(objective_value), 1e-12
                    )
                    if math.isfinite(relative_difference):
                        gap = relative_difference

                # OR-Tools maps SCIP's gap-limit stop to OPTIMAL. Require a closed bound.
                if status is SolverStatus.OPTIMAL and best_bound != objective_value:
                    status = SolverStatus.FEASIBLE
            else:
                status = SolverStatus.UNKNOWN
                objective_value = None
                solved_values = {}

        uncertainty: UncertaintyEnvelope | None = None
        if objective_value is not None and status is SolverStatus.OPTIMAL:
            uncertainty = UncertaintyEnvelope(
                point_estimate=objective_value,
                confidence_interval=(objective_value, objective_value),
                confidence_level=None,
                source=UncertaintySource.CALIBRATION,
                propagation_method=PropagationMethod.NONE,
                interval_semantics=IntervalSemantics.DETERMINISTIC_BOUNDS,
                is_heuristic_ci=False,
                gate_eligible=True,
                metadata={
                    "solver_id": solver_id,
                    "method": "budget_milp",
                    "relative_gap_target": relative_gap,
                },
            )

        result = OptimizationResult(
            status=status,
            objective_value=objective_value,
            variables=solved_values,
            constraints_satisfied=constraints_ok,
            solver_iterations=int(getattr(solver, "iterations", lambda: 0)()),
            solver_gap=gap,
            solver_time_seconds=elapsed,
            uncertainty=uncertainty,
            metadata={
                **_result_metadata(
                    problem,
                    solver_id=solver_id,
                    time_limit_seconds=time_limit_seconds,
                    relative_gap=relative_gap,
                    status=status,
                    objective_value=objective_value,
                    best_bound=best_bound,
                    unverified_candidate=unverified_candidate,
                ),
                "wall_time_ms": int(getattr(solver, "wall_time", lambda: 0)()),
            },
        )

        solver_info = {
            "status": result.status.value,
            "gap": result.solver_gap,
            "iterations": result.solver_iterations,
            "objective_value": result.objective_value,
        }
        return result, solver_info


__all__ = ["BudgetMILP"]
