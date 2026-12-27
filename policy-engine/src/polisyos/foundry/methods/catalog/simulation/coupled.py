"""Coupled DES/ABM simulation methods."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any, ClassVar

import numpy as np

from polisyos.core.observability import DeterminismTier
from polisyos.foundry.methods.base import (
    ComplexityClass,
    ComputeBackend,
    FidelityLevel,
    MethodKind,
    MethodMetadata,
    MethodSignature,
    ParameterSpec,
    SlotSpec,
    SlotType,
    Unit,
    foundry_method,
)
from polisyos.foundry.methods.catalog.simulation.dynamics import (
    build_content_bound_abm_result,
)


def _result_slot() -> frozenset[SlotSpec]:
    return frozenset({SlotSpec("result", SlotType.SCALAR, Unit("result", "json"))})


def _vector(
    state: Mapping[str, Any],
    key: str,
    *,
    n_agents: int | None = None,
    default: float | None = None,
) -> np.ndarray:
    if key not in state:
        if n_agents is None or default is None:
            raise ValueError(f"{key} is required")
        return np.full((n_agents,), default, dtype=float)
    try:
        arr = np.asarray(state[key], dtype=float)
    except (OverflowError, TypeError, ValueError) as error:
        raise ValueError(f"{key} must be a numeric vector") from error
    if arr.ndim != 1:
        raise ValueError(f"{key} must be a 1D vector")
    if n_agents is not None and arr.shape != (n_agents,):
        raise ValueError(f"{key} must have shape ({n_agents},)")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{key} must be finite")
    return arr


def _coupled_policy_inputs(
    state: Mapping[str, Any],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Prepare the same required/default vector contract for preflight and run."""
    income = _vector(state, "initial_income")
    n_agents = int(income.shape[0])
    savings = _vector(state, "initial_savings", n_agents=n_agents, default=0.0)
    employed = _vector(state, "is_employed", n_agents=n_agents, default=0.0) > 0.5
    risk = _vector(state, "risk_aversion", n_agents=n_agents, default=0.5)
    return income, savings, employed, risk


def validate_coupled_policy_inputs(state: Mapping[str, Any]) -> None:
    """Validate coupled input vectors without importing or running JAX.

    Args:
        state: Actual coupled-state values selected for the candidate plan.

    Raises:
        ValueError: If required income is absent, a supplied vector is malformed
            or nonfinite, or an optional vector has a different agent count.
    """
    _coupled_policy_inputs(state)


def _metric_names(
    params: Mapping[str, Any],
    default: tuple[str, ...],
    *,
    parameter_name: str = "metric_names",
) -> tuple[str, ...]:
    raw = params.get(parameter_name, default)
    if isinstance(raw, str):
        return tuple(item.strip() for item in raw.split(",") if item.strip())
    return tuple(str(item).strip() for item in raw)


_CANDIDATE_QUEUE_OPERATIONS = ("entry", "review", "service_release")
_CANDIDATE_QUEUE_AGENT_LIMIT = 128
_CANDIDATE_QUEUE_STEP_LIMIT = 256


def _candidate_queue_schedule(
    params: Mapping[str, Any], *, agent_count: int
) -> tuple[tuple[str, ...], str, tuple[int, ...] | None] | None:
    """Validate the explicitly selected candidate queue operation schedule.

    The schedule is an opt-in simulation input. Its review rule declares the
    scenario's eligibility hypothesis and cannot establish institutional
    authority or evidence about real people.
    """
    schedule = params.get("candidate_operation_order", "disabled")
    rule = params.get("candidate_eligibility_rule", "disabled")
    raw_slots = params.get("candidate_eligible_agent_slots")
    if type(schedule) is str and schedule == "disabled":
        if rule != "disabled" or raw_slots is not None:
            raise ValueError("candidate_queue_schedule_parameters_require_operation_order")
        return None
    if (
        not isinstance(schedule, (tuple, list))
        or any(type(item) is not str for item in schedule)
        or len(schedule) != len(_CANDIDATE_QUEUE_OPERATIONS)
        or set(schedule) != set(_CANDIDATE_QUEUE_OPERATIONS)
    ):
        raise ValueError("candidate_queue_operation_order_must_name_each_stage_once")
    if type(agent_count) is not int or not 1 <= agent_count <= _CANDIDATE_QUEUE_AGENT_LIMIT:
        raise ValueError("candidate_queue_agent_count_out_of_bounds")
    if type(rule) is not str or rule not in {"all_currently_queued", "explicit_agent_slots"}:
        raise ValueError("candidate_queue_eligibility_rule_required_or_unsupported")
    if rule == "all_currently_queued":
        if raw_slots is not None:
            raise ValueError("candidate_queue_all_queued_rule_cannot_name_agent_slots")
        eligible_slots = None
    else:
        if not isinstance(raw_slots, (list, tuple)):
            raise ValueError("candidate_queue_explicit_agent_slots_required")
        if any(type(slot) is not int or slot < 0 or slot >= agent_count for slot in raw_slots):
            raise ValueError("candidate_queue_eligible_agent_slot_out_of_bounds")
        if len(set(raw_slots)) != len(raw_slots):
            raise ValueError("candidate_queue_eligible_agent_slots_must_be_unique")
        eligible_slots = tuple(raw_slots)

    horizon = params.get("n_steps", 12)
    if (
        type(horizon) is not int
        or not len(_CANDIDATE_QUEUE_OPERATIONS) <= horizon <= _CANDIDATE_QUEUE_STEP_LIMIT
    ):
        raise ValueError("candidate_queue_horizon_out_of_bounds")
    return tuple(schedule), rule, eligible_slots


