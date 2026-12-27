from __future__ import annotations

import json
from itertools import permutations

import numpy as np
import pytest

from polisyos.ir.analytics.phase4_dynamics import verify_strangle_receipt


def test_coupled_policy_simulation_is_registered(isolated_registry) -> None:
    method = isolated_registry.get("simulation.coupled_policy.des_abm@1.0.0")

    assert method is not None
    assert isolated_registry.get("simulation.coupled_policy.queue_mle@1.0.0") is not None
    assert isolated_registry.get("simulation.coupled_policy.smm@1.0.0") is not None
    assert isolated_registry.get("simulation.coupled_policy.particle_filter@1.0.0") is not None
    assert isolated_registry.get("simulation.coupled_policy.paired_mc@1.0.0") is not None


def test_coupled_policy_simulation_runs_des_abm_feedback(isolated_registry) -> None:
    method = isolated_registry.get("simulation.coupled_policy.des_abm@1.0.0")
    state = {
        "initial_income": np.asarray([0.0, 0.0]),
        "initial_savings": np.asarray([0.0, 0.0]),
        "is_employed": np.asarray([0.0, 0.0]),
        "risk_aversion": np.asarray([0.1, 0.9]),
    }

    result = method.pure_step(
        state,
        {
            "n_steps": 2,
            "service_rate": 1.0,
            "capacity": 10,
            "benefit_amount": 50.0,
            "seed": 0,
        },
    )["result"]

    assert result["final_queue_length"] == 1.0
    assert result["completed_count"] == 1
    assert result["final_savings"] == [0.0, 50.0]
    assert result["summary"]["final_mean_savings"] == 25.0
    assert result["abm_result"]["identifiability_certificate"]["status"] == "not_available"
    assert result["abm_result"]["bifurcation_report"]["status"] == "not_available"
    assert "phase4_abm_result_stub" not in json.dumps(result["abm_result"])
    receipt_note = next(
        note for note in result["abm_result"]["notes"] if note.startswith("strangle_receipt:")
    )
    payload = dict(result)
    payload.pop("abm_result")
    diagnostics = {
        "method_id": "simulation.coupled_policy.des_abm",
        "horizon": 2,
        "diagnostic_source": "CoupledPolicySimulationEstimator.pure_step",
        "summary_keys": sorted(str(key) for key in result["summary"]),
    }
    verify_strangle_receipt(
        receipt_note.removeprefix("strangle_receipt:"),
        method_id="simulation.coupled_policy.des_abm",
        horizon=2,
        payload=payload,
        diagnostics=diagnostics,
    )


def test_registered_candidate_queue_is_consumed_through_jax_dispatch(isolated_registry) -> None:
    """The selected registered simulator carries candidate order through dispatch."""
    from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
    from polisyos.foundry.methods.base import ComputeBackend

    method = isolated_registry.get("simulation.coupled_policy.des_abm@1.0.0")
    assert method is not None
    dispatcher = MethodDispatcher(enable_runtime_selection=False)
    operations = ("entry", "review", "service_release")
    params = {
        "candidate_operation_order": operations,
        "candidate_eligibility_rule": "all_currently_queued",
        "candidate_eligible_agent_slots": None,
        "capacity": 6,
        "benefit_amount": 10.0,
        "service_rate": 1.0,
        "n_steps": 12,
    }
    for order in permutations(operations):
        result = dispatcher.dispatch(
            method_class=method,
            signature=method.signature,
            state=_candidate_queue_state(9),
            params={**params, "candidate_operation_order": order},
            seed=23,
        )
        assert result.reproducibility.backend is ComputeBackend.JAX
        assert result.reproducibility.seed == 23
        observed = result.slot_outputs["result"]
        execution = observed["candidate_execution"]
        assert execution["input_parameters"]["seed"] == 23
        assert execution["operation_order"] == list(order)
        assert execution["final_agent_status"] == _candidate_queue_oracle(
            trace=execution["stages"], agent_count=9, capacity=6, eligible_slots=None
        )
        assert observed["admitted_count"] == 6
        assert observed["rejected_count"] == 3
        assert observed["completed_count"] == (6 if order == operations else 0)
    for invalid in (True, 6.5):
        with pytest.raises(
            ValueError, match="candidate_queue_capacity_must_be_an_in_range_integer"
        ):
            dispatcher.dispatch(
                method_class=method,
                signature=method.signature,
                state=_candidate_queue_state(9),
                params={**params, "capacity": invalid},
                seed=23,
            )


