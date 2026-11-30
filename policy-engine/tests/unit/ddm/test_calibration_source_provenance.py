"""Source-selection and report-lineage tests for DDM calibration."""

from __future__ import annotations

import csv
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError

from polisyos.ddm.calibration.audit import _canonical_report_digest, build_calibration_audit
from polisyos.ddm.calibration.calibrate import (
    CalibrationReport,
    EmpiricalStationaryHoldout,
    Period,
    StationarityRegime,
    UnavailableStationaryHoldout,
    main,
)
from polisyos.ddm.integration import DriftAndDegradationMonitor, MetricDirection
from polisyos.ddm.readiness import MetricBudgetPolicy

_LEGACY_REPORT_BYTES = (
    b'{"model_id":"model","model_version":"v1","detector_id":"input_mmd_global_v3",'
    b'"stationarity_regime_id":"SR-1-model-v1","fp_target":{"horizon":"30d",'
    b'"alpha":0.05,"ert":10000.0},"threshold":0.13,"time_varying_thresholds":'
    b'[0.1,0.12,0.11,0.13],"observed_average_run_length":4.0,"empirical_stationary_holdout":'
    b'{"alerts":0,"windows":100,"empirical_fp_rate":0.0,"confidence_interval_95":'
    b'[0.0,0.03699480747600191],"pass":true},"detection_delay_tests":{'
    b'"synthetic_covariate_shift":{"min_detectable_shift":0.25,"median_delay_windows":1},'
    b'"synthetic_concept_shift":{"min_detectable_shift":0.5,"median_delay_windows":1}},'
    b'"expiration":{"valid_until":"2026-05-01T00:00:00Z","invalidation_triggers":'
    b'["model_version_change"]},"calibration_method":"moving_block_bootstrap_quantile",'
    b'"random_seed":0,"block_length":2}'
)


def _regime(*, block_length: int = 2) -> StationarityRegime:
    return StationarityRegime(
        id="SR-1-model-v1",
        model_id="model",
        model_version="v1",
        reference_period=Period(
            start=datetime(2026, 1, 1, tzinfo=UTC),
            end=datetime(2026, 2, 1, tzinfo=UTC),
        ),
        calibration_period=Period(
            start=datetime(2026, 2, 1, tzinfo=UTC),
            end=datetime(2026, 3, 1, tzinfo=UTC),
        ),
        holdout_stationary_period=Period(
            start=datetime(2026, 3, 1, tzinfo=UTC),
            end=datetime(2026, 4, 1, tzinfo=UTC),
        ),
        block_length=block_length,
        invalidation_triggers=["model_version_change"],
    )


def _write_csv(path: Path, rows: list[dict[str, str]]) -> bytes:
    fieldnames = ["observation_id", "stream_id", "observed_at", "statistic"]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return path.read_bytes()


def _cli(
    source: Path,
    output: Path,
    *,
    calibration_method: str = "raw_empirical_quantile",
    alpha: float = 0.05,
    bootstrap_streams: int = 100,
    seed: int = 0,
) -> CalibrationReport:
    result = main(
        [
            "--model-id",
            "model",
            "--model-version",
            "v1",
            "--detector-id",
            "input_mmd_global_v3",
            "--stationarity-regime",
            "SR-1-model-v1",
            "--reference-period",
            "2026-01-01T00:00:00+00:00,2026-02-01T00:00:00+00:00",
            "--calibration-period",
            "2026-02-01T00:00:00+00:00,2026-03-01T00:00:00+00:00",
            "--holdout-period",
            "2026-03-01T00:00:00+00:00,2026-04-01T00:00:00+00:00",
            "--target-fp-budget",
            str(alpha),
            "--block-length",
            "2",
            "--statistic-csv",
            str(source),
            "--calibration-method",
            calibration_method,
            "--bootstrap-streams",
            str(bootstrap_streams),
            "--seed",
            str(seed),
            "--output",
            str(output),
        ]
    )
    assert result == 0
    return CalibrationReport.model_validate_json(output.read_bytes())


