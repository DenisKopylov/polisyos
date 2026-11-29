from __future__ import annotations

import json
from fractions import Fraction
from math import inf, nan

import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.methods.search.stages import CorrelationTracker, StageResult


def _stage_result(*, score: float, passed: bool, stage_name: str) -> StageResult:
    return StageResult(
        policy_candidate={},
        objective_value=score,
        is_promising=passed,
        stage_name=stage_name,
        predicted_score=score,
        actual_score=score,
    )


def test_correlation_tracker_preserves_legacy_metrics() -> None:
    tracker = CorrelationTracker()
    tracker.record(
        _stage_result(score=0.1, passed=True, stage_name="cheap"),
        _stage_result(score=0.2, passed=True, stage_name="full"),
        "a",
    )
    metrics = tracker.compute_metrics()
    assert "false_positive_rate" in metrics
    assert "true_positive_rate" in metrics
    assert "spearman_correlation" in metrics
    assert metrics["legacy_metrics_v1"]["false_negative_rate"] == metrics["false_negative_rate"]
    assert metrics["descriptive_metrics"]["contract_version"] == "2.0"
    assert metrics["descriptive_metrics"]["qualification_status"] == "insufficient_evidence"


def test_tracker_keeps_explicit_zero_scores_instead_of_using_objective_fallbacks() -> None:
    tracker = CorrelationTracker(drift_window_size=5)
    stage_a_rows = ((3.0, 0.0), (1.0, 1.0), (2.0, 2.0))
    stage_b_rows = ((-4.0, 0.0), (1.0, 1.0), (2.0, 2.0))

    for index, ((objective_a, predicted_score), (objective_b, actual_score)) in enumerate(
        zip(stage_a_rows, stage_b_rows, strict=True)
    ):
        tracker.record(
            StageResult(
                policy_candidate={},
                objective_value=objective_a,
                predicted_score=predicted_score,
                is_promising=True,
                stage_name="L2",
            ),
            StageResult(
                policy_candidate={},
                objective_value=objective_b,
                actual_score=actual_score,
                is_promising=True,
                stage_name="L4",
            ),
            f"zero-score-{index}",
        )

    records = tracker.records()
    metrics = tracker.compute_metrics()
    spearman = metrics["descriptive_metrics"]["full_window"]["metrics"]["spearman_correlation"]

    assert records[0].stage_a_score == 0.0
    assert records[0].stage_b_score == 0.0
    assert spearman["status"] == "observed"
    assert spearman["value"] == pytest.approx(1.0)


def test_tracker_excludes_non_finite_or_unrepresentable_scores_before_count_or_snapshot() -> None:
    tracker = CorrelationTracker()

    non_finite_prediction = StageResult(
        policy_candidate={},
        objective_value=1.0,
        is_promising=True,
        stage_name="L2",
        predicted_score=nan,
    )
    finite_actual = StageResult(
        policy_candidate={},
        objective_value=1.0,
        is_promising=True,
        stage_name="L4",
        actual_score=0.0,
    )
    tracker.record(non_finite_prediction, finite_actual, "nan-prediction")

    unrepresentable_prediction = StageResult(
        policy_candidate={},
        objective_value=1.0,
        is_promising=True,
        stage_name="L2",
        predicted_score=10**1000,
    )
    tracker.record(unrepresentable_prediction, finite_actual, "unrepresentable-prediction")

    finite_prediction = StageResult(
        policy_candidate={},
        objective_value=1.0,
        is_promising=True,
        stage_name="L2",
        predicted_score=0.0,
    )
    non_finite_actual = StageResult(
        policy_candidate={},
        objective_value=1.0,
        is_promising=True,
        stage_name="L4",
        actual_score=inf,
    )
    tracker.record(finite_prediction, non_finite_actual, "inf-actual")

    assert tracker.record_count == 0

    tracker.record(finite_prediction, finite_actual, "explicit-zero")
    records = tracker.records()
    assert tracker.record_count == 1
    assert records[0].stage_a_score == records[0].stage_b_score == 0.0
    records[0].stage_a_score = nan
    assert tracker.compute_metrics()["sample_count"] == 1
    assert json.dumps(tracker.to_jsonl_rows(), allow_nan=False)
    assert json.dumps(tracker.to_snapshot().model_dump(mode="json"), allow_nan=False)

    invalid_snapshot = tracker.to_snapshot().model_dump(mode="python")
    invalid_snapshot["records"][0]["stage_a_score"] = nan
    with pytest.raises(ValueError):
        CorrelationTracker.from_snapshot(invalid_snapshot)