def _candidate_queue_state(agent_count: int) -> dict[str, np.ndarray]:
    """Build equal-priority unemployed slots for a controlled candidate run."""
    return {
        "initial_income": np.zeros(agent_count),
        "initial_savings": np.zeros(agent_count),
        "is_employed": np.zeros(agent_count),
        "risk_aversion": np.full(agent_count, 0.5),
    }


def _candidate_queue_oracle(
    *,
    trace: list[dict[str, object]],
    agent_count: int,
    capacity: int,
    eligible_slots: tuple[int, ...] | None,
) -> list[str]:
    """Replay lifecycle transitions per slot independently of the DES result."""
    status = ["not_entered"] * agent_count
    reviewed_slots: tuple[int, ...] | None = None
    release_slots: tuple[int, ...] = ()
    release_time: float | None = None
    for stage in trace:
        stage_input = stage["input"]
        assert isinstance(stage_input, dict)
        assert stage["status_before"] == status
        operation = stage_input["operation"]
        if operation == "entry":
            status = ["queued" if slot < capacity else "rejected" for slot in range(agent_count)]
        elif operation == "review":
            observed = tuple(slot for slot, value in enumerate(status) if value == "queued")
            reviewed_slots = (
                observed
                if eligible_slots is None
                else tuple(slot for slot in observed if slot in set(eligible_slots))
            )
        elif operation == "service_release":
            waiting = {slot for slot, value in enumerate(status) if value == "queued"}
            release_slots = tuple(slot for slot in (reviewed_slots or ()) if slot in waiting)
            release_time = float(stage["time_after"])
        elif operation != "idle":
            raise AssertionError(f"unknown candidate operation {operation!r}")

        if release_time is not None:
            elapsed = max(float(stage["time_after"]) - release_time, 0.0)
            for order, slot in enumerate(release_slots):
                if elapsed >= order + 1:
                    status[slot] = "completed"
                elif elapsed >= order:
                    status[slot] = "in_service"
                else:
                    status[slot] = "queued"
        assert stage["status_after"] == status
    return status


