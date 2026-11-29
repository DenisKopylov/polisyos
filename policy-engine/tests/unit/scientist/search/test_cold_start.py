from __future__ import annotations

import json
from argparse import Namespace
from unittest.mock import MagicMock

import pytest

from polisyos.core.artifacts import read_core_manifest_profile
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.methods.search.calibration_report import build_calibration_report
from polisyos.scientist.methods.search.cold_start import (
    BurnInConfig,
    BurnInRunReport,
    load_burn_in_report,
    run_burn_in,
)
from polisyos.scientist.methods.search.frontier import policy_candidate_hash
from polisyos.scientist.methods.search.funnel.orchestrator import FunnelOrchestrator
from polisyos.scientist.methods.search.funnel.types import (
    CheapSignalVector,
    FunnelStage,
    FunnelStageResult,
    TypedFailureCard,
    UncertaintyEnvelope,
)
from polisyos.scientist.methods.search.lessons import (
    LessonKind,
    LessonRegistry,
    load_lesson_card,
)
from polisyos.scientist.methods.search.objective import GDPGrowthObjective, ObjectiveScoreStatus
from polisyos.scientist.methods.search.stages import CorrelationTracker
from tools.ops_runners import runtime_cli


def _make_stage_result(
    *,
    level: int,
    name: str,
    is_promising: bool,
    cheap_signal: CheapSignalVector | None = None,
    failure_cards: list[TypedFailureCard] | None = None,
) -> FunnelStageResult:
    objective_value = 0.1 if is_promising else 0.9
    unit = "fixture-unit"
    simulation_results = {
        "gdp_change": objective_value,
        "budget_deficit": 0.1,
        "metric_units": {"gdp_change": unit, "budget_deficit": unit},
    }
    score_assessment = (
        GDPGrowthObjective(expected_unit=unit).evaluate(simulation_results).score_assessment
    )
    assert score_assessment is not None
    return FunnelStageResult(
        policy_candidate={},
        objective_value=objective_value,
        is_promising=is_promising,
        stage_name=name,
        score_status=ObjectiveScoreStatus.AVAILABLE,
        score_assessment=score_assessment,
        simulation_results=simulation_results,
        feedback={"verdict": "APPROVE" if is_promising else "DEFER"},
        uncertainty_envelope=UncertaintyEnvelope.deterministic(),
        cheap_signal=cheap_signal,
        failure_cards=list(failure_cards or []),
        fidelity_level=level,
    )


def _stage(level: int, name: str, side_effect) -> FunnelStage:
    stage = MagicMock(spec=FunnelStage)
    stage.fidelity_level = level
    stage.stage_name = name
    stage.estimated_cost_usd = 0.0
    stage.evaluate.side_effect = side_effect
    return stage


