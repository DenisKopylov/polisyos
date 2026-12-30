from __future__ import annotations

# ruff: noqa: S101
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

import polisyos.runtime.quality as runtime_quality
from polisyos.runtime.quality.run_cost_proportionality import (
    RUN_COST_PROPORTIONALITY_LEDGER_LEGACY_SCHEMA_VERSION,
    RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION,
    RunCostProportionalityError,
    _require_recomputed_total,
    build_run_cost_proportionality_ledger_from_quality_context,
    run_cost_ledger_record_id,
    validate_run_cost_proportionality_ledger,
)
from tests._helpers.hds_quality import sha


def _component(cost: float, *, ref_char: str) -> dict[str, object]:
    return {
        "budget_usd": cost + 1.0,
        "actual_cost_usd": cost,
        "evidence_ref": sha(ref_char),
    }


def _ledger() -> dict[str, object]:
    return {
        "schema_version": RUN_COST_PROPORTIONALITY_LEDGER_LEGACY_SCHEMA_VERSION,
        "ledger_id": "run-cost-ledger-R_wave30",
        "run_id": "R_wave30",
        "job_id": "job-wave30",
        "authority_level": "production",
        "public_impact": "high",
        "runtime_performance_budget": _component(3.0, ref_char="1"),
        "foundry_cost_model": _component(4.0, ref_char="2"),
        "scientist_budget": _component(5.0, ref_char="3"),
        "doe_search_budget": _component(2.5, ref_char="4"),
        "provider_cost": _component(1.5, ref_char="5"),
        "elapsed_time_budget": {
            "budget_seconds": 3600,
            "actual_seconds": 1800,
            "evidence_ref": sha("6"),
        },
        "human_review_burden": {
            "budget_reviewer_hours": 3.0,
            "actual_reviewer_hours": 1.5,
            "evidence_ref": sha("7"),
        },
        "evidence_depth_budget": {
            "authority_level": "production",
            "public_impact": "high",
            "observed_heterogeneity": "moderate",
            "effective_independent_evidence_count": 4,
            "minimum_effective_independent_evidence_count": 4,
            "stopping_rule": "stop only after saturation and no recent direction changes",
            "stopping_decision": "stop",
            "stopping_rule_result_ref": sha("8"),
        },
        "proportionality_evidence": {
            "status": "proportional",
            "rationale": (
                "High-impact production authority warrants four independent evidence "
                "lines and a bounded human review budget."
            ),
            "evidence_ref": sha("9"),
        },
        "budget_change_records": [],
        "evidence_ref": sha("a"),
        "runtime_event_ref": "event://runtime/run-cost/R_wave30",
    }


def test_run_cost_ledger_consolidates_cost_and_evidence_depth_budgets() -> None:
    validated = validate_run_cost_proportionality_ledger(_ledger())

    assert validated["schema_version"] == RUN_COST_PROPORTIONALITY_LEDGER_LEGACY_SCHEMA_VERSION
    assert validated["verification_status"] == "historical_unverified"
    assert run_cost_ledger_record_id(validated) == "run-cost-ledger-R_wave30"
    assert validated["total_actual_cost_usd"] == pytest.approx(16.0)
    assert validated["elapsed_seconds"] == pytest.approx(1800.0)
    assert validated["human_review_hours"] == pytest.approx(1.5)
    assert validated["evidence_depth_budget"]["required_effective_independent_evidence_count"] == 4


def test_high_cost_low_impact_run_requires_proportionality_evidence() -> None:
    ledger = deepcopy(_ledger())
    ledger["authority_level"] = "research"
    ledger["public_impact"] = "low"
    ledger["total_actual_cost_usd"] = 650.0
    ledger["proportionality_evidence"] = {}
    depth = ledger["evidence_depth_budget"]
    assert isinstance(depth, dict)
    depth["authority_level"] = "research"
    depth["public_impact"] = "low"
    depth["effective_independent_evidence_count"] = 1
    depth["minimum_effective_independent_evidence_count"] = 1

    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_high_cost_low_impact_without_proportionality",
    ):
        validate_run_cost_proportionality_ledger(ledger)