def test_descriptive_metrics_name_for_and_preserve_confusion_denominators() -> None:
    tracker = CorrelationTracker(max_records=1000, drift_window_size=1000)
    for index in range(1000):
        tracker.record(
            _stage_result(score=1.0, passed=False, stage_name="L2"),
            _stage_result(
                score=1.0,
                passed=index < 10,
                stage_name="L4",
            ),
            f"paired-{index}",
        )

    metrics = tracker.compute_metrics(window_size=1000)
    legacy = metrics["legacy_metrics_v1"]
    projection = metrics["descriptive_metrics"]["full_window"]
    observed = projection["metrics"]

    assert projection["paired_record_count"] == 1000
    assert projection["confusion_counts"] == {
        "true_positive": 0,
        "false_positive": 0,
        "false_negative": 10,
        "true_negative": 990,
    }
    assert legacy["contract_version"] == "1.0"
    assert legacy["definitions"]["false_negative_rate"] == (
        "FN/(FN+TN) [legacy false omission rate]"
    )
    assert legacy["window_basis"]["false_negative_rate"] == "rolling_window"
    assert (
        metrics["false_negative_rate"] == legacy["false_negative_rate"] == float(Fraction(10, 1000))
    )
    assert observed["false_omission_rate"] == {
        "value": 0.01,
        "numerator": 10,
        "denominator": 1000,
        "status": "observed",
        "reason": None,
        "formula": "FN/(FN+TN)",
    }
    assert observed["false_negative_rate"]["value"] == 1.0
    assert observed["false_negative_rate"]["denominator"] == 10
    assert observed["false_positive_rate"]["value"] == 0.0
    assert observed["false_positive_rate"]["denominator"] == 990
    assert observed["false_discovery_rate"]["status"] == "unavailable"
    assert observed["false_discovery_rate"]["value"] is None
    assert metrics["descriptive_metrics"]["qualification_reason"] == (
        "sampling_design_not_established"
    )


def test_descriptive_confusion_rates_bind_to_their_named_denominators() -> None:
    tracker = CorrelationTracker(max_records=20, drift_window_size=20)
    rows = (
        (True, True, 4),
        (True, False, 3),
        (False, True, 2),
        (False, False, 11),
    )
    candidate_index = 0
    for stage_a_passed, stage_b_approved, count in rows:
        for _ in range(count):
            tracker.record(
                _stage_result(
                    score=float(candidate_index + 1),
                    passed=stage_a_passed,
                    stage_name="L2",
                ),
                _stage_result(
                    score=float(candidate_index + 1),
                    passed=stage_b_approved,
                    stage_name="L4",
                ),
                f"matrix-{candidate_index}",
            )
            candidate_index += 1

    metrics = tracker.compute_metrics(window_size=20)
    projection = metrics["descriptive_metrics"]["full_window"]
    observed = projection["metrics"]

    assert projection["confusion_counts"] == {
        "true_positive": 4,
        "false_positive": 3,
        "false_negative": 2,
        "true_negative": 11,
    }
    assert observed["false_discovery_rate"]["value"] == float(Fraction(3, 7))
    assert observed["false_discovery_rate"]["denominator"] == 7
    assert observed["precision"]["value"] == float(Fraction(4, 7))
    assert observed["precision"]["denominator"] == 7
    assert observed["false_omission_rate"]["value"] == float(Fraction(2, 13))
    assert observed["false_omission_rate"]["denominator"] == 13
    assert observed["negative_predictive_value"]["value"] == float(Fraction(11, 13))
    assert observed["negative_predictive_value"]["denominator"] == 13
    assert observed["false_positive_rate"]["value"] == float(Fraction(3, 14))
    assert observed["false_positive_rate"]["denominator"] == 14
    assert observed["true_positive_rate"]["value"] == float(Fraction(4, 6))
    assert observed["true_positive_rate"]["denominator"] == 6
    assert observed["false_negative_rate"]["value"] == float(Fraction(2, 6))
    assert observed["false_negative_rate"]["denominator"] == 6