def _assert_saved_report_schema(report: CalibrationReport) -> None:
    schema_path = Path(__file__).parents[3] / "src/polisyos/ddm/calibration/calibration_report.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    payload = report.model_dump(mode="json", by_alias=True)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(payload)


def _rows_for_equal_value_windows() -> list[dict[str, str]]:
    rows = []
    for index in range(100):
        rows.append(
            {
                "observation_id": f"cal-observation-{index}",
                "stream_id": f"cal-stream-{index}",
                "observed_at": (datetime(2026, 2, 1, tzinfo=UTC) + timedelta(minutes=index))
                .isoformat(),
                "statistic": "0.13",
            }
        )
    for index in range(100):
        rows.append(
            {
                "observation_id": f"holdout-observation-{index}",
                "stream_id": f"holdout-stream-{index}",
                "observed_at": (datetime(2026, 3, 1, tzinfo=UTC) + timedelta(minutes=index))
                .isoformat(),
                "statistic": "0.08",
            }
        )
    return rows


def test_cli_raw_quantile_binds_exact_rows_and_keeps_equal_values(tmp_path: Path) -> None:
    source = tmp_path / "stationary.csv"
    output = tmp_path / "report.json"
    source_bytes = _write_csv(source, _rows_for_equal_value_windows())

    report = _cli(source, output)

    assert report.calibration_method == "raw_empirical_quantile"
    assert report.threshold == pytest.approx(0.13)
    assert report.input_provenance is not None
    provenance = report.input_provenance
    assert provenance.profile == "finite_csv"
    assert provenance.qualification_status == "unqualified"
    assert provenance.source_sha256 == hashlib.sha256(source_bytes).hexdigest()
    assert provenance.source_byte_length == len(source_bytes)
    assert provenance.source_separation == "disjoint_observation_coordinates"
    assert len(provenance.calibration_window.observations) == 100
    assert len(provenance.holdout_window.observations) == 100
    assert len({item.observation_id for item in provenance.calibration_window.observations}) == 100
    assert isinstance(report.empirical_stationary_holdout, EmpiricalStationaryHoldout)
    assert report.empirical_stationary_holdout.windows == 100
    assert report.empirical_stationary_holdout.alerts == 0
    assert report.empirical_stationary_holdout.empirical_fp_rate == 0.0
    assert report.empirical_stationary_holdout.pass_ is True
    assert build_calibration_audit(calibration_id="calib-csv", report=report).pass_ is False
    _assert_saved_report_schema(report)


def test_cli_selection_uses_half_open_declared_time_ranges(tmp_path: Path) -> None:
    source = tmp_path / "windows.csv"
    output = tmp_path / "report.json"
    rows = [
        {
            "observation_id": "cal-start",
            "stream_id": "cal-start-stream",
            "observed_at": "2026-02-01T00:00:00+00:00",
            "statistic": "0.1",
        },
        {
            "observation_id": "cal-end-minus-one",
            "stream_id": "cal-end-stream",
            "observed_at": "2026-02-28T23:59:00+00:00",
            "statistic": "0.2",
        },
        {
            "observation_id": "holdout-start",
            "stream_id": "holdout-start-stream",
            "observed_at": "2026-03-01T00:00:00+00:00",
            "statistic": "0.1",
        },
        {
            "observation_id": "holdout-end",
            "stream_id": "holdout-end-stream",
            "observed_at": "2026-04-01T00:00:00+00:00",
            "statistic": "0.1",
        },
    ]
    _write_csv(source, rows)

    report = _cli(source, output)

    assert report.input_provenance is not None
    assert [
        item.row_number for item in report.input_provenance.calibration_window.observations
    ] == [2, 3]
    assert [
        item.row_number for item in report.input_provenance.holdout_window.observations
    ] == [4]
    assert report.input_provenance.holdout_window.end_exclusive is True