def test_coupled_candidate_queue_replays_all_operation_orders_and_capacity(
    isolated_registry,
) -> None:
    """Entry, review, and release must compose through the registered DES producer."""
    method = isolated_registry.get("simulation.coupled_policy.des_abm@1.0.0")
    assert method is not None
    operations = ("entry", "review", "service_release")
    for capacity in (9, 6):
        for order in permutations(operations):
            result = method.pure_step(
                _candidate_queue_state(9),
                {
                    "candidate_operation_order": order,
                    "candidate_eligibility_rule": "all_currently_queued",
                    "candidate_eligible_agent_slots": None,
                    "capacity": capacity,
                    "benefit_amount": 10.0,
                    "service_rate": 1.0,
                    "n_steps": 12,
                    "seed": 0,
                },
            )["result"]
            execution = result["candidate_execution"]
            trace = execution["stages"]
            assert len(trace) == 12
            assert [stage["input"]["operation"] for stage in trace[:3]] == list(order)
            assert all(stage["input"]["operation"] == "idle" for stage in trace[3:])
            final_status = _candidate_queue_oracle(
                trace=trace,
                agent_count=9,
                capacity=capacity,
                eligible_slots=None,
            )
            expected_completed = capacity if order == operations else 0
            assert sum(value == "completed" for value in final_status) == expected_completed
            assert execution["final_agent_status"] == final_status
            assert result["admitted_count"] == capacity
            assert result["rejected_count"] == 9 - capacity
            assert result["completed_count"] == expected_completed
            entry_trace = next(stage for stage in trace if stage["input"]["operation"] == "entry")
            assert (
                sum(
                    message["kind"] == "queue_admit"
                    for message in entry_trace["messages_from_queue"]
                )
                == capacity
            )
            assert sum(
                message["kind"] == "queue_reject" for message in entry_trace["messages_from_queue"]
            ) == (9 - capacity)
            review_trace = next(stage for stage in trace if stage["input"]["operation"] == "review")
            expected_reviewed = (
                list(range(capacity)) if order.index("entry") < order.index("review") else []
            )
            assert review_trace["input"]["queued_agent_slots_at_review"] == expected_reviewed
            release_trace = next(
                stage for stage in trace if stage["input"]["operation"] == "service_release"
            )
            expected_released = (
                expected_reviewed if order.index("review") < order.index("service_release") else []
            )
            assert release_trace["input"]["released_agent_slots"] == expected_released
            release_messages = [
                message
                for message in release_trace["messages_to_queue"]
                if message["kind"] == "eligibility_update"
            ]
            assert [message["entity_id"] for message in release_messages] == [
                f"agent-{slot}" for slot in expected_released
            ]
            assert all(
                message["source"] == "policy"
                and message["target"] == "des"
                and message["payload"] == {"eligible": True}
                for message in release_messages
            )
            assert execution["input_parameters"]["capacity"] == capacity
            assert execution["input_parameters"]["service_rate"] == 1.0
            assert execution["input_parameters"]["n_steps"] == 12
            payload = dict(result)
            receipt = payload.pop("abm_result")
            note = next(item for item in receipt["notes"] if item.startswith("strangle_receipt:"))
            diagnostics = {
                "method_id": "simulation.coupled_policy.des_abm",
                "horizon": 12,
                "diagnostic_source": "CoupledPolicySimulationEstimator.pure_step",
                "summary_keys": sorted(str(key) for key in result["summary"]),
            }
            verify_strangle_receipt(
                note.removeprefix("strangle_receipt:"),
                method_id="simulation.coupled_policy.des_abm",
                horizon=12,
                payload=payload,
                diagnostics=diagnostics,
            )


def test_coupled_candidate_queue_reviews_only_explicitly_selected_slots(
    isolated_registry,
) -> None:
    method = isolated_registry.get("simulation.coupled_policy.des_abm@1.0.0")
    assert method is not None
    result = method.pure_step(
        _candidate_queue_state(9),
        {
            "candidate_operation_order": ("entry", "review", "service_release"),
            "candidate_eligibility_rule": "explicit_agent_slots",
            "candidate_eligible_agent_slots": [1, 2, 5],
            "capacity": 6,
            "benefit_amount": 10.0,
            "service_rate": 1.0,
            "n_steps": 12,
            "seed": 0,
        },
    )["result"]

    execution = result["candidate_execution"]
    review = execution["stages"][1]["input"]
    release = execution["stages"][2]["input"]
    assert review["queued_agent_slots_at_review"] == [0, 1, 2, 3, 4, 5]
    assert review["candidate_verified_agent_slots"] == [1, 2, 5]
    assert release["reviewed_agent_slots"] == [1, 2, 5]
    assert release["released_agent_slots"] == [1, 2, 5]
    assert all(
        message["source"] == "policy"
        for message in execution["stages"][2]["messages_to_queue"]
        if message["kind"] == "eligibility_update"
    )
    assert result["completed_count"] == 3
    assert execution["final_agent_status"] == [
        "queued",
        "completed",
        "completed",
        "queued",
        "queued",
        "completed",
        "rejected",
        "rejected",
        "rejected",
    ]