def test_appended_true_negative_changes_for_but_not_fnr() -> None:
    tracker = CorrelationTracker(max_records=20, drift_window_size=20)
    rows = (
        (1.0, False, 1.0, True),
        (2.0, True, 2.0, True),
        (3.0, False, 3.0, False),
        (4.0, False, 4.0, False),
        (5.0, False, 5.0, False),
    )
    for index, (score_a, passed_a, score_b, approved_b) in enumerate(rows):
        tracker.record(
            _stage_result(score=score_a, passed=passed_a, stage_name="L2"),
            _stage_result(score=score_b, passed=approved_b, stage_name="L4"),
            f"audit-cohort-{index}",
        )

    before = tracker.compute_metrics()["descriptive_metrics"]["full_window"]["metrics"]
    assert before["false_omission_rate"]["value"] == float(Fraction(1, 4))
    assert before["false_omission_rate"]["denominator"] == 4
    assert before["false_negative_rate"]["value"] == float(Fraction(1, 2))
    assert before["false_negative_rate"]["denominator"] == 2

    tracker.record(
        _stage_result(score=6.0, passed=False, stage_name="L2"),
        _stage_result(score=6.0, passed=False, stage_name="L4"),
        "audit-cohort-5",
    )
    after = tracker.compute_metrics()["descriptive_metrics"]["full_window"]["metrics"]
    assert after["false_omission_rate"]["value"] == float(Fraction(1, 5))
    assert after["false_omission_rate"]["denominator"] == 5
    assert after["false_negative_rate"]["value"] == float(Fraction(1, 2))
    assert after["false_negative_rate"]["denominator"] == 2


@pytest.mark.parametrize("record_count", [0, 1, 2])
def test_descriptive_spearman_is_unavailable_for_short_windows(record_count: int) -> None:
    tracker = CorrelationTracker(drift_window_size=5)
    for index in range(record_count):
        tracker.record(
            _stage_result(score=float(index + 1), passed=True, stage_name="L2"),
            _stage_result(score=float(index + 1), passed=True, stage_name="L4"),
            f"short-{index}",
        )

    metrics = tracker.compute_metrics()
    spearman = metrics["descriptive_metrics"]["full_window"]["metrics"]["spearman_correlation"]

    assert metrics["spearman_correlation"] == 0.0
    assert metrics["calibration_state"] == "not_established"
    assert metrics["promotion_ban_active"] is False
    assert metrics["routing_mode"] == "no_promotion"
    assert spearman["value"] is None
    assert spearman["status"] == "insufficient_window"
    assert spearman["reason"] == "fewer_than_3_paired_records"
    if record_count:
        assert any(
            alert.code == "CALIBRATION_INSUFFICIENT_EVIDENCE" for alert in tracker.drift_alerts()
        )