def test_cli_refuses_relabelled_duplicate_identity_as_holdout(tmp_path: Path) -> None:
    source = tmp_path / "reused.csv"
    output = tmp_path / "report.json"
    _write_csv(
        source,
        [
            {
                "observation_id": "same-observation",
                "stream_id": "cal-label",
                "observed_at": "2026-02-02T00:00:00+00:00",
                "statistic": "0.2",
            },
            {
                "observation_id": "same-observation",
                "stream_id": "renamed-holdout-label",
                "observed_at": "2026-03-02T00:00:00+00:00",
                "statistic": "0.01",
            },
        ],
    )

    report = _cli(source, output)

    assert report.input_provenance is not None
    assert report.input_provenance.source_separation == "overlapping_observation_identity"
    assert "observation_identity_reused" in report.input_provenance.qualification_reasons
    assert isinstance(report.empirical_stationary_holdout, UnavailableStationaryHoldout)
    assert report.empirical_stationary_holdout.windows == 0
    assert report.empirical_stationary_holdout.reason == "observation_identity_reused"
    assert "empirical_fp_rate" not in report.empirical_stationary_holdout.model_dump()
    with pytest.raises(ValueError, match="audit measurement omitted"):
        build_calibration_audit(calibration_id="calib-reused", report=report)
    _assert_saved_report_schema(report)


def test_shared_stream_ids_do_not_alias_observation_coordinates(tmp_path: Path) -> None:
    source = tmp_path / "same-stream.csv"
    output = tmp_path / "report.json"
    _write_csv(
        source,
        [
            {
                "observation_id": "cal-observation",
                "stream_id": "same-series",
                "observed_at": "2026-02-02T00:00:00+00:00",
                "statistic": "0.2",
            },
            {
                "observation_id": "holdout-observation",
                "stream_id": "same-series",
                "observed_at": "2026-03-02T00:00:00+00:00",
                "statistic": "0.01",
            },
        ],
    )

    report = _cli(source, output)

    assert report.input_provenance is not None
    assert report.input_provenance.source_separation == "disjoint_observation_coordinates"
    assert report.input_provenance.shared_stream_ids == ("same-series",)
    assert "stream_groups_span_both_windows" in report.input_provenance.qualification_reasons
    assert isinstance(report.empirical_stationary_holdout, EmpiricalStationaryHoldout)
    assert report.empirical_stationary_holdout.windows == 1
    assert build_calibration_audit(calibration_id="calib-shared-stream", report=report).pass_ is False
    _assert_saved_report_schema(report)


def test_missing_holdout_has_no_rate_and_monitor_still_emits_readiness(tmp_path: Path) -> None:
    source = tmp_path / "no-holdout.csv"
    output = tmp_path / "report.json"
    _write_csv(
        source,
        [
            {
                "observation_id": "cal-1",
                "stream_id": "cal-stream",
                "observed_at": "2026-02-03T00:00:00+00:00",
                "statistic": "0.2",
            }
        ],
    )

    report = _cli(source, output)

    assert report.threshold == 0.2
    assert isinstance(report.empirical_stationary_holdout, UnavailableStationaryHoldout)
    assert report.empirical_stationary_holdout.windows == 0
    assert report.empirical_stationary_holdout.reason == "no_rows_in_declared_holdout_period"
    assert "empirical_fp_rate" not in report.empirical_stationary_holdout.model_dump()
    with pytest.raises(ValueError, match="audit measurement omitted"):
        build_calibration_audit(calibration_id="calib-no-holdout", report=report)

    readiness = DriftAndDegradationMonitor().evaluate_window(
        model_id="model",
        model_version="v1",
        metric_budget=MetricBudgetPolicy(
            model_id="model",
            model_version="v1",
            metric="accuracy",
            metric_direction=MetricDirection.HIGHER_IS_BETTER,
            reference_value=0.9,
            minimum_acceptable_value=0.8,
        ),
        timestamp=datetime(2026, 4, 10, tzinfo=UTC),
    )
    assert readiness.readiness_event is not None
    assert readiness.incident_payload is not None
    assert readiness.registry_record is None
    _assert_saved_report_schema(report)