def _candidate_queue_status(queue_state: Any) -> list[str]:
    """Return one visible lifecycle status for every input-aligned agent slot."""
    from polisyos.foundry.coupling.des_kernel import (
        STATUS_COMPLETED,
        STATUS_IN_SERVICE,
        STATUS_QUEUED,
        STATUS_REJECTED,
    )

    labels = {
        0: "not_entered",
        STATUS_QUEUED: "queued",
        STATUS_IN_SERVICE: "in_service",
        STATUS_COMPLETED: "completed",
        STATUS_REJECTED: "rejected",
    }
    return [labels.get(int(status), "unknown") for status in np.asarray(queue_state.claim_status)]


def _candidate_queue_calendar_budget(
    *, horizon: int, agent_count: int, delta_a_max: Any, service_rate: Any
) -> dict[str, float]:
    """Reject candidate clocks that lose their declared resolution in DES state."""
    if type(delta_a_max) not in {int, float} or type(service_rate) not in {int, float}:
        raise ValueError("candidate_queue_calendar_rate_below_float32_resolution")
    try:
        delta_value = float(delta_a_max)
        rate_value = float(service_rate)
    except (OverflowError, TypeError, ValueError) as error:
        raise ValueError("candidate_queue_calendar_budget_not_float32_representable") from error
    if (
        not np.isfinite(delta_value)
        or delta_value < 1e-9
        or not np.isfinite(rate_value)
        or rate_value < 1e-9
    ):
        raise ValueError("candidate_queue_calendar_rate_below_float32_resolution")

    service_seconds = 1.0 / rate_value
    end_of_horizon = float(horizon) * delta_value
    maximum_event_time = end_of_horizon + float(agent_count) * service_seconds
    float32_limit = float(np.finfo(np.float32).max)
    with np.errstate(over="ignore", under="ignore", invalid="ignore"):
        tick_value = np.float32(delta_value)
        service_value = np.float32(service_seconds)
        horizon_value = np.float32(end_of_horizon)
        end_value = np.float32(maximum_event_time)
        next_service_value = np.float32(end_of_horizon + service_seconds)
    if (
        not np.isfinite(tick_value)
        or tick_value <= 0
        or not np.isfinite(service_value)
        or service_value <= 0
        or not np.isfinite(horizon_value)
        or not np.isfinite(end_value)
        or maximum_event_time > float32_limit
        or next_service_value <= horizon_value
    ):
        raise ValueError("candidate_queue_calendar_budget_not_float32_representable")
    return {
        "service_rate": rate_value,
        "delta_a_max": delta_value,
        "tick_seconds": float(tick_value),
        "service_seconds_per_agent": float(service_value),
        "maximum_event_time_seconds": float(end_value),
    }


