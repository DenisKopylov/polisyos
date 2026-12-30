from __future__ import annotations

from dataclasses import replace
from fractions import Fraction

import numpy as np
import pytest

from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.backends.protocol import SolverStatus
from polisyos.foundry.methods.backends.solver_runner import SolverRunner
from polisyos.foundry.methods.optimization import (
    AllocationItem,
    BudgetMILP,
    LeontiefInputOutput,
    OptimizationProblem,
    ResourceConstraint,
    ResourceLP,
)


def _knapsack_problem() -> OptimizationProblem:
    return OptimizationProblem(
        problem_id="knapsack_5",
        items=(
            AllocationItem(item_id="a", cost=2.0, benefit=6.0),
            AllocationItem(item_id="b", cost=2.0, benefit=10.0),
            AllocationItem(item_id="c", cost=3.0, benefit=12.0),
            AllocationItem(item_id="d", cost=1.0, benefit=7.0),
            AllocationItem(item_id="e", cost=4.0, benefit=14.0),
        ),
        budget=7.0,
        objective="maximize",
    )


def _enumerated_knapsack_optimum(problem: OptimizationProblem) -> tuple[float, dict[str, float]]:
    """Independently enumerate every bounded integer assignment for a small case."""
    from itertools import product

    item_rows = tuple(problem.items)
    best_value: float | None = None
    best_assignment: dict[str, float] | None = None
    domains = (range(item.min_units, item.max_units + 1) for item in item_rows)
    for values in product(*domains):
        assignment = dict(zip((item.item_id for item in item_rows), values, strict=True))
        if (
            problem.budget is not None
            and sum(item.cost * assignment[item.item_id] for item in item_rows)
            > problem.budget + 1e-9
        ):
            continue
        feasible = True
        for constraint in problem.constraints:
            lhs = sum(
                coefficient * assignment[item_id]
                for item_id, coefficient in constraint.coefficients.items()
            )
            if (
                (constraint.sense == "<=" and lhs > constraint.bound + 1e-9)
                or (constraint.sense == ">=" and lhs < constraint.bound - 1e-9)
                or (constraint.sense == "==" and abs(lhs - constraint.bound) > 1e-9)
            ):
                feasible = False
        if not feasible:
            continue
        objective = sum(item.benefit * assignment[item.item_id] for item in item_rows)
        if best_value is None or (
            objective > best_value if problem.objective == "maximize" else objective < best_value
        ):
            best_value = objective
            best_assignment = {key: float(value) for key, value in assignment.items()}
    if best_value is None or best_assignment is None:
        raise ValueError("enumerated_problem_infeasible")
    return best_value, best_assignment


def test_budget_milp_matches_independent_complete_enumeration() -> None:
    problem = _knapsack_problem()
    oracle_value, _oracle_assignment = _enumerated_knapsack_optimum(problem)
    payload, solver_info = BudgetMILP.pure_step(problem, {"relative_gap": 0.0})
    if payload["status"] == "error":
        assert "error" in solver_info
        pytest.skip("OR-Tools solver backend is not available")

    assert payload["status"] == "optimal"
    assert payload["objective_value"] == pytest.approx(oracle_value, abs=1e-9)
    assert payload["constraints_satisfied"].get("budget", True)
    metadata = payload["metadata"]
    assert metadata["search_completion"] == "complete"
    assert metadata["objective_bound_status"] == "exact"
    assert metadata["objective_bound"] == payload["objective_value"]
    assert payload["solver_gap"] == solver_info["gap"] == 0.0
    assert payload["uncertainty"]["confidence_interval"] == (oracle_value, oracle_value)
    assert payload["uncertainty"]["gate_eligible"] is True
    assert metadata["objective_sense"] == problem.objective
    assert metadata["problem_fingerprint"]
    assert metadata["method_fqn"] == BudgetMILP.signature.fqn
    assert metadata["method_version"] == BudgetMILP.signature.version

    replay, replay_info = BudgetMILP.pure_step(problem, {"relative_gap": 0.0})
    assert replay["status"] == "optimal", replay_info
    assert replay["objective_value"] == payload["objective_value"]
    assert replay["variables"] == payload["variables"]
    assert replay["metadata"]["problem_fingerprint"] == metadata["problem_fingerprint"]