def test_missing_calibration_rows_cannot_borrow_holdout_for_threshold(tmp_path: Path) -> None:
    source = tmp_path / "no-calibration.csv"
    _write_csv(
        source,
        [
            {
                "observation_id": "holdout-only",
                "stream_id": "holdout-stream",
                "observed_at": "2026-03-03T00:00:00+00:00",
                "statistic": "0.05",
            }
        ],
    )

    with pytest.raises(ValueError, match="no statistic observations in the declared calibration"):
        _cli(source, tmp_path / "invalid-report.json")


def test_missing_coordinates_keep_threshold_without_inventing_holdout(tmp_path: Path) -> None:
    source = tmp_path / "unresolved.csv"
    output = tmp_path / "report.json"
    source.write_text("stream_id,statistic\nstream-a,0.1\nstream-a,0.3\n", encoding="utf-8")

    report = _cli(source, output, calibration_method="moving_block_bootstrap_quantile")

    assert report.threshold == 0.3
    assert report.calibration_method == "raw_empirical_quantile"
    assert report.input_provenance is not None
    assert report.input_provenance.profile == "finite_csv_unresolved"
    assert report.input_provenance.bootstrap is None
    assert "mbb_route_unavailable" in report.input_provenance.qualification_reasons
    assert isinstance(report.empirical_stationary_holdout, UnavailableStationaryHoldout)
    assert report.empirical_stationary_holdout.reason == "observation_coordinates_unavailable"
    _assert_saved_report_schema(report)

    non_finite = tmp_path / "non-finite.csv"
    non_finite.write_text("stream_id,statistic\nstream-a,nan\n", encoding="utf-8")
    with pytest.raises(ValueError, match="statistic values must be finite"):
        _cli(non_finite, tmp_path / "invalid-report.json")