def _run_coupled_policy(
    state: Mapping[str, Any],
    params: Mapping[str, Any],
    *,
    seed: int | None = None,
    service_rate: float | None = None,
    benefit_amount: float | None = None,
    enable_candidate_queue_sequence: bool = False,
) -> dict[str, Any]:
    income, savings, employed, risk = _coupled_policy_inputs(state)
    n_agents = int(income.shape[0])
    if not enable_candidate_queue_sequence and any(
        name in params
        for name in (
            "candidate_operation_order",
            "candidate_eligibility_rule",
            "candidate_eligible_agent_slots",
        )
    ):
        raise ValueError("candidate_queue_schedule_is_scoped_to_des_abm_estimator")
    candidate_schedule = (
        _candidate_queue_schedule(params, agent_count=n_agents)
        if enable_candidate_queue_sequence
        else None
    )

    import jax
    import jax.numpy as jnp

    from polisyos.foundry.contracts.state import GlobalState, QueueRuntimeState
    from polisyos.foundry.coupling.abm_kernel import UnemploymentClaimABMKernel
    from polisyos.foundry.coupling.coupler import DefaultPolicyCoupler
    from polisyos.foundry.coupling.des_kernel import QueueDESKernel
    from polisyos.foundry.coupling.estimation import extract_coupled_summary
    from polisyos.foundry.coupling.executor import (
        CoupledContractsExecutor,
        CoupledRuntimeState,
    )

    base_state = GlobalState.empty(n_agents=n_agents, n_firms=1)
    global_state = base_state.replace(
        agents=base_state.agents.replace(
            income=jnp.asarray(income, dtype=jnp.float32),
            reported_income=jnp.asarray(income, dtype=jnp.float32),
            savings=jnp.asarray(savings, dtype=jnp.float32),
            risk_aversion=jnp.asarray(risk, dtype=jnp.float32),
            is_employed=jnp.asarray(employed, dtype=jnp.bool_),
        )
    )
    capacity_raw = params.get("capacity")
    candidate_calendar_budget: dict[str, float] | None = None
    initial_queue_raw = params.get("initial_queue_length", 0.0)
    event_count = params.get("n_events", max(n_agents * 2, 1))
    if candidate_schedule is not None:
        if capacity_raw is not None and (
            type(capacity_raw) is not int or capacity_raw < 0 or capacity_raw > n_agents
        ):
            raise ValueError("candidate_queue_capacity_must_be_an_in_range_integer")
        if type(initial_queue_raw) not in {int, float} or initial_queue_raw != 0:
            raise ValueError("candidate_queue_requires_empty_initial_queue")
        candidate_calendar_budget = _candidate_queue_calendar_budget(
            horizon=int(params.get("n_steps", 12)),
            agent_count=n_agents,
            delta_a_max=params.get("delta_a_max", 1.0),
            service_rate=params.get("service_rate", 1.0),
        )
        if (
            type(event_count) is not int
            or event_count < n_agents * 2
            or event_count > _CANDIDATE_QUEUE_AGENT_LIMIT * 2
        ):
            raise ValueError("candidate_queue_calendar_capacity_out_of_bounds")
        capacity = None if capacity_raw is None else float(capacity_raw)
        resolved_service_rate = candidate_calendar_budget["service_rate"]
        resolved_delta_a_max = candidate_calendar_budget["delta_a_max"]
    else:
        capacity = None if capacity_raw is None else float(capacity_raw)
        resolved_service_rate = float(
            params.get("service_rate", 1.0) if service_rate is None else service_rate
        )
        resolved_delta_a_max = float(params.get("delta_a_max", 1.0))
    resolved_benefit = float(
        params.get("benefit_amount", 0.0) if benefit_amount is None else benefit_amount
    )
    resolved_seed = int(params.get("seed", 0) if seed is None else seed)
    if candidate_schedule is not None and "__seed__" in params:
        resolved_seed = int(params["__seed__"])
    queue_state = QueueRuntimeState.empty(
        n_agents,
        capacity=capacity,
        queue_length=float(initial_queue_raw),
        n_events=int(event_count),
    )
    executor = CoupledContractsExecutor(
        des_kernel=QueueDESKernel(
            service_rate=resolved_service_rate,
            capacity=capacity,
            time_step=resolved_delta_a_max,
            require_service_release=candidate_schedule is not None,
        ),
        abm_kernel=UnemploymentClaimABMKernel(),
        coupler=DefaultPolicyCoupler(benefit_amount=resolved_benefit),
        delta_a_max=resolved_delta_a_max,
    )
    runtime = CoupledRuntimeState.initialize(
        global_state,
        queue_state=queue_state,
        rng_key=jax.random.PRNGKey(resolved_seed),
    )
    coupled_initial_time = float(runtime.time)
    horizon = max(1, int(params.get("n_steps", 12)))
    candidate_trace: list[dict[str, Any]] = []
    verified_slots: tuple[int, ...] | None = None
    review_stage_index: int | None = None
    if candidate_schedule is None:
        final_runtime, metrics = executor.run(runtime, horizon)
    else:
        operation_order, eligibility_rule, declared_eligible_slots = candidate_schedule
        metrics = []
        for stage_index in range(horizon):
            operation = (
                operation_order[stage_index] if stage_index < len(operation_order) else "idle"
            )
            before_status = _candidate_queue_status(runtime.queue_state)
            stage_input: dict[str, Any] = {"operation": operation}
            if operation == "entry":
                from polisyos.foundry.coupling.abm_kernel import UnemploymentClaimABMKernel

                executor.abm_kernel = UnemploymentClaimABMKernel()
                stage_input["selected_agent_slots"] = [
                    slot
                    for slot, is_active_unemployed in enumerate(~employed)
                    if is_active_unemployed
                ]
            else:
                from polisyos.foundry.coupling.abm_kernel import NoOpABMKernel

                executor.abm_kernel = NoOpABMKernel()

            release_messages = []
            if operation == "review":
                review_stage_index = stage_index
                observed_queued_slots = tuple(
                    slot for slot, status in enumerate(before_status) if status == "queued"
                )
                if eligibility_rule == "all_currently_queued":
                    verified_slots = observed_queued_slots
                else:
                    selected = set(declared_eligible_slots or ())
                    verified_slots = tuple(
                        slot for slot in observed_queued_slots if slot in selected
                    )
                stage_input.update(
                    {
                        "eligibility_rule": eligibility_rule,
                        "declared_eligible_slots": (
                            list(declared_eligible_slots)
                            if declared_eligible_slots is not None
                            else None
                        ),
                        "queued_agent_slots_at_review": list(observed_queued_slots),
                        "candidate_verified_agent_slots": list(verified_slots),
                        "authority_status": "candidate_simulation_hypothesis",
                    }
                )
            elif operation == "service_release":
                current_queued_slots = {
                    slot for slot, status in enumerate(before_status) if status == "queued"
                }
                releasable_slots = tuple(
                    slot for slot in (verified_slots or ()) if slot in current_queued_slots
                )
                target_time = executor.next_tick(runtime)
                from polisyos.foundry.coupling.messages import (
                    KIND_ELIGIBILITY_UPDATE,
                    TARGET_DES,
                    CouplingMessage,
                )

                release_messages = [
                    CouplingMessage(
                        time=target_time,
                        source="policy",
                        target=TARGET_DES,
                        kind=KIND_ELIGIBILITY_UPDATE,
                        entity_id=f"agent-{slot}",
                        payload={"eligible": True},
                    )
                    for slot in releasable_slots
                ]
                stage_input.update(
                    {
                        "review_stage_index": review_stage_index,
                        "reviewed_agent_slots": list(verified_slots or ()),
                        "currently_queued_agent_slots": sorted(current_queued_slots),
                        "released_agent_slots": list(releasable_slots),
                        "review_evidence_available": review_stage_index is not None,
                    }
                )
                if release_messages:
                    runtime = replace(runtime, inbox_des=tuple(release_messages))

            before_time = float(runtime.time)
            step_result = executor.step(runtime)
            runtime = step_result.runtime_state
            metrics.append(step_result.metrics)
            after_status = _candidate_queue_status(runtime.queue_state)
            candidate_trace.append(
                {
                    "stage_index": stage_index,
                    "time_before": before_time,
                    "time_after": float(runtime.time),
                    "input": stage_input,
                    "status_before": before_status,
                    "status_after": after_status,
                    "messages_to_queue": [item.to_dict() for item in step_result.a_to_q],
                    "messages_from_queue": [item.to_dict() for item in step_result.q_to_a],
                }
            )
        final_runtime = runtime
    final_state = final_runtime.global_state
    final_queue = final_runtime.queue_state
    queue_trajectory = [float(item["queue/queue_length"]) for item in metrics]
    summary = extract_coupled_summary(final_runtime, metrics)
    result = {
        "final_queue_length": float(np.asarray(final_queue.queue_length).item()),
        "admitted_count": int(np.asarray(final_queue.admitted_count).item()),
        "completed_count": int(np.asarray(final_queue.completed_count).item()),
        "rejected_count": int(np.asarray(final_queue.rejected_count).item()),
        "queue_length_trajectory": queue_trajectory,
        "coupled_initial_time": coupled_initial_time,
        "final_savings": np.asarray(final_state.agents.savings).astype(float).tolist(),
        "final_income": np.asarray(final_state.agents.income).astype(float).tolist(),
        "final_step": int(np.asarray(final_state.step).item()),
        "summary": summary,
        "metrics": metrics,
    }
    if candidate_schedule is not None:
        operation_order, eligibility_rule, declared_eligible_slots = candidate_schedule
        assert candidate_calendar_budget is not None
        result["candidate_execution"] = {
            "rule_version": "candidate_queue_operation_sequence.v1",
            "operation_order": list(operation_order),
            "eligibility_rule": eligibility_rule,
            "input_parameters": {
                "capacity": capacity_raw,
                "seed": resolved_seed,
                "service_rate": params.get("service_rate", 1.0),
                "delta_a_max": params.get("delta_a_max", 1.0),
                "n_steps": horizon,
            },
            "declared_eligible_agent_slots": (
                list(declared_eligible_slots) if declared_eligible_slots is not None else None
            ),
            "calendar_budget": candidate_calendar_budget,
            "authority_status": "candidate_simulation_hypothesis",
            "stages": candidate_trace,
            "final_agent_status": _candidate_queue_status(final_queue),
        }
    diagnostics = {
        "method_id": "simulation.coupled_policy.des_abm",
        "horizon": horizon,
        "diagnostic_source": "CoupledPolicySimulationEstimator.pure_step",
        "summary_keys": (
            sorted(str(key) for key in summary) if isinstance(summary, Mapping) else []
        ),
    }
    abm_result = build_content_bound_abm_result(
        method_id="simulation.coupled_policy.des_abm",
        horizon=horizon,
        payload=result,
        diagnostics=diagnostics,
    )
    result["abm_result"] = abm_result.model_dump(mode="json")
    return result


