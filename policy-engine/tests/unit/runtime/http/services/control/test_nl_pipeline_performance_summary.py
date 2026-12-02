"""Exercise observed NL phase timing and recorded budget coverage."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.run.context import RunContext
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.services.control.nl_pipeline import (
    _build_run_performance_summary,
    _observed_step_provider_latency_ms,
)
from polisyos.runtime.http.services.debug import _agent_steps_from_timeline
from tests._helpers.runtime_http import _finalize_fixture_run, _put_json, _record_fixture_owner


def _mixed_budget_variants() -> list[dict[str, Any]]:
    return [
        {
            "status": "completed",
            "latency_ms": 0.0,
            "total_tokens": 8,
            "cost_usd": 0.25,
            "steps": [
                {
                    "action": "create_problem_frame",
                    "latency_ms": None,
                    "observed_duration_ms": 0,
                },
                {
                    "action": "extract_data_needs",
                    "latency_ms": 0,
                    "provider_latency_ms": 0,
                    "observed_duration_ms": 30_001.0,
                },
                {"action": "resolve_data_needs", "latency_ms": 50_000},
            ],
            "retrieval_phase_durations": {"discover": 20_001, "quality": 0.0},
        },
        {
            "status": "failed",
            "total_tokens": 3,
            "cost_usd": None,
            "steps": [
                {"action": "extract_data_needs"},
                {"action": "resolve_data_needs", "latency_ms": False},
            ],
            "retrieval_phase_durations": {"discover": None, "materialize": None},
        },
    ]


def test_performance_budget_preserves_measured_zero_and_incomplete_samples() -> None:
    summary = _build_run_performance_summary(_mixed_budget_variants())
    by_phase = {row["phase"]: row for row in summary["phase_budgets"]}

    missing = by_phase["nl_step.resolve_data_needs"]
    assert missing["status"] == "unknown"
    assert missing["sample_count"] == 2
    assert missing["measured_sample_count"] == 0
    assert "duration_ms" not in missing and "over_by_ms" not in missing

    complete_zero = by_phase["nl_step.create_problem_frame"]
    assert complete_zero["status"] == "within_budget"
    assert complete_zero["sample_count"] == complete_zero["measured_sample_count"] == 1
    assert complete_zero["duration_ms"] == complete_zero["over_by_ms"] == 0
    assert by_phase["retrieval.quality"]["duration_ms"] == 0

    for phase in ("nl_step.extract_data_needs", "retrieval.discover"):
        over_budget = by_phase[phase]
        assert over_budget["status"] == "over_budget"
        assert over_budget["sample_count"] == 2 and over_budget["measured_sample_count"] == 1
        assert "duration_ms" not in over_budget and "over_by_ms" not in over_budget

    llm = by_phase["llm.total"]
    assert llm["status"] == "unknown"
    assert llm["sample_count"] == 2 and llm["measured_sample_count"] == 1
    assert "duration_ms" not in llm and "latency_ms" not in summary["llm"]
    assert summary["llm"]["total_tokens"] == 11
    assert summary["llm"]["cost_usd"] is None
    assert summary["steps_by_action"]["extract_data_needs"] == {
        "count": 2,
        "latency_ms": None,
        "observed_duration_ms": None,
    }
    assert summary["steps_by_action"]["resolve_data_needs"]["observed_duration_ms"] is None
    assert summary["retrieval_phase_durations"]["discover"] is None
    assert summary["budget_summary"]["over_budget_count"] == 2
    assert summary["budget_summary"]["slowest_duration_ms"] is None


@pytest.mark.parametrize("duration", [True, -1, 0.5, float("inf"), float("nan"), "0"])
def test_performance_budget_withholds_invalid_duration(duration: object) -> None:
    summary = _build_run_performance_summary([{"latency_ms": duration}])
    (row,) = summary["phase_budgets"]
    assert row["status"] == "unknown"
    assert row["sample_count"] == 1 and row["measured_sample_count"] == 0
    assert "duration_ms" not in row and "latency_ms" not in summary["llm"]
    assert summary["budget_summary"]["slowest_duration_ms"] is None


def test_performance_budget_keeps_complete_variant_zero_and_exact_overage() -> None:
    summary = _build_run_performance_summary(
        [
            {
                "status": "completed",
                "latency_ms": 0.0,
                "retrieval_phase_durations": {"discover": 20_001.0, "resolve_fast_lane": 9},
            }
        ]
    )
    llm, discover, fast_lane = summary["phase_budgets"]
    assert llm["status"] == "within_budget"
    assert llm["duration_ms"] == summary["llm"]["latency_ms"] == 0
    assert discover["status"] == "over_budget"
    assert discover["duration_ms"] == 20_001 and discover["over_by_ms"] == 1
    assert fast_lane["duration_ms"] == 9
    assert fast_lane["status"] == "unknown" and fast_lane["budget_ms"] is None
    assert "over_by_ms" not in fast_lane
    assert summary["budget_summary"]["slowest_duration_ms"] == 20_001

    empty = _build_run_performance_summary([])
    assert empty["phase_budgets"] == []
    assert "latency_ms" not in empty["llm"]
    assert empty["budget_summary"]["slowest_duration_ms"] is None


def test_variant_budget_distinguishes_observed_zero_from_unstarted_guards() -> None:
    measured = {
        "status": "completed",
        "latency_ms": 0,
        "started_at": "2026-02-11T12:00:00Z",
        "finished_at": "2026-02-11T12:00:00Z",
    }
    skipped = {"status": "skipped_budget_guard", "latency_ms": 0, "total_tokens": 0}
    complete = _build_run_performance_summary([measured, skipped])
    (measured_row,) = complete["phase_budgets"]
    assert complete["variants"]["total"] == 2
    assert complete["variants"]["by_status"]["skipped_budget_guard"] == 1
    assert measured_row["sample_count"] == measured_row["measured_sample_count"] == 1
    assert measured_row["status"] == "within_budget" and measured_row["duration_ms"] == 0
    assert [row["latency_ms"] for row in complete["variant_rows"]] == [0, None]

    unknown = {"status": "skipped_budget_unknown", "latency_ms": 0, "total_tokens": 0}
    incomplete = _build_run_performance_summary([measured, unknown])
    (incomplete_row,) = incomplete["phase_budgets"]
    assert incomplete_row["sample_count"] == 2 and incomplete_row["measured_sample_count"] == 1
    assert incomplete_row["status"] == "unknown" and "duration_ms" not in incomplete_row
    assert "latency_ms" not in incomplete["llm"]
    assert [row["latency_ms"] for row in incomplete["variant_rows"]] == [0, None]


def test_provider_latency_requires_actual_measured_provider_calls() -> None:
    measured_zero = {"provider_call": True, "status": "success", "latency_ms": 0}
    measured_positive = {"provider_call": True, "status": "success", "latency_ms": 13}
    reuse = {"provider_call": False, "status": "cache_hit", "latency_ms": 7}
    unmeasured_failure = {"provider_call": True, "status": "error", "latency_ms": 0}
    invalid_success = {"provider_call": True, "status": "success", "latency_ms": False}

    assert _observed_step_provider_latency_ms([measured_zero, reuse]) == 0
    assert _observed_step_provider_latency_ms([measured_positive, measured_zero, reuse]) == 13
    assert _observed_step_provider_latency_ms([reuse]) is None
    assert _observed_step_provider_latency_ms([measured_positive, unmeasured_failure]) is None
    assert _observed_step_provider_latency_ms([invalid_success]) is None


def test_agent_trace_keeps_zero_latency_distinct_from_elapsed_time() -> None:
    step, fallback, malformed = _agent_steps_from_timeline(
        [
            SimpleNamespace(
                phase="scientist.agent.critic",
                event="approved",
                timestamp=None,
                metrics=metrics,
            )
            for metrics in (
                {"latency_ms": 0, "duration_ms": 17},
                {"duration_ms": 9},
                {"latency_ms": False, "observed_duration_ms": "invalid", "duration_ms": 17},
            )
        ],
        sensitive_keys=(),
    )

    assert (step.latency_ms, step.observed_duration_ms, step.provider_latency_ms) == (0, 17, None)
    assert (fallback.latency_ms, fallback.observed_duration_ms) == (9, 9)
    assert (malformed.latency_ms, malformed.observed_duration_ms) == (None, None)


def _read_selected_agents_pipeline(
    runtime_api_env: dict[str, Any],
    *,
    run_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    app = runtime_api_env["app"]
    runtime_context = app.state.runtime_api_ctx
    store = runtime_context.store
    tenant_id = runtime_api_env["tenant_a"]
    cell_id = runtime_api_env["cell_a"]
    registry_ref = runtime_api_env["registry_bundle_ref"]
    assert isinstance(registry_ref, ArtifactRef)

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        state_ref = _put_json(
            store,
            {
                "schema_version": "1.1",
                "run_id": run_id,
                "params": params,
            },
            kind="scientist.experiment_state",
            return_selected_profile=True,
        )
        assert isinstance(state_ref, ArtifactRef)
        run = RunContext.start(
            store=store,
            registry_bundle=registry_ref,
            run_dir=runtime_context.core_runs_root / run_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        run.add_output(state_ref)
        manifest_ref = _finalize_fixture_run(
            run,
            tenant_id=tenant_id,
            cell_id=cell_id,
            status="completed",
        )
        _record_fixture_owner(store, state_ref, manifest_ref, tenant_id=tenant_id, cell_id=cell_id)

    runtime_context.run_index.refresh(force=True)
    client = TestClient(app, raise_server_exceptions=True)
    try:
        response = client.get(f"/api/v1/runs/{run_id}/agents")
    finally:
        client.close()
    assert response.status_code == 200, response.text
    pipeline = response.json()["pipeline"]
    assert pipeline["run_id"] == run_id
    return pipeline


def test_fresh_agents_read_serves_selected_phase_budget_coverage(
    runtime_api_env: dict[str, Any],
) -> None:
    summary = _build_run_performance_summary(_mixed_budget_variants())
    pipeline = _read_selected_agents_pipeline(
        runtime_api_env,
        run_id="R_fg05_agent_phase_budget_coverage",
        params={"run_performance_summary": summary},
    )
    observed = pipeline["performance_summary"]
    for key in ("phase_budgets", "budget_summary", "steps_by_action", "retrieval_phase_durations"):
        assert observed[key] == summary[key]
    assert "latency_ms" not in observed["llm"]
    assert [row["latency_ms"] for row in observed["variant_rows"]] == [0, None]


def test_fresh_agents_read_preserves_scope_and_presence_of_selected_timing(
    runtime_api_env: dict[str, Any],
) -> None:
    pipeline = _read_selected_agents_pipeline(
        runtime_api_env,
        run_id="R_fg05_agents_observed_timing",
        params={
            "retrieval_telemetry": {
                "mode": "hybrid",
                "phases": [
                    {"phase": "resolve_fast_lane", "duration_ms": 9.0},
                    {"phase": "resolve_dataset_catalog", "duration_ms": 0},
                    {"phase": "discover_explore_lane"},
                    {"phase": "malformed_phase", "duration_ms": True},
                ],
            },
            "retrieval_phase_durations": {"discover_explore_lane": 123},
            "llm_model_variants": [
                {
                    "model_variant_id": "variant-current",
                    "steps": [
                        {
                            "agent": "drafter",
                            "action": "create_problem_frame",
                            "timestamp": "2026-02-11T12:00:00Z",
                            "latency_ms": 99,
                            "observed_duration_ms": 37,
                            "provider_latency_ms": 0,
                        },
                        {
                            "agent": "source_resolver",
                            "action": "discover_explore_lane",
                            "timestamp": "2026-02-11T12:00:00",
                            "latency_ms": 0,
                        },
                    ],
                },
                {
                    "model_variant_id": "variant-legacy",
                    "finished_at": "2026-02-11T12:05:00Z",
                    "steps": [
                        {
                            "agent": "drafter",
                            "action": "build_trinity",
                            "timestamp": "2026-02-11T12:01:00Z",
                            "latency_ms": 11,
                        },
                        {
                            "agent": "critic",
                            "action": "critic_review",
                            "latency_ms": 23,
                            "observed_duration_ms": True,
                            "provider_latency_ms": -1,
                        },
                    ],
                },
            ],
        },
    )
    assert pipeline["source"] == "experiment_state.params"
    assert [
        (row["phase"], row["duration_ms"], row["observed_duration_ms"])
        for row in pipeline["retrieval"]["phases"]
    ] == [
        ("resolve_fast_lane", 9, 9),
        ("resolve_dataset_catalog", 0, 0),
        ("discover_explore_lane", 0, None),
        ("malformed_phase", 0, None),
    ]
    complete, single = pipeline["attempts"]
    assert complete["duration_ms"] == 0
    assert complete["started_at"] == complete["finished_at"] == "2026-02-11T12:00:00Z"
    assert single["started_at"] == "2026-02-11T12:01:00Z"
    assert single["finished_at"] is None and single["duration_ms"] is None
    assert [
        (
            step["action"],
            step["latency_ms"],
            step["provider_latency_ms"],
            step["observed_duration_ms"],
        )
        for attempt in pipeline["attempts"]
        for step in attempt["steps"]
    ] == [
        ("create_problem_frame", 0, 0, 37),
        ("discover_explore_lane", None, None, None),
        ("build_trinity", 11, None, None),
        ("critic_review", None, None, None),
    ]

    legacy = _read_selected_agents_pipeline(
        runtime_api_env,
        run_id="R_fg05_agents_legacy_timing_map",
        params={
            "retrieval_mode": "hybrid",
            "retrieval_phase_durations": {"resolve_fast_lane": 9, "ambiguous_zero": 0},
        },
    )
    assert [
        (row["phase"], row["observed_duration_ms"]) for row in legacy["retrieval"]["phases"]
    ] == [("ambiguous_zero", None), ("resolve_fast_lane", 9)]