def _gap_problem(sign: int, base: float) -> OptimizationProblem:
    return OptimizationProblem(
        problem_id="scip_gap_limit",
        items=(
            AllocationItem("base", 0.0, sign * base, min_units=1, max_units=1),
            AllocationItem("a", 0.0, sign * 0.125),
            AllocationItem("b", 0.0, sign * 0.25),
            AllocationItem("c", 0.0, sign * 0.75),
        ),
        constraints=(
            ResourceConstraint("capacity", {"a": 2.0, "b": 3.0, "c": 2.0}, bound=5.0),
            ResourceConstraint("exclusive", {"a": 1.0, "c": 1.0}, bound=1.0),
        ),
        objective="maximize" if sign > 0 else "minimize",
    )


def test_budget_milp_zero_gap_overrides_default_mip_tolerance() -> None:
    pywraplp = pytest.importorskip("ortools.linear_solver.pywraplp")
    if pywraplp.Solver.CreateSolver("SCIP") is None:
        pytest.skip("SCIP solver backend is not available")

    # Scaling only the fixed term puts the last unit below the wrapper's default gap.
    problem = _gap_problem(1, 20_000.0)
    oracle_value, _ = _enumerated_knapsack_optimum(problem)
    payload, info = BudgetMILP.pure_step(problem, {"relative_gap": 0.0})
    assert payload["objective_value"] == oracle_value == 20_001.0, info
    assert payload["status"] == "optimal"
    assert payload["solver_gap"] == 0.0
    assert payload["metadata"]["objective_bound"] == oracle_value


@pytest.mark.parametrize("sign", [1, -1], ids=["maximize", "minimize"])
def test_budget_milp_scip_gap_limit_preserves_suboptimal_incumbent(sign: int) -> None:
    pywraplp = pytest.importorskip("ortools.linear_solver.pywraplp")
    if pywraplp.Solver.CreateSolver("SCIP") is None:
        pytest.skip("SCIP solver backend is not available")

    problem = _gap_problem(sign, 100.0)
    oracle_value, _ = _enumerated_knapsack_optimum(problem)
    result = SolverRunner().execute(
        method_class=BudgetMILP,
        signature=BudgetMILP.signature,
        state=problem,
        params={"relative_gap": 0.011},
        seed=0,
    )
    payload = result.output
    incumbent = sign * 100.0
    assert payload["objective_value"] == incumbent
    assert sign * incumbent < sign * oracle_value <= sign * payload["metadata"]["objective_bound"]
    assert payload["variables"] == {"a": 0.0, "b": 0.0, "base": 1.0, "c": 0.0}
    assert all(payload["constraints_satisfied"].values())
    assert payload["status"] == "feasible"
    assert payload["solver_gap"] == pytest.approx(0.01)
    assert payload["uncertainty"] is None
    metadata = payload["metadata"]
    assert metadata["search_completion"] == "stopped"
    assert metadata["incumbent_status"] == "best_so_far"
    assert metadata["best_so_far"] == incumbent
    assert metadata["objective_bound_status"] == "available"
    assert result.reproducibility.solver_status is SolverStatus.FEASIBLE
    assert result.reproducibility.solver_gap == payload["solver_gap"]