@foundry_method(
    namespace="simulation.coupled_policy",
    version="1.0.0",
    tags={"simulation", "discrete-event", "agent-based", "structural", "coupled"},
)
class CoupledPolicySimulationEstimator:
    """Run a typed DES+ABM policy simulation over canonical Foundry state."""

    method_kind: ClassVar[MethodKind] = MethodKind.SIMULATION
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STRICT_CPU
    runtime_stack: ClassVar[tuple[str, ...]] = ("jax", "numpy")
    method_family: ClassVar[str] = "simulation.coupled_policy"

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="des_abm",
        namespace="",
        version="0.0.0",
        input_slots=frozenset(
            {
                SlotSpec(
                    "initial_income",
                    SlotType.VECTOR,
                    Unit("income", "amount"),
                    shape=("n_agents",),
                ),
                SlotSpec(
                    "initial_savings",
                    SlotType.VECTOR,
                    Unit("wealth", "amount"),
                    shape=("n_agents",),
                ),
                SlotSpec(
                    "is_employed",
                    SlotType.VECTOR,
                    Unit("employment", "indicator"),
                    shape=("n_agents",),
                ),
            }
        ),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(name="n_steps", default=12, is_static=True),
            # These parameters define the host-side calendar. Validate the
            # original scalars before JAX can narrow them to device dtypes.
            ParameterSpec(name="service_rate", default=1.0, is_static=True),
            ParameterSpec(name="capacity", default=None, is_static=True),
            ParameterSpec(name="delta_a_max", default=1.0, is_static=True),
            ParameterSpec(name="benefit_amount", default=0.0),
            ParameterSpec(name="initial_queue_length", default=0.0, is_static=True),
            ParameterSpec(name="seed", default=0, is_static=True),
            ParameterSpec(
                name="candidate_operation_order",
                default="disabled",
                is_static=True,
                description=(
                    "Opt-in order containing entry, review, and service_release exactly once."
                ),
            ),
            ParameterSpec(
                name="candidate_eligibility_rule",
                default="disabled",
                is_static=True,
                description=("Candidate hypothesis: all_currently_queued or explicit_agent_slots."),
            ),
            ParameterSpec(
                name="candidate_eligible_agent_slots",
                default=None,
                is_static=True,
                description=(
                    "Candidate eligibility slots, used only by explicit_agent_slots review."
                ),
            ),
        ),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N,
        backend=ComputeBackend.JAX,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Typed coupled DES+ABM simulation with queue lifecycle messages.",
        tags=frozenset({"simulation", "discrete-event", "agent-based", "structural", "coupled"}),
        assumptions={
            "joint_simulation_engine_kind": "coupled_des_abm",
            "joint_simulation_policy_domains": "unemployment_claims_benefit",
            "joint_simulation_required_structure": (
                "unemployment_claims,benefit_queue,service_queue"
            ),
        },
        when_to_use=(
            "Policy simulations where a service queue and heterogeneous agent "
            "decisions form a feedback loop."
        ),
        citations=(
            "Banks, J. et al. (2005). Discrete-Event System Simulation. Prentice Hall.",
            "Bonabeau, E. (2002). Agent-based modeling: Methods and techniques for simulating human systems. PNAS.",
        ),
        output_interpretation=(
            "Queue lifecycle metrics plus final canonical microstate projections. "
            "Use paired seeds for policy comparisons."
        ),
    )

    @staticmethod
    def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        result = _run_coupled_policy(state, params, enable_candidate_queue_sequence=True)
        return {"result": result}