@pytest.mark.parametrize("raw_total", [False, True, 0, "0", float("nan"), float("inf")])
def test_unestablished_total_requires_literal_null(raw_total: object) -> None:
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_source_recomputation_mismatch",
    ):
        _require_recomputed_total({"total": raw_total}, "total", None)


@pytest.mark.parametrize("raw_total", [True, "1.25", float("nan"), float("inf")])
def test_established_total_requires_finite_json_number(raw_total: object) -> None:
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_source_recomputation_mismatch",
    ):
        _require_recomputed_total({"total": raw_total}, "total", 1.25)


def test_evidence_depth_budget_blocks_shallow_stop_under_required_depth() -> None:
    ledger = deepcopy(_ledger())
    depth = ledger["evidence_depth_budget"]
    assert isinstance(depth, dict)
    depth["observed_heterogeneity"] = "high"
    depth["effective_independent_evidence_count"] = 2
    depth["minimum_effective_independent_evidence_count"] = 2
    depth["stopping_decision"] = "stop"

    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_evidence_depth_under_budget",
    ):
        validate_run_cost_proportionality_ledger(ledger)


def test_run_cost_ledger_is_public_runtime_quality_api() -> None:
    assert (
        runtime_quality.RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION
        == RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION
    )
    assert (
        runtime_quality.validate_run_cost_proportionality_ledger
        is validate_run_cost_proportionality_ledger
    )


def test_run_cost_ledger_is_projected_from_runtime_quality_context() -> None:
    quality_evidence = {
        "policy_design_case": {
            "case_id": "pdc-R_wave30_projected",
            "effective_execution_profile": {
                "requested_authority_level": "production",
                "effective_execution_profile": "production",
                "validation_profile": "governed",
            },
            "public_impact": "high",
            "evidence_lines": [
                {"line_id": "norms", "evidence_ref": sha("1")},
                {"line_id": "data", "evidence_ref": sha("2")},
                {"line_id": "methods", "evidence_ref": sha("3")},
                {"line_id": "review", "evidence_ref": sha("4")},
            ],
            "synthesis_reports": [
                {
                    "record_id": "synthesis-R_wave30_projected",
                    "information_saturation": {
                        "status": "saturated",
                        "observed_heterogeneity": "moderate",
                        "recent_direction_changes": 0,
                    },
                    "run_cost_proportionality": {
                        "status": "proportional",
                        "budget_tier": "production",
                        "marginal_cost_usd": 3.75,
                        "marginal_information_gain": 0.21,
                        "cost_evidence_ref": sha("5"),
                        "proportionality_rationale": (
                            "Production authority and high public impact justify "
                            "the observed marginal evidence-production cost."
                        ),
                    },
                    "evidence_ref": sha("6"),
                }
            ],
            "policy_design_case_ref": sha("7"),
        },
        "foundry_method_report": {
            "status": "pass",
            "foundry_method_report_ref": sha("8"),
            "selected_methods": [
                {
                    "method_id": "causal.difference_in_differences",
                    "actual_cost_usd": 2.25,
                }
            ],
        },
        "provider_model_quality_ledger": {
            "status": "pass",
            "provider_model_quality_ledger_ref": sha("9"),
            "entries": [
                {
                    "provider": "gateway",
                    "model_id": "qwen",
                    "metrics": {"cost_usd_total": 1.5},
                }
            ],
        },
        "human_review_calibration": {
            "status": "pass",
            "human_review_calibration_report_ref": sha("a"),
            "summary": {"review_count": 2},
            "reviewer_burden": {"reviewer_hours": 1.25},
        },
    }
    job_payload = {
        "job_id": "job-wave30-projected",
        "run_id": "R_wave30_projected",
        "state": "completed",
        "progress": {
            "details": {
                "runtime_quality_refs": {
                    "performance_budget_ref": sha("b"),
                    "foundry_method_report_ref": sha("8"),
                    "provider_model_quality_ledger_ref": sha("9"),
                    "human_review_calibration_report_ref": sha("a"),
                    "policy_design_case_ref": sha("7"),
                },
                "canary_performance_budget": {
                    "phase_budgets": [
                        {"phase": "control", "observed_duration_ms": 120000, "budget_ms": 300000}
                    ]
                },
                "llm_model_variants": [
                    {
                        "model_variant_id": "qwen_1",
                        "provider": "gateway",
                        "model": "qwen",
                        "cost_usd": 1.5,
                    }
                ],
            }
        },
    }

    ledger = build_run_cost_proportionality_ledger_from_quality_context(
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        canary_kind="production",
    )
    validated = validate_run_cost_proportionality_ledger(ledger)

    assert validated["run_id"] == "R_wave30_projected"
    assert validated["job_id"] == "job-wave30-projected"
    assert validated["authority_level"] == "production"
    assert validated["evidence_depth_budget"]["authority_level"] == "production"
    assert validated["foundry_cost_model"]["actual_cost_usd"] == pytest.approx(2.25)
    assert validated["provider_cost"]["actual_cost_usd"] == pytest.approx(1.5)
    assert validated["runtime_performance_budget"]["actual_duration_ms"] == pytest.approx(120000.0)
    assert validated["elapsed_time_budget"]["actual_seconds"] == pytest.approx(120.0)
    assert validated["human_review_burden"]["actual_reviewer_hours"] == pytest.approx(1.25)
    assert validated["evidence_depth_budget"]["required_effective_independent_evidence_count"] == 3
    assert validated["proportionality_evidence"]["evidence_ref"] == sha("5")