def test_run_burn_in_bypasses_cheap_rejection_but_seeds_lessons(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    tracker = CorrelationTracker()
    lesson_registry = LessonRegistry(root=tmp_path / "registry" / "lessons", store=store)
    # Both candidates fail L1: calibration must bypass its cheap rejection, while the
    # lesson-seeding cohort must stop there and persist that failure.
    calibration_candidate = {
        "bad": True,
        "semantic": {"interventions": [{"type": "tax"}], "objectives": [{"name": "gdp"}]},
    }
    lesson_seed_candidate = {
        "bad": True,
        "semantic": {"interventions": [{"type": "bad"}], "objectives": [{"name": "gdp"}]},
    }
    l1_results: list[tuple[dict[str, object], FunnelStageResult]] = []

    def evaluate_l1(candidate: dict[str, object], _context: dict[str, object]) -> FunnelStageResult:
        result = _make_stage_result(
            level=1,
            name="L1",
            is_promising=not candidate.get("bad", False),
            cheap_signal=CheapSignalVector(structural_validity=0.2)
            if candidate.get("bad", False)
            else CheapSignalVector(structural_validity=1.0, causal_identifiability=0.8),
            failure_cards=(
                [
                    TypedFailureCard(
                        judge_name="L1",
                        failure_type="canonical_failure",
                        severity="warning",
                        description="Known bad candidate pattern.",
                    )
                ]
                if candidate.get("bad", False)
                else []
            ),
        )
        l1_results.append((candidate, result))
        return result

    l0 = _stage(
        0,
        "L0",
        lambda candidate, context: _make_stage_result(level=0, name="L0", is_promising=True),
    )
    l1 = _stage(
        1,
        "L1",
        evaluate_l1,
    )
    l2 = _stage(
        2,
        "L2",
        lambda candidate, context: _make_stage_result(
            level=2,
            name="L2",
            is_promising=True,
            cheap_signal=CheapSignalVector(
                structural_validity=1.0,
                causal_identifiability=0.8,
                expected_value_proxy=0.8,
            ),
        ),
    )
    l4 = _stage(
        4,
        "L4",
        lambda candidate, context: _make_stage_result(level=4, name="L4", is_promising=True),
    )

    orchestrator = FunnelOrchestrator(
        [l0, l1, l2, l4],
        correlation_tracker=tracker,
        lesson_registry=lesson_registry,
    )

    report = run_burn_in(
        orchestrator=orchestrator,
        config=BurnInConfig(
            run_id="burn-in-1",
            regular_candidates=[calibration_candidate],
            dumb_candidates=[lesson_seed_candidate],
        ),
        correlation_tracker=tracker,
        lesson_registry=lesson_registry,
        store=store,
    )

    assert report.actual_level4_candidates == 1
    assert report.cohort_sizes["calibration"] == 1
    assert l1.evaluate.call_count == 2
    assert l2.evaluate.call_count == 1
    assert len(l1_results) == 2
    assert l1_results[0][0] == calibration_candidate
    assert l1_results[1][0] == lesson_seed_candidate
    calibration_l1_result = l1_results[0][1]
    assert calibration_l1_result.is_promising is False
    assert calibration_l1_result.cheap_signal is not None
    assert calibration_l1_result.cheap_signal.routing_decision() == "reject"
    assert l4.evaluate.call_count == 1
    assert l4.evaluate.call_args.args[0] == calibration_candidate
    assert l4.evaluate.call_args.args[1]["burn_in_cohort"] == "calibration"
    assert report.lesson_card_refs
    lesson_cards = [load_lesson_card(store, ref) for ref in report.lesson_card_refs]
    calibration_hash = policy_candidate_hash(calibration_candidate)
    lesson_seed_hash = policy_candidate_hash(lesson_seed_candidate)
    assert any(
        card.kind is LessonKind.SUCCESS
        and card.candidate_hash == calibration_hash
        and card.fidelity_level == 4
        for card in lesson_cards
    )
    assert any(
        card.kind is LessonKind.FAILURE
        and card.candidate_hash == lesson_seed_hash
        and card.stage_name == "L1"
        and card.failure_type == "canonical_failure"
        for card in lesson_cards
    )
    patterns = lesson_registry.top_patterns(limit=5)
    assert {pattern.kind for pattern in patterns} == {LessonKind.FAILURE, LessonKind.SUCCESS}


def test_burn_in_cli_happy_path_and_invalid_config(tmp_path) -> None:
    config_path = tmp_path / "burn_in.json"
    output_path = tmp_path / "burn_in_report.json"
    config_path.write_text(
        """
        {
          "run_id": "cli-burn-in",
          "regular_candidates": [
            {
              "semantic": {
                "interventions": [{"type": "tax_reform", "parameters": {"rate": 0.2}}],
                "objectives": [{"name": "gdp"}]
              },
              "expected_stage4": {
                "simulation_results": {"gdp_change": 0.3, "gov_balance": -0.05},
                "feedback": {"verdict": "APPROVE"}
              }
            }
          ],
          "dumb_candidates": []
        }
        """.strip(),
        encoding="utf-8",
    )

    code = runtime_cli._cmd_scientist_burn_in(
        Namespace(
            config=str(config_path),
            output=str(output_path),
            format="json",
            cas_root=str(tmp_path / ".polisyos"),
        )
    )
    assert code == 0
    assert output_path.exists()
    output = json.loads(output_path.read_text(encoding="utf-8"))
    report_ref = output.pop("cas_artifact_id")
    assert output["schema_version"] == "1.1"
    assert output["acceptance_criteria"]["false_negative_rate_lt_2pct"] is None
    assert output["acceptance_criteria"]["spearman_gt_0_6"] is None
    assert output["legacy_acceptance_criteria_v1"] is not None

    fresh_store = FileSystemCAS(tmp_path / ".polisyos")
    reopened = load_burn_in_report(fresh_store, report_ref)
    manifest, _ = read_core_manifest_profile(fresh_store, report_ref)
    assert manifest.artifact_schema is not None
    assert manifest.artifact_schema.version == "1.1"
    assert reopened.correlation_tracker_snapshot is not None
    assert reopened.descriptive_metrics_v2 is not None
    forged_legacy = reopened.model_dump(mode="python")
    forged_legacy["spearman_correlation"] = 0.9
    with pytest.raises(ValueError):
        BurnInRunReport.model_validate(forged_legacy)

    calibration_report = build_calibration_report(burn_in_report=reopened)
    assert calibration_report.routing_health["descriptive_metrics"] == (
        reopened.descriptive_metrics_v2.model_dump(mode="python")
    )
    assert calibration_report.routing_health["sample_count"] == len(
        reopened.correlation_tracker_snapshot.records
    )

    bad_config = tmp_path / "burn_in_bad.json"
    bad_config.write_text('{"regular_candidates": "oops"}', encoding="utf-8")
    bad_code = runtime_cli._cmd_scientist_burn_in(
        Namespace(
            config=str(bad_config),
            output=None,
            format="json",
            cas_root=str(tmp_path / ".polisyos"),
        )
    )
    assert bad_code == 2