@foundry_method(
    namespace="simulation.coupled_policy",
    version="1.0.0",
    tags={"simulation", "inference", "discrete-event", "structural", "coupled"},
)
class CoupledQueueMLEEstimator:
    """Estimate local DES arrival/service/routing rates from queue event logs."""

    method_kind: ClassVar[MethodKind] = MethodKind.SIMULATION
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STRICT_CPU
    runtime_stack: ClassVar[tuple[str, ...]] = ("numpy",)
    method_family: ClassVar[str] = "simulation.coupled_policy"

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="queue_mle",
        namespace="",
        version="0.0.0",
        input_slots=frozenset(
            {
                SlotSpec(
                    "event_times", SlotType.VECTOR, Unit("time", "period"), shape=("n_events",)
                ),
                SlotSpec(
                    "event_kind_codes",
                    SlotType.VECTOR,
                    Unit("event_kind", "code"),
                    shape=("n_events",),
                ),
            }
        ),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(name="arrival_code", default=1, is_static=True),
            ParameterSpec(name="service_start_code", default=2, is_static=True),
            ParameterSpec(name="service_complete_code", default=3, is_static=True),
            ParameterSpec(name="abandonment_code", default=4, is_static=True),
        ),
        fidelity=FidelityLevel.MEDIUM,
        complexity=ComplexityClass.O_N,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Local MLE/partial-likelihood adapter for queue-side DES parameters.",
        tags=frozenset({"simulation", "inference", "discrete-event", "structural", "coupled"}),
        when_to_use="Administrative event logs expose arrival, service, abandonment, or route events.",
        output_interpretation="Rates are per observed time window; routing probabilities are empirical shares.",
    )

    @staticmethod
    def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        from polisyos.foundry.coupling.estimation import estimate_queue_mle

        times = _vector(state, "event_times")
        kinds = _vector(state, "event_kind_codes", n_agents=int(times.shape[0]))
        entities = np.asarray(state.get("event_entity_codes", np.arange(times.shape[0])), dtype=int)
        routes = np.asarray(state.get("route_codes", np.full(times.shape[0], -1)), dtype=int)
        if entities.shape != times.shape or routes.shape != times.shape:
            raise ValueError("event_entity_codes and route_codes must match event_times shape")

        kind_map = {
            int(params.get("arrival_code", 1)): "arrival",
            int(params.get("service_start_code", 2)): "service_start",
            int(params.get("service_complete_code", 3)): "service_complete",
            int(params.get("abandonment_code", 4)): "abandon",
        }
        event_log = [
            {
                "time": float(time),
                "kind": kind_map.get(int(kind), "other"),
                "entity_id": f"agent-{int(entity)}",
                "route": str(int(route)) if int(route) >= 0 else None,
            }
            for time, kind, entity, route in zip(times, kinds, entities, routes, strict=True)
        ]
        estimate = estimate_queue_mle(event_log)
        return {
            "result": {
                "arrival_rate": estimate.arrival_rate,
                "service_rate": estimate.service_rate,
                "abandonment_rate": estimate.abandonment_rate,
                "observation_window": estimate.observation_window,
                "n_arrivals": estimate.n_arrivals,
                "n_service_completions": estimate.n_service_completions,
                "n_abandonments": estimate.n_abandonments,
                "routing_probabilities": estimate.routing_probabilities,
            }
        }