def test_budget_milp_task_fingerprint_and_solution_change_with_constraints() -> None:
    from polisyos.foundry.methods.catalog.optimization.milp import _problem_fingerprint

    original = _knapsack_problem()
    constrained = OptimizationProblem(
        problem_id=original.problem_id,
        items=original.items,
        constraints=(
            ResourceConstraint(
                constraint_id="must_include_c",
                coefficients={"c": 1.0},
                bound=1.0,
                sense="==",
            ),
        ),
        budget=original.budget,
        objective=original.objective,
    )

    assert _problem_fingerprint(original) != _problem_fingerprint(constrained)
    oracle_value, _ = _enumerated_knapsack_optimum(constrained)
    payload, solver_info = BudgetMILP.pure_step(constrained, {"relative_gap": 0.0})
    if payload["status"] == "error":
        assert "error" in solver_info
        pytest.skip("OR-Tools solver backend is not available")
    assert payload["status"] == "optimal"
    assert payload["objective_value"] == pytest.approx(oracle_value, abs=1e-9)
    assert payload["objective_value"] < 31.0


@pytest.mark.parametrize(
    ("sense", "first", "second", "bound", "satisfied"),
    [
        pytest.param("budget", 0.1, 0.2, 0.3, True, id="budget_decimal_boundary"),
        pytest.param("budget", 0.1, 0.2000000005, 0.3, False, id="budget_overrun"),
        pytest.param("<=", 0.1, 0.2, 0.3, True, id="row_decimal_boundary"),
        pytest.param("<=", 0.1, 0.2000000005, 0.3, False, id="row_overrun"),
        pytest.param(">=", 0.1, 0.1999999995, 0.3, False, id="row_underrun"),
        pytest.param("==", 0.1, 0.2000000005, 0.3, False, id="row_equality_mismatch"),
        pytest.param("<=", 1e9, 5e-10, 1e9, False, id="overrun_lost_in_float_sum"),
    ],
)
def test_budget_milp_checks_hard_limits_in_declared_decimals(
    sense: str, first: float, second: float, bound: float, satisfied: bool
) -> None:
    pywraplp = pytest.importorskip("ortools.linear_solver.pywraplp")
    if pywraplp.Solver.CreateSolver("SCIP") is None:
        pytest.skip("SCIP solver backend is not available")

    capacities: tuple[ResourceConstraint, ...] = ()
    if sense != "budget":
        capacities = (ResourceConstraint("capacity", {"a": first, "b": second}, bound, sense),)
    problem = OptimizationProblem(
        problem_id="hard_decimal_limit",
        items=(
            AllocationItem("a", first, 1.0, min_units=1, max_units=1),
            AllocationItem("b", second, 1.0, min_units=1, max_units=1),
        ),
        constraints=capacities,
        budget=bound if sense == "budget" else None,
    )
    payload, info = BudgetMILP.pure_step(problem, {"relative_gap": 0.0})

    constraint_id = "budget" if sense == "budget" else "capacity"
    assert payload["constraints_satisfied"] == {constraint_id: satisfied}, info
    assert payload["status"] == ("optimal" if satisfied else "unknown"), info
    if satisfied:
        assert payload["objective_value"] == 2.0
        assert payload["solver_gap"] == 0.0
        assert payload["uncertainty"]["gate_eligible"] is True
    else:
        assert payload["variables"] == {}
        assert payload["objective_value"] is None
        assert payload["solver_gap"] is None
        assert payload["uncertainty"] is None


@pytest.mark.parametrize("is_integer", [True, False], ids=["integer", "continuous"])
def test_budget_milp_requires_integrality_of_scaled_solution(is_integer: bool) -> None:
    pywraplp = pytest.importorskip("ortools.linear_solver.pywraplp")
    if pywraplp.Solver.CreateSolver("GLOP") is None:
        pytest.skip("GLOP solver backend is not available")

    problem = OptimizationProblem(
        problem_id="scaled_integrality",
        items=(AllocationItem("x", 0.0, 1.0, is_integer=is_integer),),
        constraints=(ResourceConstraint("scaled_cap", {"x": 1e9}, bound=999_999_999.5),),
    )
    payload, info = BudgetMILP.pure_step(problem, {"solver_id": "GLOP", "relative_gap": 0.0})

    assert payload["constraints_satisfied"] == {"scaled_cap": True}, info
    assert payload["status"] == ("unknown" if is_integer else "feasible")
    assert payload["variables"] == ({} if is_integer else {"x": pytest.approx(0.9999999995)})
    assert payload["solver_gap"] is None
    assert payload["uncertainty"] is None


