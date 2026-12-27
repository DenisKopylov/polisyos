"""Real N5 coverage for the ACQ-01 GDP-context re-entry boundary."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polisyos.runtime.quality.design_problem import DesignProblem
from polisyos.runtime.quality.generation_cycle import (
    JointSimulationPort,
    PendingN8ValuePort,
    SimulationPortObservation,
    ValuePortObservation,
    load_joint_simulation_result,
)
from polisyos.runtime.quality.joint_simulation_horizon import JointSimulationRequest
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from tests.unit.remediation.test_acq_01 import (
    _Acq01MacroContextGrounding,
    _build_acq01_real_route_controller,
    _published_macro_context_case,
    _RecordingN5Controller,
    _WorldBoundSimulation,
)


class _CapturingRealN5Port(JointSimulationPort):
    """Capture the real request, candidate, context, and returned N5 artifact."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.requests: list[JointSimulationRequest] = []
        self.candidates: list[Any] = []
        self.defer_world: str | None = None
        self.preflight = _WorldBoundSimulation(pending_n5=True)
        self.contexts: list[object | None] = []
        self.observations: list[SimulationPortObservation] = []

    def _build_joint_simulation_request(
        self,
        *,
        candidate: object,
        problem: DesignProblem,
    ) -> JointSimulationRequest:
        request = super()._build_joint_simulation_request(candidate=candidate, problem=problem)
        self.requests.append(request)
        self.candidates.append(candidate)
        self.contexts.append(self._cycle_substrate_context)
        return request

    def __call__(self, **kwargs: Any) -> SimulationPortObservation:
        if str(kwargs["candidate"].atom.world_model_record_ref) == self.defer_world:
            return self.preflight(**kwargs)
        observation = super().__call__(**kwargs)
        self.observations.append(observation)
        return observation


class _CapturingPendingN8:
    """Record N8 inputs while delegating to its real pending implementation."""

    def __init__(self) -> None:
        self.calls: list[tuple[object, SimulationPortObservation]] = []
        self._pending = PendingN8ValuePort()

    def __call__(
        self,
        *,
        candidate: object,
        simulation: SimulationPortObservation,
        problem: DesignProblem,
        cycle_index: int,
    ) -> ValuePortObservation:
        self.calls.append((candidate, simulation))
        return self._pending(
            candidate=candidate,
            simulation=simulation,
            problem=problem,
            cycle_index=cycle_index,
        )


def _loaded_result(
    observation: SimulationPortObservation,
    request: JointSimulationRequest,
    *,
    store: Any,
) -> Any:
    assert observation.simulation_result_ref is not None
    return load_joint_simulation_result(
        observation.simulation_result_ref,
        store=store,
        expected_world_model_record_content_hash=request.world_model_record.content_hash,
        expected_atom_ids=tuple(atom.intervention_id for atom in request.intervention_atoms),
        expected_selected_outcomes=request.selected_outcomes,
    )


def _numeric_projection(result: Any) -> tuple[tuple[str, float, float, tuple[float, ...]], ...]:
    projection: list[tuple[str, float, float, tuple[float, ...]]] = []
    for trajectory in result.trajectories:
        point = next(item for item in trajectory.points if item.step == 1)
        projection.append(
            (
                trajectory.run_level,
                float(point.outcomes["employment_retention"]),
                float(point.effect["employment_retention"]),
                tuple(float(value) for value in point.engine_state["stock_values"]),
            )
        )
    return tuple(sorted(projection))