@foundry_method(
    namespace="simulation.coupled_policy",
    version="1.0.0",
    tags={"simulation", "inference", "smm", "structural", "coupled"},
)
class CoupledSMMEstimator:
    """Grid-search SMM adapter for coupled DES/ABM summaries."""

    method_kind: ClassVar[MethodKind] = MethodKind.SIMULATION
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STRICT_CPU
    runtime_stack: ClassVar[tuple[str, ...]] = ("jax", "numpy")
    method_family: ClassVar[str] = "simulation.coupled_policy"

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="smm",
        namespace="",
        version="0.0.0",
        input_slots=CoupledPolicySimulationEstimator.signature.input_slots
        | frozenset(
            {
                SlotSpec(
                    "observed_moments",
                    SlotType.VECTOR,
                    Unit("moment", "value"),
                    shape=("n_moments",),
                ),
            }
        ),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(
                name="moment_names",
                default=("completed_count", "final_queue_length"),
                is_static=True,
            ),
            ParameterSpec(name="service_rate_grid", default=(0.5, 1.0, 2.0), is_static=True),
            ParameterSpec(name="benefit_amount_grid", default=(0.0,), is_static=True),
            ParameterSpec(name="seeds", default=(0,), is_static=True),
            ParameterSpec(name="n_steps", default=12, is_static=True),
            ParameterSpec(name="capacity", default=None),
            ParameterSpec(name="delta_a_max", default=1.0),
        ),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.JAX,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Summary-based SMM/indirect-inference adapter for coupled DES+ABM outputs.",
        tags=frozenset({"simulation", "inference", "smm", "structural", "coupled"}),
        when_to_use="Behavioral and operational channels are jointly calibrated from moments.",
        citations=(
            "McFadden, D. (1989). A method of simulated moments for estimation of discrete response models without numerical integration. Econometrica.",
            "Gourieroux, C., Monfort, A., and Renault, E. (1993). Indirect inference. Journal of Applied Econometrics.",
        ),
        output_interpretation=(
            "Best comparable grid point, fitted moments with repeat denominators, required-set "
            "loss, and the evaluated surface; non-required moments are diagnostic-only, and "
            "no-comparable candidates are blocked rather than selecting the first point."
        ),
    )

    @staticmethod
    def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        from polisyos.foundry.coupling.estimation import calibrate_coupled_smm

        moment_names = _metric_names(
            params,
            ("completed_count", "final_queue_length"),
            parameter_name="moment_names",
        )
        if not moment_names or any(not name for name in moment_names):
            raise ValueError("moment_names must not be empty")
        if len(set(moment_names)) != len(moment_names):
            raise ValueError("moment_names must be unique")
        observed_values = _vector(state, "observed_moments")
        if observed_values.shape[0] != len(moment_names):
            raise ValueError("observed_moments length must match moment_names")
        observed = dict(zip(moment_names, (float(item) for item in observed_values), strict=True))
        seeds = tuple(int(seed) for seed in params.get("seeds", (0,)))
        grid = {
            "service_rate": tuple(float(item) for item in params.get("service_rate_grid", (1.0,))),
            "benefit_amount": tuple(
                float(item) for item in params.get("benefit_amount_grid", (0.0,))
            ),
        }

        def runner(candidate: Mapping[str, float], seed: int | None) -> Mapping[str, float]:
            run_params = {
                **dict(params),
                "service_rate": candidate["service_rate"],
                "benefit_amount": candidate["benefit_amount"],
                "seed": 0 if seed is None else int(seed),
            }
            result = _run_coupled_policy(state, run_params)
            return {
                **result["summary"],
                **{key: float(result[key]) for key in observed if key in result},
            }

        result = calibrate_coupled_smm(grid, runner, observed, seeds=seeds)
        return {
            "result": {
                "best_params": result.best_params,
                "best_loss": result.best_loss,
                "fitted_summary": result.fitted_summary,
                "fitted_moment_counts": result.fitted_moment_counts,
                "fitted_repeat_denominator": result.fitted_repeat_denominator,
                "required_moments": result.required_moments,
                "comparison_basis": result.comparison_basis,
                "optional_moment_status": result.optional_moment_status,
                "observed_summary": result.observed_summary,
                "evaluated": list(result.evaluated),
                "comparison_status": result.comparison_status,
                "status": result.status,
            }
        }