@pytest.mark.parametrize(
    ("coefficient", "budget"),
    [
        pytest.param(2.0, None, id="exact_equality"),
        pytest.param(3.0, None, id="unverified_equality"),
        pytest.param(3.0, 0.3, id="equality_and_budget_overrun"),
    ],
)
def test_budget_milp_retains_continuous_equality_diagnostic_only(
    coefficient: float, budget: float | None
) -> None:
    pywraplp = pytest.importorskip("ortools.linear_solver.pywraplp")
    if pywraplp.Solver.CreateSolver("SCIP") is None:
        pytest.skip("SCIP solver backend is not available")

    problem = OptimizationProblem(
        problem_id="continuous_equality",
        items=(
            AllocationItem("base", 0.3000000005, 0.0, min_units=1, max_units=1),
            AllocationItem("x", 0.0, 1.0, is_integer=False),
        ),
        constraints=(ResourceConstraint("balance", {"x": coefficient}, 1.0, sense="=="),),
        budget=budget,
    )
    result = SolverRunner().execute(
        method_class=BudgetMILP,
        signature=BudgetMILP.signature,
        state=problem,
        params={"relative_gap": 0.0},
        seed=0,
    )
    payload = result.output
    metadata = payload["metadata"]

    if coefficient == 2.0:
        assert payload["status"] == "optimal"
        assert payload["variables"]["x"] == 0.5
        assert payload["uncertainty"]["gate_eligible"] is True
        assert "unverified_candidate" not in metadata
        return

    assert payload["status"] == "unknown"
    assert payload["variables"] == {}
    assert payload["objective_value"] is None
    assert payload["solver_gap"] is None
    assert payload["uncertainty"] is None
    assert metadata["incumbent_status"] == "unavailable"
    assert metadata["objective_bound"] is None
    assert result.reproducibility.solver_status is SolverStatus.UNKNOWN
    assert result.slot_outputs["solver_info"]["objective_value"] is None
    assert payload["constraints_satisfied"]["balance"] is False

    if budget is not None:
        assert payload["constraints_satisfied"]["budget"] is False
        assert "unverified_candidate" not in metadata
        return

    candidate = metadata["unverified_candidate"]
    assert candidate["reported_values"] == {"base": 1.0, "x": pytest.approx(1 / 3)}
    residual = 3 * Fraction(str(candidate["reported_values"]["x"])) - 1
    assert residual != 0
    assert candidate["equality_residuals"] == [
        {"constraint_index": 0, "constraint_id": "balance", "signed_residual": str(residual)},
    ]