def test_acq01_written_gdp_reentry_runs_real_n5_then_blocks_missing_n8_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GDP reaches a new N5 result; cycle binding blocks before post-write N8."""

    from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope

    with (
        _published_macro_context_case(tmp_path, monkeypatch) as (case, route, job),
        catalog_serving_source_scope(route.catalog_source),
    ):
        n5_controller = _RecordingN5Controller()
        simulation = _CapturingRealN5Port(
            controller=n5_controller,
            repo_root=route.catalog_source.repo_root,
            cycle_substrate_context=case.before_context,
            artifact_store=route.store,
        )
        # This is a standalone numerical control. The owner-bound cycle must
        # not use a raw simulation result as its pre-acquisition handoff.
        simulation(candidate=case.candidate, problem=case.problem, cycle_index=0)
        simulation.defer_world = str(case.candidate.atom.world_model_record_ref)
        n8 = _CapturingPendingN8()
        controller = _build_acq01_real_route_controller(
            case=case,
            route=route,
            simulation=simulation,
            repo_root=route.catalog_source.repo_root,
            value_port=n8,
            grounding_port=_Acq01MacroContextGrounding(case=case, route=route),
            capability_resolver=case.capability_resolver,
            context_owner=job.context_owner,
            verified_scope=job.verified_scope,
        )

        prior = controller._persist_resolve_and_bind_cycle_substrate_context(
            case.before_context, previous_problem=case.problem, problem=case.problem
        )

        run = asyncio.run(
            controller.run(
                case.problem,
                budget_state=BudgetState(
                    limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}
                ),
                min_cycles=1,
                max_cycles=1,
            )
        )

    assert run.terminal_status == "blocked", (
        run.terminal_status,
        run.blocked_reason,
        len(run.acquisition_receipts),
        [(c.terminal_kind, c.voi_decision.next_action, c.simulation.status) for c in run.cycles],
        [o.status for o in simulation.observations],
        len(n8.calls),
    )
    assert run.blocked_reason == "generation_cycle_context_job_ref_n5_handoff_missing"
    assert len(run.acquisition_receipts) == 1
    assert len(simulation.requests) == len(n5_controller.requests) == 2
    assert len(simulation.observations) == 2
    assert len(n8.calls) == 1
    assert simulation.preflight.world_refs == [simulation.defer_world]
    assert controller._candidate_cycle_context_job_ref is not None
    assert controller._candidate_cycle_context_job_ref != prior

    before_request, after_request = simulation.requests
    before_candidate, after_candidate = simulation.candidates
    before_observation, after_observation = simulation.observations
    assert simulation.contexts[0] == case.before_context
    assert simulation.contexts[1] != case.before_context
    assert before_request.world_model_record.content_hash == (
        case.before_context.world_model_record.content_hash
    )
    assert after_request.world_model_record.content_hash == route.world_build.record.content_hash
    assert (
        after_request.world_model_record.content_hash
        != before_request.world_model_record.content_hash
    )
    before_plan, after_plan = before_request.engine_plan[0], after_request.engine_plan[0]
    assert (
        before_plan.method_fqn
        == after_plan.method_fqn
        == ("simulation.system_dynamics.stock_flow@1.0.0")
    )
    assert before_plan.system_dynamics_state == after_plan.system_dynamics_state
    assert before_plan.system_dynamics_params == after_plan.system_dynamics_params
    assert before_plan.variable_map == after_plan.variable_map
    assert before_request.baseline_state == after_request.baseline_state
    assert route.world_build.record.simulation_model_ref.data_snapshot_ref == str(
        route.data_snapshot_ref.artifact_id
    )
    assert (
        before_candidate.candidate_id == after_candidate.candidate_id == case.candidate.candidate_id
    )
    assert before_candidate.atom.content_hash == case.candidate.atom.content_hash
    assert after_candidate.atom.content_hash != before_candidate.atom.content_hash
    assert (
        after_candidate.atom.world_model_record_ref
        == after_request.world_model_record.world_model_record_id
    )
    assert (
        n5_controller.requests[0].world_model_record.content_hash
        == before_request.world_model_record.content_hash
    )
    assert (
        n5_controller.requests[1].world_model_record.content_hash
        == after_request.world_model_record.content_hash
    )
    assert before_observation.status == after_observation.status == "joint_simulated"
    assert after_observation.cycle_substrate_context_job_ref is None
    assert after_observation.candidate_simulation_context_job_ref is None
    assert after_observation.generic_context_job_ref is None
    assert n8.calls[0][0] == before_candidate
    assert n8.calls[0][1].status == "simulation_pending_n5"
    assert n8.calls[0][1].cycle_substrate_context_job_ref == prior
    assert all(candidate is not after_candidate for candidate, _ in n8.calls)

    before_result = _loaded_result(before_observation, before_request, store=route.store)
    after_result = _loaded_result(after_observation, after_request, store=route.store)
    before_numeric = _numeric_projection(before_result)
    after_numeric = _numeric_projection(after_result)
    assert {row[0] for row in before_numeric} == {"individual", "joint"}
    assert before_numeric == after_numeric
    for _run_level, outcome, effect, stocks in after_numeric:
        assert outcome == pytest.approx(1.9, rel=1e-12, abs=1e-12)
        assert effect == pytest.approx(0.9, rel=1e-12, abs=1e-12)
        assert stocks == pytest.approx((1.9, 0.1), rel=1e-12, abs=1e-12)