def test_coupled_candidate_queue_preserves_subset_on_smaller_group(isolated_registry) -> None:
    method = isolated_registry.get("simulation.coupled_policy.des_abm@1.0.0")
    assert method is not None
    result = method.pure_step(
        _candidate_queue_state(5),
        {
            "candidate_operation_order": ("entry", "review", "service_release"),
            "candidate_eligibility_rule": "explicit_agent_slots",
            "candidate_eligible_agent_slots": [1, 3],
            "capacity": 4,
            "benefit_amount": 10.0,
            "service_rate": 1.0,
            "n_steps": 5,
            "seed": 0,
        },
    )["result"]

    execution = result["candidate_execution"]
    assert _candidate_queue_oracle(
        trace=execution["stages"], agent_count=5, capacity=4, eligible_slots=(1, 3)
    ) == ["queued", "completed", "queued", "completed", "rejected"]
    assert result["admitted_count"] == 4
    assert result["rejected_count"] == 1
    assert result["completed_count"] == 2
    assert result["final_queue_length"] == 2.0


def test_coupled_candidate_queue_rejects_untyped_or_unbounded_schedule_inputs(
    isolated_registry,
) -> None:
    method = isolated_registry.get("simulation.coupled_policy.des_abm@1.0.0")
    assert method is not None
    state = _candidate_queue_state(2)
    base = {
        "candidate_operation_order": ("entry", "review", "service_release"),
        "candidate_eligibility_rule": "all_currently_queued",
        "n_steps": 4,
    }
    invalid_params = (
        {**base, "candidate_operation_order": None},
        {**base, "candidate_operation_order": ("entry", "review", "review")},
        {**base, "candidate_eligibility_rule": None},
        {**base, "candidate_eligibility_rule": []},
        {
            **base,
            "candidate_eligibility_rule": "explicit_agent_slots",
            "candidate_eligible_agent_slots": [True],
        },
        {
            **base,
            "candidate_eligibility_rule": "explicit_agent_slots",
            "candidate_eligible_agent_slots": [2],
        },
        {**base, "n_steps": True},
        {**base, "n_steps": 2},
        {**base, "n_steps": 257},
        {**base, "capacity": True},
        {**base, "capacity": 1.0},
        {**base, "capacity": 3},
        {**base, "initial_queue_length": 1.0},
    )
    for params in invalid_params:
        with pytest.raises(ValueError):
            method.pure_step(state, params)


def test_coupled_candidate_queue_rejects_calendar_rates_outside_float32_resolution(
    isolated_registry,
) -> None:
    method = isolated_registry.get("simulation.coupled_policy.des_abm@1.0.0")
    assert method is not None
    base = {
        "candidate_operation_order": ("entry", "review", "service_release"),
        "candidate_eligibility_rule": "all_currently_queued",
        "n_steps": 12,
        "capacity": 9,
    }
    for field in ("service_rate", "delta_a_max"):
        with pytest.raises(
            ValueError,
            match="candidate_queue_calendar_rate_below_float32_resolution",
        ):
            method.pure_step(_candidate_queue_state(9), {**base, field: 1e-60})
        with pytest.raises(
            ValueError,
            match="candidate_queue_calendar_budget_not_float32_representable",
        ):
            method.pure_step(_candidate_queue_state(9), {**base, field: 1e60})


def test_coupled_queue_mle_method_estimates_local_rates(isolated_registry) -> None:
    method = isolated_registry.get("simulation.coupled_policy.queue_mle@1.0.0")

    result = method.pure_step(
        {
            "event_times": np.asarray([0.0, 1.0, 3.0, 4.0]),
            "event_kind_codes": np.asarray([1, 2, 3, 4]),
            "event_entity_codes": np.asarray([0, 0, 0, 1]),
        },
        {},
    )["result"]

    assert result["n_arrivals"] == 1
    assert result["n_service_completions"] == 1
    assert result["service_rate"] == 0.5