@pytest.mark.parametrize(
    ("native_status", "reported_value", "reported_bound", "budget", "expected_status"),
    [
        pytest.param("FEASIBLE", 29.0, None, 7.0, SolverStatus.FEASIBLE, id="stopped"),
        pytest.param("OPTIMAL", 29.0, None, 7.0, SolverStatus.FEASIBLE, id="missing_bound"),
        pytest.param("OPTIMAL", 29.0, float("nan"), 7.0, SolverStatus.FEASIBLE, id="nan_bound"),
        pytest.param(
            "OPTIMAL", 29.0, float("inf"), 7.0, SolverStatus.FEASIBLE, id="infinite_bound"
        ),
        pytest.param("OPTIMAL", 29.0, 28.0, 7.0, SolverStatus.FEASIBLE, id="wrong_bound_direction"),
        pytest.param("OPTIMAL", 29.0, 29.0, 5.0, SolverStatus.UNKNOWN, id="violated_budget"),
        pytest.param("OPTIMAL", 30.0, 30.0, 7.0, SolverStatus.UNKNOWN, id="inconsistent_objective"),
    ],
)
def test_budget_milp_does_not_certify_inconsistent_solver_evidence(
    monkeypatch: pytest.MonkeyPatch,
    native_status: str,
    reported_value: float,
    reported_bound: float | None,
    budget: float,
    expected_status: SolverStatus,
) -> None:
    import sys
    import types

    from polisyos.foundry.methods.catalog.optimization import milp

    class _Variable:
        def __init__(self, value: float) -> None:
            self._value = value

        def solution_value(self) -> float:
            return self._value

    class _Objective:
        def SetCoefficient(self, _variable: object, _value: float) -> None:
            pass

        def SetMaximization(self) -> None:
            pass

        def SetMinimization(self) -> None:
            pass

        def Value(self) -> float:
            return reported_value

        def BestBound(self) -> float | None:
            return reported_bound

    class _Constraint:
        def SetCoefficient(self, _variable: object, _value: float) -> None:
            pass

    class _Parameters:
        RELATIVE_MIP_GAP = 0
        gap: float | None = None

        def SetDoubleParam(self, key: int, value: float) -> None:
            assert key == self.RELATIVE_MIP_GAP
            self.gap = value

    class _Solver:
        OPTIMAL = 0
        FEASIBLE = 1
        INFEASIBLE = 2
        UNBOUNDED = 3
        NOT_SOLVED = 4
        ABNORMAL = 5

        def SetTimeLimit(self, _milliseconds: int) -> None:
            pass

        def IntVar(self, _lower: float, _upper: float, name: str) -> _Variable:
            return _Variable({"a": 0.0, "b": 1.0, "c": 1.0, "d": 1.0, "e": 0.0}[name])

        NumVar = IntVar

        def infinity(self) -> float:
            return float("inf")

        def Objective(self) -> _Objective:
            return _Objective()

        def Constraint(self, _lower: float, _upper: float, _name: str) -> _Constraint:
            return _Constraint()

        def Solve(self, parameters: _Parameters) -> int:
            assert parameters.gap == 0.0
            return self.OPTIMAL if native_status == "OPTIMAL" else self.FEASIBLE

        def iterations(self) -> int:
            return 4

        def wall_time(self) -> int:
            return 5

    fake_pywraplp = types.SimpleNamespace(
        MPSolverParameters=_Parameters,
        Solver=types.SimpleNamespace(
            OPTIMAL=_Solver.OPTIMAL,
            FEASIBLE=_Solver.FEASIBLE,
            INFEASIBLE=_Solver.INFEASIBLE,
            UNBOUNDED=_Solver.UNBOUNDED,
            NOT_SOLVED=_Solver.NOT_SOLVED,
            ABNORMAL=_Solver.ABNORMAL,
            CreateSolver=lambda _solver_id: _Solver(),
        ),
    )
    fake_ortools = types.ModuleType("ortools")
    fake_linear_solver = types.ModuleType("ortools.linear_solver")
    fake_linear_solver.pywraplp = fake_pywraplp
    fake_ortools.linear_solver = fake_linear_solver
    monkeypatch.setitem(sys.modules, "ortools", fake_ortools)
    monkeypatch.setitem(sys.modules, "ortools.linear_solver", fake_linear_solver)
    monkeypatch.setattr(milp, "_ORTOOLS_AVAILABLE", True)

    # A passing row with the same ID must not hide an actual budget violation.
    problem = replace(
        _knapsack_problem(),
        budget=budget,
        constraints=(ResourceConstraint("budget", {"a": 1.0}, bound=1.0),),
    )
    result, info = milp.BudgetMILP._solve(
        problem, time_limit_seconds=0.01, relative_gap=0.0, solver_id="SCIP"
    )

    assert result.status is expected_status
    assert info["status"] == expected_status.value
    assert result.solver_gap is info["gap"] is None
    assert result.uncertainty is None
    assert result.constraints_satisfied["budget"] is (budget >= 6.0)
    assert result.metadata["objective_bound_status"] == "unknown"
    assert result.metadata["objective_bound"] is None
    if expected_status is SolverStatus.FEASIBLE:
        assert result.objective_value == 29.0
        assert result.metadata["search_completion"] == "stopped"
        assert result.metadata["incumbent_status"] == "best_so_far"
        assert result.metadata["best_so_far"] == 29.0
    else:
        assert result.objective_value is None
        assert result.variables == {}
        assert result.metadata["search_completion"] == "unresolved"
        assert result.metadata["incumbent_status"] == "unavailable"