def test_run_cost_projection_does_not_promote_rationale_without_status() -> None:
    quality_evidence, job_payload, run_payload = _run_performance_projection_inputs(
        summary={"actual_cost_usd": 1, "budget_usd": 2, "observed_duration_ms": 10, "budget_ms": 20}
    )
    case = quality_evidence["policy_design_case"]
    assert isinstance(case, dict)
    case["synthesis_reports"] = [
        {
            "stopping_rule": "stop after saturation",
            "stopping_decision": "continue",
            "information_saturation": {"observed_heterogeneity": "moderate"},
            "run_cost_proportionality": {
                "rationale": "Reason is present but no authority decision is supplied."
            },
        }
    ]
    case["evidence_lines"] = [{"line_id": f"line-{index}"} for index in range(4)]

    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_proportionality_status_missing",
    ):
        build_run_cost_proportionality_ledger_from_quality_context(
            quality_evidence=quality_evidence,
            job_payload=job_payload,
            run_payload=run_payload,
            canary_kind="research",
        )


def _run_performance_projection_inputs(
    *,
    summary: dict[str, object],
    job_times: dict[str, str] | None = None,
    run_times: dict[str, str] | None = None,
) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    run_id = "R_partial_phase_timing"
    case = {
        "case_id": "pdc-R_partial_phase_timing",
        "run_id": run_id,
        "effective_execution_profile": {
            "requested_authority_level": "research",
            "effective_execution_profile": "research",
            "validation_profile": "research",
        },
        "public_impact": "medium",
        "evidence_lines": [
            {"line_id": f"line-{index}", "evidence_ref": sha(str(index))} for index in range(1, 5)
        ],
        "synthesis_reports": [
            {
                "record_id": "synthesis-R_partial_phase_timing",
                "information_saturation": {
                    "status": "saturated",
                    "observed_heterogeneity": "moderate",
                    "recent_direction_changes": 0,
                },
                "run_cost_proportionality": {
                    "status": "proportional",
                    "budget_tier": "research",
                    "marginal_cost_usd": 1.0,
                    "marginal_information_gain": 0.2,
                    "cost_evidence_ref": sha("5"),
                    "proportionality_rationale": "A bounded run produced reviewable evidence.",
                },
                "evidence_ref": sha("6"),
            }
        ],
        "policy_design_case_ref": sha("7"),
    }
    quality_evidence: dict[str, object] = {
        "policy_design_case": case,
        "foundry_method_report": {
            "foundry_method_report_ref": sha("8"),
            "selected_methods": [],
        },
        "provider_model_quality_ledger": {
            "provider_model_quality_ledger_ref": sha("9"),
            "entries": [],
        },
        "human_review_calibration": {
            "human_review_calibration_report_ref": sha("a"),
            "summary": {"review_count": 0},
            "reviewer_burden": {"reviewer_hours": 0.0},
        },
    }
    job_payload: dict[str, object] = {
        "job_id": "job-R_partial_phase_timing",
        "run_id": run_id,
        "state": "completed",
        "progress": {
            "details": {
                "runtime_quality_refs": {
                    "performance_budget_ref": sha("b"),
                    "foundry_method_report_ref": sha("8"),
                    "provider_model_quality_ledger_ref": sha("9"),
                    "human_review_calibration_report_ref": sha("a"),
                    "policy_design_case_ref": sha("7"),
                },
                "run_performance_summary": summary,
            }
        },
    }
    if job_times:
        job_payload.update(job_times)
    run_payload: dict[str, object] = {"run_id": run_id}
    if run_times:
        run_payload.update(run_times)
    return quality_evidence, job_payload, run_payload