@foundry_method(
    namespace="simulation.coupled_policy",
    version="1.0.0",
    tags={"simulation", "filtering", "particle-filter", "structural", "coupled"},
)
class CoupledQueueParticleFilterEstimator:
    """Sequential hidden queue-length filter for coupled DES/ABM monitoring."""

    method_kind: ClassVar[MethodKind] = MethodKind.SIMULATION
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STATISTICAL
    runtime_stack: ClassVar[tuple[str, ...]] = ("numpy",)
    method_family: ClassVar[str] = "simulation.coupled_policy"

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="particle_filter",
        namespace="",
        version="0.0.0",
        input_slots=frozenset(
            {
                SlotSpec(
                    "observed_queue_lengths",
                    SlotType.VECTOR,
                    Unit("queue", "count"),
                    shape=("n_periods",),
                ),
            }
        ),
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(name="arrival_rate", default=1.0),
            ParameterSpec(name="service_rate", default=1.0),
            ParameterSpec(name="observation_std", default=1.0),
            ParameterSpec(name="n_particles", default=256, is_static=True),
            ParameterSpec(name="seed", default=0, is_static=True),
        ),
        fidelity=FidelityLevel.MEDIUM,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.NUMPY,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Bootstrap particle filter for latent queue pressure under noisy observations.",
        tags=frozenset({"simulation", "filtering", "particle-filter", "structural", "coupled"}),
        when_to_use="Streaming queue counts are noisy or partially observed.",
        output_interpretation="Filtered mean/std and effective sample size per period.",
    )

    @staticmethod
    def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        from polisyos.foundry.coupling.estimation import filter_queue_counts

        result = filter_queue_counts(
            _vector(state, "observed_queue_lengths"),
            arrival_rate=float(params.get("arrival_rate", 1.0)),
            service_rate=float(params.get("service_rate", 1.0)),
            observation_std=float(params.get("observation_std", 1.0)),
            n_particles=int(params.get("n_particles", 256)),
            seed=int(params.get("seed", 0)),
        )
        return {
            "result": {
                "filtered_mean": list(result.filtered_mean),
                "filtered_std": list(result.filtered_std),
                "effective_sample_size": list(result.effective_sample_size),
                "log_likelihood": result.log_likelihood,
            }
        }