def test_cli_mbb_records_reproducible_indices_and_bound_source(tmp_path: Path) -> None:
    source = tmp_path / "mbb.csv"
    output = tmp_path / "report.json"
    source_bytes = _write_csv(
        source,
        [
            {
                "observation_id": f"cal-{index}",
                "stream_id": "cal-stream",
                "observed_at": (datetime(2026, 2, 1, tzinfo=UTC) + timedelta(minutes=index))
                .isoformat(),
                "statistic": str(value),
            }
            for index, value in enumerate((0.11, 0.12, 0.13, 0.14))
        ]
        + [
            {
                "observation_id": f"holdout-{index}",
                "stream_id": f"holdout-{index}",
                "observed_at": (datetime(2026, 3, 1, tzinfo=UTC) + timedelta(minutes=index))
                .isoformat(),
                "statistic": "0.05",
            }
            for index in range(4)
        ],
    )

    report = _cli(
        source,
        output,
        calibration_method="moving_block_bootstrap_quantile",
        alpha=0.5,
        bootstrap_streams=2,
        seed=7,
    )

    assert report.calibration_method == "moving_block_bootstrap_quantile"
    assert report.random_seed == 7
    assert report.block_length == 2
    assert report.input_provenance is not None
    provenance = report.input_provenance
    assert provenance.source_sha256 == hashlib.sha256(source_bytes).hexdigest()
    assert provenance.calibration_method == "moving_block_bootstrap_quantile"
    assert provenance.bootstrap is not None
    lineage = provenance.bootstrap
    assert lineage.algorithm == "polisyos.ddm.mbb_random_v2"
    assert lineage.seed == report.random_seed
    assert lineage.block_length == report.block_length
    assert lineage.source_coordinate_sha256 == hashlib.sha256(
        json.dumps(
            [
                item.model_dump(mode="json")
                for item in provenance.calibration_window.observations
            ],
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    assert [draw.seed for draw in lineage.draws] == [7, 8]
    assert [draw.block_starts for draw in lineage.draws] == [(1, 0), (0, 1)]
    expected_plan = [
        {
            "source_stream_id": "cal-stream",
            "seed": 7,
            "sample_size": 4,
            "block_starts": [1, 0],
        },
        {
            "source_stream_id": "cal-stream",
            "seed": 8,
            "sample_size": 4,
            "block_starts": [0, 1],
        },
    ]
    assert lineage.index_plan_sha256 == hashlib.sha256(
        json.dumps(expected_plan, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    source_rows = [item.row_number for item in provenance.calibration_window.observations]
    assert [source_rows[index] for index in (1, 2, 0, 1)] == [3, 4, 2, 3]
    assert [source_rows[index] for index in (0, 1, 1, 2)] == [2, 3, 3, 4]
    assert report.threshold == pytest.approx(0.13)
    _assert_saved_report_schema(report)

    legacy_payload = report.model_dump(mode="json")
    legacy_bootstrap = legacy_payload["input_provenance"]["bootstrap"]
    legacy_bootstrap["algorithm"] = "polisyos.ddm.mbb_lcg_v1"
    legacy_plan = [
        {
            "source_stream_id": "cal-stream",
            "seed": 7,
            "sample_size": 4,
            "block_starts": [0, 0],
        },
        {
            "source_stream_id": "cal-stream",
            "seed": 8,
            "sample_size": 4,
            "block_starts": [1, 1],
        },
    ]
    legacy_bootstrap["draws"] = legacy_plan
    legacy_bootstrap["index_plan_sha256"] = hashlib.sha256(
        json.dumps(legacy_plan, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    replayed_legacy_report = CalibrationReport.model_validate(legacy_payload)
    assert replayed_legacy_report.input_provenance is not None
    assert replayed_legacy_report.input_provenance.bootstrap is not None
    assert replayed_legacy_report.input_provenance.bootstrap.algorithm == (
        "polisyos.ddm.mbb_lcg_v1"
    )
    assert [
        draw.block_starts for draw in replayed_legacy_report.input_provenance.bootstrap.draws
    ] == [(0, 0), (1, 1)]

    payload = report.model_dump(mode="json")
    payload["random_seed"] = 8
    with pytest.raises(ValidationError, match="seed/block length"):
        CalibrationReport.model_validate(payload)

    payload = report.model_dump(mode="json")
    payload["input_provenance"]["bootstrap"]["draws"][0]["block_starts"] = [2, 2]
    with pytest.raises(ValidationError, match="block starts"):
        CalibrationReport.model_validate(payload)

    payload = report.model_dump(mode="json")
    payload["calibration_method"] = "raw_empirical_quantile"
    with pytest.raises(ValidationError, match="method disagrees"):
        CalibrationReport.model_validate(payload)


def test_legacy_report_bytes_and_canonical_digest_are_unchanged() -> None:
    report = CalibrationReport.model_validate_json(_LEGACY_REPORT_BYTES)

    assert hashlib.sha256(_LEGACY_REPORT_BYTES).hexdigest() == (
        "5737bca56020ecd0791ef7778e59a39b77e40acee2eb60217f5a7e0da8945859"
    )
    assert report.model_dump_json(by_alias=True).encode("utf-8") == _LEGACY_REPORT_BYTES
    assert "input_provenance" not in report.model_dump(mode="json")
    assert _canonical_report_digest(report) == (
        "fe79d55b95186ae0dfcd7ea4cc1fb85cbc4c11e616443a62679331b6f21b891b"
    )


def test_raw_producer_output_matches_saved_report_schema(tmp_path: Path) -> None:
    source = tmp_path / "schema.csv"
    output = tmp_path / "report.json"
    _write_csv(source, _rows_for_equal_value_windows())
    report = _cli(source, output)
    _assert_saved_report_schema(report)