def test_descriptive_spearman_marks_constant_rank_inputs_unavailable() -> None:
    tracker = CorrelationTracker(drift_window_size=5)
    for index, score_b in enumerate((1.0, 2.0, 3.0)):
        tracker.record(
            StageResult(
                policy_candidate={},
                objective_value=1.0,
                predicted_score=1.0,
                is_promising=True,
                stage_name="L2",
            ),
            StageResult(
                policy_candidate={},
                objective_value=score_b,
                actual_score=score_b,
                is_promising=True,
                stage_name="L4",
            ),
            f"constant-{index}",
        )

    metrics = tracker.compute_metrics()
    spearman = metrics["descriptive_metrics"]["full_window"]["metrics"]["spearman_correlation"]

    assert metrics["spearman_correlation"] == 0.0
    assert metrics["calibration_state"] == "not_established"
    assert metrics["promotion_ban_active"] is False
    assert metrics["routing_mode"] == "no_promotion"
    assert spearman["value"] is None
    assert spearman["status"] == "undefined_variation"
    assert spearman["reason"] == "constant_rank_input:stage_a_score"


def test_correlation_tracker_triggers_promotion_ban_on_correlation_collapse() -> None:
    tracker = CorrelationTracker(drift_window_size=5)
    rows = [
        (0.1, True, 0.9, True),
        (0.2, True, 0.8, True),
        (0.3, True, 0.7, True),
        (0.4, True, 0.6, True),
        (0.5, True, 0.5, True),
    ]
    for index, row in enumerate(rows):
        tracker.record(
            _stage_result(score=row[0], passed=row[1], stage_name="L2"),
            _stage_result(score=row[2], passed=row[3], stage_name="L4"),
            f"cand-{index}",
        )

    assert tracker.promotion_ban_active() is True
    assert tracker.routing_mode() == "no_promotion"


def test_correlation_tracker_detects_false_negative_spike() -> None:
    tracker = CorrelationTracker(drift_window_size=5, false_negative_ceiling=0.1)
    for index in range(5):
        tracker.record(
            _stage_result(score=0.9, passed=False, stage_name="L2"),
            _stage_result(score=0.1, passed=True, stage_name="L4"),
            f"fn-{index}",
        )

    metrics = tracker.compute_metrics()
    alerts = tracker.drift_alerts()
    assert metrics["false_negative_rate"] > 0.1
    assert any(alert.code == "FALSE_NEGATIVE_SPIKE" for alert in alerts)


def test_correlation_tracker_tracks_sentinel_pass_rate_and_jsonl_rows() -> None:
    tracker = CorrelationTracker(drift_window_size=4, sentinel_pass_floor=0.95)
    tracker.record(
        _stage_result(score=0.2, passed=False, stage_name="L2"),
        _stage_result(score=0.2, passed=True, stage_name="L4"),
        "sentinel-1",
        is_sentinel=True,
    )
    tracker.record(
        _stage_result(score=0.1, passed=True, stage_name="L2"),
        _stage_result(score=0.1, passed=True, stage_name="L4"),
        "regular-1",
    )

    metrics = tracker.compute_metrics()
    rows = tracker.to_jsonl_rows()
    assert metrics["sentinel_pass_rate"] == 0.0
    assert rows[0]["candidate_hash"] == "sentinel-1"
    assert "is_sentinel" in rows[0]


def test_correlation_tracker_snapshot_round_trip(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    tracker = CorrelationTracker()
    tracker.record(
        _stage_result(score=0.1, passed=True, stage_name="L2"),
        _stage_result(score=0.2, passed=True, stage_name="L4"),
        "snap-1",
    )

    snapshot = tracker.to_snapshot()
    assert snapshot.schema_version == "1.0"
    assert "descriptive_metrics" not in snapshot.model_dump()
    ref = tracker.persist_snapshot(store)
    restored = CorrelationTracker.load_snapshot(store, ref)
    assert restored.record_count == 1
    assert restored.compute_metrics()["sample_count"] == 1
    assert restored.compute_metrics()["legacy_metrics_v1"]["contract_version"] == "1.0"
    assert restored.compute_metrics()["descriptive_metrics"]["contract_version"] == "2.0"