def test_coupled_smm_method_selects_best_grid_point(isolated_registry) -> None:
    method = isolated_registry.get("simulation.coupled_policy.smm@1.0.0")
    state = {
        "initial_income": np.asarray([0.0, 0.0]),
        "initial_savings": np.asarray([0.0, 0.0]),
        "is_employed": np.asarray([0.0, 0.0]),
        "risk_aversion": np.asarray([0.1, 0.9]),
        "observed_moments": np.asarray([1.0, 0.0]),
    }

    result = method.pure_step(
        state,
        {
            "moment_names": ("completed_count", "final_mean_savings"),
            "service_rate_grid": (0.5, 1.0),
            "benefit_amount_grid": (0.0,),
            "n_steps": 2,
            "capacity": 10,
            "seeds": (0,),
        },
    )["result"]

    assert result["best_params"]["service_rate"] == 1.0
    assert result["best_loss"] == 0.0
    permuted = method.pure_step(
        {**state, "observed_moments": state["observed_moments"][::-1]},
        {
            "moment_names": ("final_mean_savings", "completed_count"),
            "service_rate_grid": (0.5, 1.0),
            "benefit_amount_grid": (0.0,),
            "n_steps": 2,
            "capacity": 10,
            "seeds": (0,),
        },
    )["result"]
    assert permuted["best_params"] == result["best_params"]
    assert permuted["best_loss"] == result["best_loss"]
    assert permuted["fitted_summary"] == result["fitted_summary"]
    assert permuted["fitted_moment_counts"] == result["fitted_moment_counts"]
    assert [item["loss"] for item in permuted["evaluated"]] == [
        item["loss"] for item in result["evaluated"]
    ]


def test_particle_filter_and_paired_mc_methods_run(isolated_registry) -> None:
    particle = isolated_registry.get("simulation.coupled_policy.particle_filter@1.0.0")
    filtered = particle.pure_step(
        {"observed_queue_lengths": np.asarray([0.0, 1.0, 1.0])},
        {"arrival_rate": 1.0, "service_rate": 0.5, "n_particles": 32, "seed": 3},
    )["result"]

    assert len(filtered["filtered_mean"]) == 3
    assert np.isfinite(filtered["log_likelihood"])

    paired = isolated_registry.get("simulation.coupled_policy.paired_mc@1.0.0")
    result = paired.pure_step(
        {
            "initial_income": np.asarray([0.0, 0.0]),
            "initial_savings": np.asarray([0.0, 0.0]),
            "is_employed": np.asarray([0.0, 0.0]),
            "risk_aversion": np.asarray([0.1, 0.9]),
        },
        {
            "metric_names": ("final_mean_savings",),
            "n_replications": 3,
            "n_steps": 2,
            "capacity": 10,
            "baseline_benefit_amount": 0.0,
            "policy_benefit_amount": 50.0,
        },
    )["result"]

    assert result["mean_effects"]["final_mean_savings"] == 25.0
    assert result["standard_errors"]["final_mean_savings"] == 0.0
    assert result["standard_error_status"]["final_mean_savings"] == "estimated"

    one_draw = paired.pure_step(
        {
            "initial_income": np.asarray([0.0, 0.0]),
            "initial_savings": np.asarray([0.0, 0.0]),
            "is_employed": np.asarray([0.0, 0.0]),
            "risk_aversion": np.asarray([0.1, 0.9]),
        },
        {
            "metric_names": ("final_mean_savings",),
            "n_replications": 1,
            "n_steps": 2,
            "capacity": 10,
            "baseline_benefit_amount": 0.0,
            "policy_benefit_amount": 50.0,
        },
    )["result"]
    assert one_draw["standard_errors"]["final_mean_savings"] is None
    assert one_draw["standard_error_status"]["final_mean_savings"] == (
        "standard_error_not_estimated"
    )