def test_budget_milp_infeasible_problem_is_not_reported_as_optimal() -> None:
    problem = OptimizationProblem(
        problem_id="infeasible-small",
        items=_knapsack_problem().items,
        constraints=(
            ResourceConstraint(
                constraint_id="impossible",
                coefficients={"a": 1.0},
                bound=2.0,
                sense=">=",
            ),
        ),
        budget=0.0,
        objective="maximize",
    )
    _enumerated_knapsack_optimum_refuses = False
    try:
        _enumerated_knapsack_optimum(problem)
    except ValueError as exc:
        _enumerated_knapsack_optimum_refuses = str(exc) == "enumerated_problem_infeasible"
    assert _enumerated_knapsack_optimum_refuses

    payload, solver_info = BudgetMILP.pure_step(problem, {"relative_gap": 0.0})
    if payload["status"] == "error":
        assert "error" in solver_info
        pytest.skip("OR-Tools solver backend is not available")
    assert payload["status"] == "infeasible"
    assert payload["metadata"]["search_completion"] == "complete"


def test_resource_lp_known_answer_or_graceful_error() -> None:
    problem = OptimizationProblem(
        problem_id="lp_2var",
        items=(
            AllocationItem(item_id="x", cost=0.0, benefit=3.0, max_units=10, is_integer=False),
            AllocationItem(item_id="y", cost=0.0, benefit=2.0, max_units=10, is_integer=False),
        ),
        constraints=(
            ResourceConstraint(
                constraint_id="capacity",
                coefficients={"x": 2.0, "y": 1.0},
                bound=10.0,
                sense="<=",
            ),
        ),
    )

    payload, solver_info = ResourceLP.pure_step(problem, {"prefer_ortools": False})
    status = payload["status"]
    if status == "error":
        assert "error" in solver_info
        return

    assert status in {"optimal", "feasible"}
    assert payload["objective_value"] is not None
    assert float(payload["objective_value"]) >= 14.9


def test_leontief_model_solution_and_unproductive_guard() -> None:
    state = {
        "technical_coefficients": [[0.2, 0.1], [0.05, 0.15]],
        "final_demand": [100.0, 80.0],
        "sector_names": ["s1", "s2"],
    }
    result = LeontiefInputOutput.pure_step(
        state,
        {"strict_productivity": True, "n_perturbation_samples": 32},
    )
    assert result["status"] == "optimal"

    a = np.array(state["technical_coefficients"], dtype=float)
    d = np.array(state["final_demand"], dtype=float)
    expected = np.linalg.inv(np.eye(2) - a) @ d
    assert np.allclose(np.array(result["output_vector"], dtype=float), expected, atol=1e-6)

    bad = {
        "technical_coefficients": [[0.8, 0.6], [0.4, 0.8]],
        "final_demand": [10.0, 10.0],
    }
    bad_result = LeontiefInputOutput.pure_step(bad, {"strict_productivity": True})
    assert bad_result["status"] == "error"


def test_budget_milp_through_method_dispatcher_if_solver_available() -> None:
    runner = SolverRunner()
    if not runner.is_available():
        pytest.skip("solver backend not available in this environment")

    MethodDispatcher.reset_instance()
    dispatcher = MethodDispatcher.get_instance()
    dispatch_result = dispatcher.dispatch(
        method_class=BudgetMILP,
        signature=BudgetMILP.signature,
        state=_knapsack_problem(),
        params={},
        seed=7,
    )
    output = dispatch_result.output
    assert isinstance(output, dict)
    assert output["status"] in {
        "optimal",
        "feasible",
        "infeasible",
        "timeout",
        "error",
        "unknown",
    }