def test_run_cost_projection_uses_selected_wall_timestamps_not_phase_subtotal() -> None:
    summary = {
        "phase_budgets": [
            {"phase": "planner", "duration_ms": 11, "budget_ms": 100},
            {"phase": "parallel-worker-a", "duration_ms": 7, "budget_ms": 100},
            {"phase": "parallel-worker-b", "duration_ms": 13, "budget_ms": 100},
        ]
    }
    quality_evidence, job_payload, run_payload = _run_performance_projection_inputs(
        summary=summary,
        job_times={
            "started_at": "2026-12-02T10:00:00Z",
            "finished_at": "2026-12-02T10:00:12Z",
        },
    )

    ledger = build_run_cost_proportionality_ledger_from_quality_context(
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        run_payload=run_payload,
        canary_kind="research",
    )
    validated = validate_run_cost_proportionality_ledger(ledger)

    assert validated["runtime_performance_budget"]["actual_duration_ms"] == pytest.approx(12000.0)
    assert validated["elapsed_time_budget"]["actual_seconds"] == pytest.approx(12.0)
    assert validated["elapsed_seconds"] == pytest.approx(12.0)


def test_run_cost_projection_prefers_effective_over_requested_authority() -> None:
    quality_evidence, job_payload, run_payload = _run_performance_projection_inputs(
        summary={"actual_cost_usd": 1, "budget_usd": 2, "observed_duration_ms": 10, "budget_ms": 20}
    )
    case = quality_evidence["policy_design_case"]
    assert isinstance(case, dict)
    case["authority_level"] = "research"
    case["effective_execution_profile"] = {
        "requested_authority_level": "research",
        "effective_execution_profile": "production",
    }

    ledger = build_run_cost_proportionality_ledger_from_quality_context(
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        run_payload=run_payload,
        canary_kind="production",
    )

    assert ledger["authority_level"] == "production"
    assert ledger["evidence_depth_budget"]["authority_level"] == "production"