@foundry_method(
    namespace="simulation.coupled_policy",
    version="1.0.0",
    tags={"simulation", "monte-carlo", "policy-effect", "structural", "coupled"},
)
class CoupledPairedMonteCarloEstimator:
    """Common-random-number policy effect adapter for coupled simulations."""

    method_kind: ClassVar[MethodKind] = MethodKind.SIMULATION
    determinism_tier: ClassVar[DeterminismTier] = DeterminismTier.STATISTICAL
    runtime_stack: ClassVar[tuple[str, ...]] = ("jax", "numpy")
    method_family: ClassVar[str] = "simulation.coupled_policy"

    signature: ClassVar[MethodSignature] = MethodSignature(
        name="paired_mc",
        namespace="",
        version="0.0.0",
        input_slots=CoupledPolicySimulationEstimator.signature.input_slots,
        output_slots=_result_slot(),
        parameters=(
            ParameterSpec(
                name="metric_names",
                default=("completed_count", "final_queue_length"),
                is_static=True,
            ),
            ParameterSpec(name="n_replications", default=16, is_static=True),
            ParameterSpec(name="seed", default=0, is_static=True),
            ParameterSpec(name="baseline_benefit_amount", default=0.0),
            ParameterSpec(name="policy_benefit_amount", default=0.0),
            ParameterSpec(name="service_rate", default=1.0),
            ParameterSpec(name="capacity", default=None),
            ParameterSpec(name="n_steps", default=12, is_static=True),
            ParameterSpec(name="delta_a_max", default=1.0),
        ),
        fidelity=FidelityLevel.HIGH,
        complexity=ComplexityClass.O_N2,
        backend=ComputeBackend.JAX,
        supports_jit=False,
        supports_vmap=False,
        supports_grad=False,
    )

    metadata: ClassVar[MethodMetadata] = MethodMetadata(
        description="Paired Monte Carlo policy-effect estimates for coupled DES+ABM outputs.",
        tags=frozenset({"simulation", "monte-carlo", "policy-effect", "structural", "coupled"}),
        when_to_use="Compare policy scenarios while holding simulator random streams fixed.",
        citations=(
            "Glasserman, P. (2004). Monte Carlo Methods in Financial Engineering. Springer.",
            "Asmussen, S. and Glynn, P. W. (2007). Stochastic Simulation: Algorithms and Analysis. Springer.",
        ),
        output_interpretation=(
            "Mean paired differences and standard errors for requested metrics. "
            "A one-replication standard error is null with status "
            "standard_error_not_estimated; numeric standard errors require at least two."
        ),
    )

    @staticmethod
    def pure_step(state: Mapping[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        from polisyos.foundry.coupling.estimation import paired_monte_carlo_effect

        metric_names = _metric_names(
            params,
            ("completed_count", "final_queue_length"),
        )
        n_replications = max(int(params.get("n_replications", 16)), 1)
        seed0 = int(params.get("seed", 0))
        seeds = tuple(seed0 + idx for idx in range(n_replications))

        def metric_projection(result: Mapping[str, Any]) -> dict[str, float]:
            summary = result.get("summary", {})
            projected: dict[str, float] = {}
            for name in metric_names:
                if name in result:
                    projected[name] = float(result[name])
                elif isinstance(summary, Mapping) and name in summary:
                    projected[name] = float(summary[name])
            return projected

        baseline_benefit = float(params.get("baseline_benefit_amount", 0.0))
        policy_benefit = float(params.get("policy_benefit_amount", 0.0))
        result = paired_monte_carlo_effect(
            lambda seed: metric_projection(
                _run_coupled_policy(state, params, seed=seed, benefit_amount=baseline_benefit)
            ),
            lambda seed: metric_projection(
                _run_coupled_policy(state, params, seed=seed, benefit_amount=policy_benefit)
            ),
            seeds=seeds,
            metric_names=metric_names,
        )
        result.validate()
        return {
            "result": {
                "mean_effects": result.mean_effects,
                "standard_errors": result.standard_errors,
                "standard_error_status": result.standard_error_status,
                "paired_differences": list(result.paired_differences),
                "n_replications": result.n_replications,
            }
        }


__all__ = [
    "CoupledPairedMonteCarloEstimator",
    "CoupledPolicySimulationEstimator",
    "CoupledQueueMLEEstimator",
    "CoupledQueueParticleFilterEstimator",
    "CoupledSMMEstimator",
    "validate_coupled_policy_inputs",
]