def test_coupled_smm_exposes_blocked_when_no_candidate_is_comparable(isolated_registry) -> None:
    method = isolated_registry.get("simulation.coupled_policy.smm@1.0.0")
    result = method.pure_step(
        {
            "initial_income": np.asarray([0.0, 0.0]),
            "initial_savings": np.asarray([0.0, 0.0]),
            "is_employed": np.asarray([0.0, 0.0]),
            "risk_aversion": np.asarray([0.1, 0.9]),
            "observed_moments": np.asarray([0.0]),
        },
        {
            "moment_names": ("missing_required_metric",),
            "service_rate_grid": (1.0,),
            "benefit_amount_grid": (0.0,),
            "seeds": (0,),
            "n_steps": 1,
        },
    )["result"]

    assert result["best_params"] is None
    assert result["comparison_status"] == "no_comparable"
    assert result["status"] == "blocked"


def test_coupled_smm_serializes_selected_repeat_denominators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The native method output binds fitted means to their counts and comparison basis."""
    import polisyos.foundry.methods.catalog.simulation.coupled as coupled_module

    def fake_run_coupled_policy(
        state: dict[str, object], params: dict[str, object]
    ) -> dict[str, dict[str, float]]:
        del state
        summary = {"required": 0.0}
        if params["seed"] == 11:
            summary["diagnostic_only_signal"] = 1.0
        return {"summary": summary}

    monkeypatch.setattr(coupled_module, "_run_coupled_policy", fake_run_coupled_policy)
    output = coupled_module.CoupledSMMEstimator.pure_step(
        {"observed_moments": np.asarray([0.0])},
        {
            "moment_names": ("required",),
            "service_rate_grid": (1.0,),
            "benefit_amount_grid": (0.0,),
            "seeds": (11, 13, 17),
        },
    )["result"]
    selected = output["evaluated"][0]

    assert output["fitted_summary"] == selected["summary"]
    assert output["fitted_moment_counts"] == selected["moment_counts"]
    assert output["fitted_moment_counts"] == {"diagnostic_only_signal": 1, "required": 3}
    assert output["fitted_repeat_denominator"] == 3
    assert output["required_moments"] == ("required",)
    assert output["comparison_basis"] == "required_moments_only"
    assert output["optional_moment_status"] == "diagnostic_only"
    assert selected["diagnostic_only_moments"] == ("diagnostic_only_signal",)


def test_coupled_smm_blocks_unobserved_wait_but_keeps_observed_zero_count() -> None:
    from polisyos.foundry.methods.catalog.simulation.coupled import CoupledSMMEstimator

    state = {
        "initial_income": np.asarray([0.0, 0.0]),
        "initial_savings": np.asarray([0.0, 0.0]),
        "is_employed": np.asarray([0.0, 0.0]),
        "risk_aversion": np.asarray([0.1, 0.9]),
        "observed_moments": np.asarray([0.0]),
    }
    common = {
        "service_rate_grid": (1.0,),
        "benefit_amount_grid": (0.0,),
        "capacity": 10,
        "seeds": (0,),
    }
    missing_wait = CoupledSMMEstimator.pure_step(
        state, {**common, "moment_names": ("mean_wait",), "n_steps": 1}
    )["result"]
    assert missing_wait["status"] == "blocked"
    assert missing_wait["comparison_status"] == "no_comparable"
    assert missing_wait["best_params"] is None
    assert missing_wait["evaluated"][0]["missing_moments"] == ("mean_wait",)

    observed_zero_count = CoupledSMMEstimator.pure_step(
        state, {**common, "moment_names": ("completed_count",), "n_steps": 1}
    )["result"]
    assert observed_zero_count["status"] == "ready"
    assert observed_zero_count["best_loss"] == 0.0
    assert observed_zero_count["fitted_summary"]["completed_count"] == 0.0


def test_coupled_queue_mle_method_requires_exposure_and_preserves_zero_arrivals() -> None:
    from polisyos.foundry.methods.catalog.simulation.coupled import CoupledQueueMLEEstimator

    with pytest.raises(ValueError, match="event_log must not be empty"):
        CoupledQueueMLEEstimator.pure_step(
            {
                "event_times": np.asarray([], dtype=np.float64),
                "event_kind_codes": np.asarray([], dtype=np.int64),
            },
            {},
        )

    result = CoupledQueueMLEEstimator.pure_step(
        {
            "event_times": np.asarray([0.0, 1.0]),
            "event_kind_codes": np.asarray([2, 3]),
            "event_entity_codes": np.asarray([0, 0]),
        },
        {},
    )["result"]
    assert result["observation_window"] == 1.0
    assert result["n_arrivals"] == 0
    assert result["arrival_rate"] == 0.0


@pytest.mark.parametrize(
    "names", [("completed_count", "completed_count"), ("completed_count", " completed_count ")]
)
@pytest.mark.parametrize("observations", [(0.0, 100.0), (100.0, 0.0)])
def test_coupled_smm_rejects_duplicate_effective_moments_before_work(
    monkeypatch: pytest.MonkeyPatch,
    names: tuple[str, str],
    observations: tuple[float, float],
) -> None:
    import polisyos.foundry.methods.catalog.simulation.coupled as module

    calls = []

    def observe(*args, **kwargs):
        calls.append((args, kwargs))
        return {"summary": {"completed_count": 0.0}}

    monkeypatch.setattr(module, "_run_coupled_policy", observe)
    with pytest.raises(ValueError, match="moment_names must be unique"):
        module.CoupledSMMEstimator.pure_step(
            {"observed_moments": np.asarray(observations)},
            {
                "moment_names": names,
                "service_rate_grid": (1.0,),
                "benefit_amount_grid": (0.0,),
                "seeds": (0,),
            },
        )
    assert calls == []


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ({}, "initial_income is required"),
        ({"initial_income": [[0.0]]}, "initial_income must be a 1D vector"),
        ({"initial_income": [float("nan")]}, "initial_income must be finite"),
        (
            {"initial_income": [0.0], "initial_savings": [0.0, 0.0]},
            "initial_savings must have shape",
        ),
        ({"initial_income": [0.0], "risk_aversion": [float("inf")]}, "risk_aversion.*finite"),
    ],
)
def test_coupled_shared_preflight_refuses_invalid_vector_contract(
    state: dict[str, object], reason: str
) -> None:
    from polisyos.foundry.methods.catalog.simulation import validate_coupled_policy_inputs

    with pytest.raises(ValueError, match=reason):
        validate_coupled_policy_inputs(state)


@pytest.mark.parametrize("income", [[], [0.0, 1.0]])
def test_coupled_shared_preflight_preserves_legal_defaults(income: list[float]) -> None:
    from polisyos.foundry.methods.catalog.simulation import validate_coupled_policy_inputs

    validate_coupled_policy_inputs({"initial_income": income})
    validate_coupled_policy_inputs(
        {
            "initial_income": income,
            "initial_savings": [0.0] * len(income),
            "is_employed": [0.0] * len(income),
            "risk_aversion": [0.5] * len(income),
        }
    )


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_coupled_required_vector_refuses_nonfinite_before_native_work(value: float) -> None:
    from polisyos.foundry.methods.catalog.simulation.coupled import _vector

    with pytest.raises(ValueError, match="initial_income.*finite"):
        _vector({"initial_income": [value]}, "initial_income")


def test_coupled_paired_adapter_revalidates_mutated_typed_estimate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polisyos.foundry.coupling.estimation as estimation
    from polisyos.foundry.methods.catalog.simulation.coupled import (
        CoupledPairedMonteCarloEstimator,
    )

    result = estimation.PairedMonteCarloResult(
        mean_effects={"value": 2.0},
        standard_errors={"value": 1.0},
        standard_error_status={"value": "estimated"},
        paired_differences=({"value": 1.0}, {"value": 3.0}),
        n_replications=2,
    )
    result.standard_errors["value"] = float("nan")
    monkeypatch.setattr(estimation, "paired_monte_carlo_effect", lambda *args, **kwargs: result)
    with pytest.raises(ValueError, match="finite"):
        CoupledPairedMonteCarloEstimator.pure_step(
            {}, {"metric_names": ("value",), "n_replications": 2}
        )