def test_run_cost_projection_counts_measured_sources_once_and_ignores_estimates() -> None:
    quality_evidence, job_payload, run_payload = _run_performance_projection_inputs(
        summary={"actual_cost_usd": 1, "budget_usd": 2, "observed_duration_ms": 10, "budget_ms": 20}
    )
    quality_evidence["foundry_method_report"] = {
        "budget_usd": 10,
        "cost_model": {"actual_cost_usd": 9},
        "selected_methods": [{"actual_cost_usd": 0, "estimated_cost_usd": 80}],
    }
    quality_evidence["provider_model_quality_ledger"] = {
        "budget_usd": 0,
        "entries": [{"metrics": {"cost_usd_total": 0}, "cost_usd": 88, "budget_usd": 50}],
        "summary": {"cost_usd_total": 99},
    }
    case = quality_evidence["policy_design_case"]
    assert isinstance(case, dict)
    case["search_budget_records"] = [
        {
            "actual_cost_usd": 2,
            "budget_usd": 4,
            "cost_details": {"actual_cost_usd": 200, "estimated_cost_usd": 300},
        }
    ]

    ledger = build_run_cost_proportionality_ledger_from_quality_context(
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        run_payload=run_payload,
        canary_kind="research",
    )

    assert ledger["foundry_cost_model"]["actual_cost_usd"] == 0
    assert ledger["foundry_cost_model"]["budget_usd"] == 10
    assert ledger["doe_search_budget"]["actual_cost_usd"] == 2
    assert ledger["doe_search_budget"]["budget_usd"] == 4
    assert ledger["provider_cost"]["actual_cost_usd"] == 0
    assert ledger["provider_cost"]["budget_usd"] == 0


def test_updated_at_does_not_establish_terminal_wall_duration() -> None:
    quality_evidence, job_payload, run_payload = _run_performance_projection_inputs(
        summary={"phase_budgets": [{"phase": "planner", "duration_ms": 11, "budget_ms": 100}]},
        job_times={
            "started_at": "2026-12-02T10:00:00Z",
            "updated_at": "2026-12-02T10:00:12Z",
        },
    )

    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_elapsed_time_not_established",
    ):
        build_run_cost_proportionality_ledger_from_quality_context(
            quality_evidence=quality_evidence,
            job_payload=job_payload,
            run_payload=run_payload,
            canary_kind="research",
        )


@pytest.mark.parametrize(
    ("job_times", "run_times"),
    [
        ({}, {}),
        (
            {"started_at": "2026-12-02T10:00:00Z"},
            {"finished_at": "2026-12-02T10:00:12Z"},
        ),
    ],
    ids=("no-wall-timestamps", "mixed-timestamp-owners"),
)
def test_run_cost_projection_refuses_phase_only_elapsed_evidence(
    job_times: dict[str, str], run_times: dict[str, str]
) -> None:
    quality_evidence, job_payload, run_payload = _run_performance_projection_inputs(
        summary={
            "phase_budgets": [
                {"phase": "planner", "duration_ms": 11, "budget_ms": 100},
                {"phase": "parallel-worker-a", "duration_ms": 7, "budget_ms": 100},
                {"phase": "parallel-worker-b", "duration_ms": 13, "budget_ms": 100},
            ]
        },
        job_times=job_times,
        run_times=run_times,
    )

    with pytest.raises(RunCostProportionalityError) as exc_info:
        build_run_cost_proportionality_ledger_from_quality_context(
            quality_evidence=quality_evidence,
            job_payload=job_payload,
            run_payload=run_payload,
            canary_kind="research",
        )

    assert exc_info.value.code == "policy_design_run_cost_elapsed_time_not_established"
    assert exc_info.value.field == "elapsed_time_budget.actual_seconds"


def test_run_cost_projection_preserves_observed_zero_wall_duration() -> None:
    quality_evidence, job_payload, run_payload = _run_performance_projection_inputs(
        summary={"phase_budgets": [{"phase": "planner", "duration_ms": 11, "budget_ms": 100}]},
        job_times={
            "started_at": "2026-12-02T10:00:00Z",
            "finished_at": "2026-12-02T10:00:00Z",
        },
    )

    ledger = build_run_cost_proportionality_ledger_from_quality_context(
        quality_evidence=quality_evidence,
        job_payload=job_payload,
        run_payload=run_payload,
        canary_kind="research",
    )
    validated = validate_run_cost_proportionality_ledger(ledger)

    assert validated["runtime_performance_budget"]["actual_duration_ms"] == 0.0
    assert validated["elapsed_time_budget"]["actual_seconds"] == 0.0


@pytest.mark.parametrize("decision", ["continue", "stop"])
def test_run_cost_projection_preserves_zero_support_over_conflicting_fallbacks(
    decision: str,
) -> None:
    quality, job, run = _run_performance_projection_inputs(summary={"status": "pass"})
    case = quality["policy_design_case"]
    assert isinstance(case, dict)
    case["effective_independent_evidence_count"] = 8
    synthesis = case["synthesis_reports"][0]
    synthesis["effective_independent_evidence_count"] = 0
    synthesis["effective_independent_count"] = 20
    synthesis["stopping_decision"] = decision

    def project() -> dict[str, Any]:
        return build_run_cost_proportionality_ledger_from_quality_context(
            quality_evidence=quality, job_payload=job, run_payload=run, canary_kind="research"
        )

    if decision == "stop":
        with pytest.raises(
            RunCostProportionalityError, match="policy_design_run_cost_evidence_depth_under_budget"
        ):
            project()
    else:
        ledger = project()
        depth = ledger["evidence_depth_budget"]
        assert depth["effective_independent_evidence_count"] == 0
        assert depth["required_effective_independent_evidence_count"] > 0
        assert depth["stopping_decision"] == "continue"
        depth["effective_independent_count"] = 20
        assert (
            validate_run_cost_proportionality_ledger(ledger)["evidence_depth_budget"][
                "effective_independent_evidence_count"
            ]
            == 0
        )


@pytest.mark.parametrize("invalid_count", [None, True, 0.5])
def test_present_invalid_effective_count_cannot_select_alias(invalid_count: object) -> None:
    ledger = _ledger()
    depth = ledger["evidence_depth_budget"]
    assert isinstance(depth, dict)
    depth["effective_independent_evidence_count"] = invalid_count
    depth["effective_independent_count"] = 9
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_evidence_depth_effective_count_missing",
    ):
        validate_run_cost_proportionality_ledger(ledger)


def test_present_report_categories_cannot_supply_effective_evidence_depth() -> None:
    quality, job, run = _run_performance_projection_inputs(summary={"status": "pass"})
    case = quality["policy_design_case"]
    assert isinstance(case, dict)
    case.pop("evidence_lines")
    quality.update(
        {
            "normative_evidence": {"status": "pass"},
            "fabric_retrieval_trace": {"status": "pass"},
            "policy_grounding_matrix": {"status": "pass"},
        }
    )

    with pytest.raises(
        RunCostProportionalityError, match="policy_design_run_cost_evidence_depth_not_established"
    ):
        build_run_cost_proportionality_ledger_from_quality_context(
            quality_evidence=quality, job_payload=job, run_payload=run, canary_kind="research"
        )


def test_run_cost_ledger_contract_has_schema_and_reference_docs() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    schema_path = (
        repo_root
        / "schemas/runtime_quality/policy_design_run_cost_proportionality_ledger_v2.schema.json"
    )
    docs_path = repo_root / "docs/reference/runtime/run-cost-proportionality-ledger.md"

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["$id"] == (
        "polisyos://schemas/runtime_quality/"
        "policy_design_run_cost_proportionality_ledger_v2.schema.json"
    )
    assert schema["properties"]["schema_version"]["const"] == (
        RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION
    )
    required = set(schema["required"])
    for field in (
        "runtime_performance_budget",
        "foundry_cost_model",
        "scientist_budget",
        "doe_search_budget",
        "provider_cost",
        "elapsed_time_budget",
        "human_review_burden",
        "evidence_depth_budget",
        "runtime_attempt_binding",
    ):
        assert field in required

    docs = docs_path.read_text(encoding="utf-8")
    assert RUN_COST_PROPORTIONALITY_LEDGER_SCHEMA_VERSION in docs
    assert "policy_design_wave30_run_cost_proportionality" in docs
    assert "not_established" in docs
    assert "full monetary positive" in docs
