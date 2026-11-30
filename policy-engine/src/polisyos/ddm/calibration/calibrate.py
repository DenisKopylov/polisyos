"""Calibration harness for DDM-15.7 false-positive certification."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import random
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

BootstrapAlgorithm = Literal[
    "polisyos.ddm.mbb_lcg_v1",
    "polisyos.ddm.mbb_random_v2",
]
_LEGACY_BOOTSTRAP_ALGORITHM: BootstrapAlgorithm = "polisyos.ddm.mbb_lcg_v1"
_CURRENT_BOOTSTRAP_ALGORITHM: BootstrapAlgorithm = "polisyos.ddm.mbb_random_v2"

if TYPE_CHECKING:
    from collections.abc import Sequence


class Period(BaseModel):
    """Closed-open time period used by stationarity metadata."""

    model_config = ConfigDict(extra="forbid")

    start: datetime
    end: datetime

    @model_validator(mode="after")
    def _end_not_before_start(self) -> Period:
        if self.end < self.start:
            raise ValueError("period end must not be before start")
        return self


class StationarityRegime(BaseModel):
    """Declared stationarity regime for a calibrated monitor."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    model_version: str = Field(min_length=1)
    reference_period: Period
    calibration_period: Period
    holdout_stationary_period: Period
    seasonality_strata: list[str] = Field(default_factory=list)
    allowed_dependency_model: Literal["moving_block_bootstrap"] = "moving_block_bootstrap"
    block_length: int = Field(default=1, ge=1)
    label_delay_model: str = "empirical_delay_distribution_v1"
    invalidation_triggers: list[str] = Field(default_factory=list)


class FpTarget(BaseModel):
    """False-positive target for one detector or system alert family."""

    model_config = ConfigDict(extra="forbid")

    horizon: str = Field(min_length=1)
    alpha: float = Field(gt=0.0, lt=1.0)
    ert: float | None = Field(default=None, gt=0.0)


class EmpiricalStationaryHoldout(BaseModel):
    """Observed false-positive behavior on stationary holdout streams."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    alerts: int = Field(ge=0)
    windows: int = Field(ge=0)
    empirical_fp_rate: float = Field(ge=0.0, le=1.0)
    confidence_interval_95: tuple[float, float]
    pass_: bool = Field(alias="pass")


class UnavailableStationaryHoldout(BaseModel):
    """Typed absence when no rows were selected for the holdout period."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["unavailable"]
    windows: Literal[0] = 0
    reason: Literal[
        "no_rows_in_declared_holdout_period",
        "observation_coordinates_unavailable",
        "observation_coordinates_malformed",
        "observation_identity_reused",
        "calibration_observations_unavailable",
    ]


class CalibrationObservationCoordinate(BaseModel):
    """A row coordinate resolved from the selected finite CSV bytes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    row_number: int = Field(ge=2)
    observation_id: str = Field(min_length=1)
    stream_id: str = Field(min_length=1)
    observed_at: AwareDatetime


class CalibrationInputWindow(BaseModel):
    """Declared half-open time range and exact rows selected for one role."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: AwareDatetime
    end: AwareDatetime
    end_exclusive: Literal[True] = True
    observations: tuple[CalibrationObservationCoordinate, ...]

    @model_validator(mode="after")
    def _check_period(self) -> CalibrationInputWindow:
        if self.end <= self.start:
            raise ValueError("calibration input window must have positive duration")
        if any(not self.start <= item.observed_at < self.end for item in self.observations):
            raise ValueError("calibration observation falls outside its selected time range")
        return self


class BootstrapIndexDraw(BaseModel):
    """One reproducible resampling draw expressed in selected CSV row numbers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_stream_id: str = Field(min_length=1)
    seed: int
    sample_size: int = Field(ge=1)
    block_starts: tuple[int, ...]

    @model_validator(mode="after")
    def _check_draw_shape(self) -> BootstrapIndexDraw:
        if not self.block_starts:
            raise ValueError("bootstrap draw must contain at least one block start")
        return self


class BootstrapIndexLineage(BaseModel):
    """Reproducible moving-block resampling plan bound to source coordinates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    algorithm: BootstrapAlgorithm
    seed: int
    block_length: int = Field(ge=1)
    replicates_per_source_stream: int = Field(ge=1)
    generated_stream_count: int = Field(ge=1)
    sampled_observation_count: int = Field(ge=1)
    source_coordinate_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    index_plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    draws: tuple[BootstrapIndexDraw, ...]

class CalibrationInputProvenance(BaseModel):
    """Bounded source lineage for a calibration report, never an authority grant."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: Literal["caller_supplied_streams", "finite_csv", "finite_csv_unresolved"]
    qualification_status: Literal["unqualified"]
    qualification_reasons: tuple[
        Literal[
            "source_artifact_not_bound",
            "observation_coordinates_not_supplied",
            "csv_coordinate_columns_unavailable",
            "csv_coordinates_malformed",
            "finite_csv_does_not_establish_stationarity_or_independence",
            "observation_identity_reused",
            "holdout_observations_unavailable",
            "stream_groups_span_both_windows",
            "calibration_observations_unavailable",
            "mbb_route_unavailable",
        ],
        ...,
    ]
    source_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    source_byte_length: int | None = Field(default=None, ge=0)
    calibration_window: CalibrationInputWindow | None = None
    holdout_window: CalibrationInputWindow | None = None
    shared_stream_ids: tuple[str, ...] = ()
    source_separation: Literal[
        "not_established",
        "disjoint_observation_coordinates",
        "overlapping_observation_identity",
        "holdout_unavailable",
    ]
    calibration_method: Literal[
        "raw_empirical_quantile", "moving_block_bootstrap_quantile"
    ]
    bootstrap: BootstrapIndexLineage | None = None

    @model_validator(mode="after")
    def _check_profile_bindings(self) -> CalibrationInputProvenance:
        if self.profile == "caller_supplied_streams":
            if self.source_sha256 is not None or self.source_byte_length is not None:
                raise ValueError("caller streams cannot claim a selected file artifact")
            if self.calibration_window is not None or self.holdout_window is not None:
                raise ValueError("caller streams cannot claim resolved row coordinates")
            if self.source_separation != "not_established":
                raise ValueError("caller streams cannot establish source separation")
        if self.profile == "finite_csv":
            if self.source_sha256 is None or self.source_byte_length is None:
                raise ValueError(
                    "finite CSV provenance requires its exact artifact digest and size"
                )
            if self.calibration_window is None:
                raise ValueError("finite CSV provenance requires its declared calibration window")
            if self.holdout_window is None:
                raise ValueError("finite CSV provenance requires its declared holdout window")
            calibration_ids = {
                item.observation_id for item in self.calibration_window.observations
            }
            holdout_ids = {item.observation_id for item in self.holdout_window.observations}
            calibration_rows = {item.row_number for item in self.calibration_window.observations}
            holdout_rows = {item.row_number for item in self.holdout_window.observations}
            duplicate_calibration_ids = len(calibration_ids) != len(
                self.calibration_window.observations
            )
            duplicate_holdout_ids = len(holdout_ids) != len(self.holdout_window.observations)
            has_overlap = bool(
                calibration_ids & holdout_ids
                or calibration_rows & holdout_rows
                or duplicate_calibration_ids
                or duplicate_holdout_ids
            )
            if has_overlap and self.source_separation != "overlapping_observation_identity":
                raise ValueError("overlapping source coordinates must be classified explicitly")
            if not self.calibration_window.observations and (
                "calibration_observations_unavailable" in self.qualification_reasons
            ) and self.source_separation != "not_established":
                raise ValueError("unavailable calibration rows cannot establish separation")
            if (
                not has_overlap
                and self.holdout_window.observations
                and self.calibration_window.observations
                and self.source_separation != "disjoint_observation_coordinates"
            ):
                raise ValueError("disjoint source coordinates must be classified explicitly")
            if not has_overlap and not self.holdout_window.observations:
                has_rows = "holdout_observations_unavailable" in self.qualification_reasons
                expected_separation = "holdout_unavailable" if has_rows else "not_established"
                if self.source_separation != expected_separation:
                    raise ValueError("empty holdout must retain its precise availability status")
        if self.profile == "finite_csv_unresolved":
            if self.source_sha256 is None or self.source_byte_length is None:
                raise ValueError(
                    "unresolved CSV provenance still requires its exact artifact digest"
                )
            if self.calibration_window is not None or self.holdout_window is not None:
                raise ValueError("unresolved CSV provenance cannot claim typed time coordinates")
            if self.source_separation != "not_established" or self.bootstrap is not None:
                raise ValueError("unresolved CSV provenance cannot claim separation or MBB")
        if self.calibration_method == "moving_block_bootstrap_quantile" and self.bootstrap is None:
            raise ValueError("MBB method requires actual index-plan lineage")
        if self.calibration_method == "raw_empirical_quantile" and self.bootstrap is not None:
            raise ValueError("raw quantile method cannot carry a bootstrap execution claim")
        if self.bootstrap is not None:
            if self.profile != "finite_csv" or self.calibration_window is None:
                raise ValueError("MBB lineage requires selected finite CSV coordinates")
            if _observation_coordinate_digest(self.calibration_window.observations) != (
                self.bootstrap.source_coordinate_sha256
            ):
                raise ValueError("MBB source-coordinate digest disagrees with calibration rows")
            _validate_bootstrap_draw_sources(self.calibration_window, self.bootstrap)
            if len(self.bootstrap.draws) != self.bootstrap.generated_stream_count:
                raise ValueError("bootstrap draw count disagrees with its summary")
            if sum(draw.sample_size for draw in self.bootstrap.draws) != (
                self.bootstrap.sampled_observation_count
            ):
                raise ValueError("bootstrap sampled count disagrees with its draws")
            if _bootstrap_index_plan_digest(self.bootstrap.draws) != (
                self.bootstrap.index_plan_sha256
            ):
                raise ValueError("bootstrap index plan digest does not match its actual draws")
        return self


class SyntheticDelayResult(BaseModel):
    """Synthetic power/delay diagnostic."""

    model_config = ConfigDict(extra="forbid")

    min_detectable_shift: float = Field(ge=0.0)
    median_delay_windows: int = Field(ge=0)


class DetectionDelayTests(BaseModel):
    """Synthetic drift-injection delay diagnostics."""

    model_config = ConfigDict(extra="forbid")

    synthetic_covariate_shift: SyntheticDelayResult
    synthetic_concept_shift: SyntheticDelayResult


class CalibrationExpiration(BaseModel):
    """Calibration validity metadata."""

    model_config = ConfigDict(extra="forbid")

    valid_until: datetime
    invalidation_triggers: list[str] = Field(default_factory=list)


class CalibrationReport(BaseModel):
    """Versioned DDM-15.7 calibration report."""

    model_config = ConfigDict(extra="forbid")

    # Legacy reports may omit the subject identity, but such reports are not
    # eligible for a current registry decision.  The producer below always
    # copies these fields from the declared stationarity regime.
    model_id: str | None = Field(default=None, min_length=1)
    model_version: str | None = Field(default=None, min_length=1)
    detector_id: str = Field(min_length=1)
    stationarity_regime_id: str = Field(min_length=1)
    fp_target: FpTarget
    threshold: float
    time_varying_thresholds: list[float] = Field(default_factory=list)
    observed_average_run_length: float | None = Field(default=None, ge=0.0)
    empirical_stationary_holdout: EmpiricalStationaryHoldout | UnavailableStationaryHoldout
    detection_delay_tests: DetectionDelayTests
    expiration: CalibrationExpiration
    calibration_method: str = "moving_block_bootstrap_quantile"
    random_seed: int = 0
    block_length: int = Field(default=1, ge=1)
    input_provenance: CalibrationInputProvenance | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _check_input_method(self) -> CalibrationReport:
        if (
            self.input_provenance is not None
            and self.input_provenance.calibration_method != self.calibration_method
        ):
            raise ValueError("calibration method disagrees with its input provenance")
        if self.input_provenance is not None and self.input_provenance.bootstrap is not None:
            bootstrap = self.input_provenance.bootstrap
            if self.random_seed != bootstrap.seed or self.block_length != bootstrap.block_length:
                raise ValueError("report seed/block length disagrees with its MBB lineage")
        return self


@dataclass(frozen=True)
class _StatisticObservation:
    """One parsed selected-file statistic with its physical row coordinate."""

    coordinate: CalibrationObservationCoordinate
    statistic: float


def calibrate_detector(
    *,
    detector_id: str,
    stationarity_regime: StationarityRegime,
    fp_target: FpTarget,
    calibration_streams: list[list[float]],
    holdout_streams: list[list[float]],
    seed: int = 0,
) -> CalibrationReport:
    """Compute a raw empirical threshold and its supplied holdout diagnostics."""

    _require_streams(calibration_streams, "calibration_streams")
    if holdout_streams:
        _require_streams(holdout_streams, "holdout_streams")
    threshold = max_statistic_quantile(calibration_streams, 1.0 - fp_target.alpha)
    time_thresholds = time_varying_thresholds(calibration_streams, 1.0 - fp_target.alpha)
    if holdout_streams:
        holdout_alerts = sum(
            1 for stream in holdout_streams if first_alarm_index(stream, threshold) is not None
        )
        holdout_windows = len(holdout_streams)
        empirical_fp_rate = holdout_alerts / holdout_windows
        confidence_interval = binomial_wilson_interval(holdout_alerts, holdout_windows)
        observed_arl = average_run_length(holdout_streams, threshold)
        pass_holdout = confidence_interval[1] <= fp_target.alpha
        holdout_result: EmpiricalStationaryHoldout | UnavailableStationaryHoldout = (
            EmpiricalStationaryHoldout(
                alerts=holdout_alerts,
                windows=holdout_windows,
                empirical_fp_rate=empirical_fp_rate,
                confidence_interval_95=confidence_interval,
                pass_=pass_holdout,
            )
        )
    else:
        observed_arl = None
        holdout_result = UnavailableStationaryHoldout(
            status="unavailable",
            reason="no_rows_in_declared_holdout_period",
        )
    valid_until = stationarity_regime.holdout_stationary_period.end + timedelta(days=30)

    return CalibrationReport(
        model_id=stationarity_regime.model_id,
        model_version=stationarity_regime.model_version,
        detector_id=detector_id,
        stationarity_regime_id=stationarity_regime.id,
        fp_target=fp_target,
        threshold=threshold,
        time_varying_thresholds=time_thresholds,
        observed_average_run_length=observed_arl,
        empirical_stationary_holdout=holdout_result,
        detection_delay_tests=DetectionDelayTests(
            synthetic_covariate_shift=synthetic_delay_test(
                calibration_streams[0],
                threshold=threshold,
                shift=0.25,
            ),
            synthetic_concept_shift=synthetic_delay_test(
                calibration_streams[0],
                threshold=threshold,
                shift=0.50,
            ),
        ),
        expiration=CalibrationExpiration(
            valid_until=valid_until,
            invalidation_triggers=list(stationarity_regime.invalidation_triggers),
        ),
        random_seed=seed,
        block_length=stationarity_regime.block_length,
        calibration_method="raw_empirical_quantile",
        input_provenance=_caller_stream_provenance(),
    )


def calibrate_detector_from_csv(
    *,
    detector_id: str,
    stationarity_regime: StationarityRegime,
    fp_target: FpTarget,
    statistic_csv: Path,
    statistic_column: str = "statistic",
    stream_column: str = "stream_id",
    observation_id_column: str = "observation_id",
    observed_at_column: str = "observed_at",
    calibration_method: Literal[
        "raw_empirical_quantile", "moving_block_bootstrap_quantile"
    ] = "raw_empirical_quantile",
    bootstrap_streams: int = 100,
    seed: int = 0,
) -> CalibrationReport:
    """Calibrate from selected CSV bytes and retain their finite row lineage."""

    source_bytes = statistic_csv.read_bytes()
    source_digest = hashlib.sha256(source_bytes).hexdigest()
    parsed_rows, parse_reason = _parse_statistic_observations(
        source_bytes,
        statistic_column=statistic_column,
        stream_column=stream_column,
        observation_id_column=observation_id_column,
        observed_at_column=observed_at_column,
    )

    if parsed_rows is None:
        if parse_reason == "csv_coordinate_columns_unavailable":
            reason: Literal[
                "observation_coordinates_unavailable",
                "observation_coordinates_malformed",
            ] = "observation_coordinates_unavailable"
            qualification_reason: Literal[
                "csv_coordinate_columns_unavailable", "csv_coordinates_malformed"
            ] = "csv_coordinate_columns_unavailable"
        else:
            reason = "observation_coordinates_malformed"
            qualification_reason = "csv_coordinates_malformed"
        return _unresolved_csv_report(
            source_bytes=source_bytes,
            source_digest=source_digest,
            detector_id=detector_id,
            stationarity_regime=stationarity_regime,
            fp_target=fp_target,
            statistic_column=statistic_column,
            stream_column=stream_column,
            seed=seed,
            unavailable_reason=reason,
            qualification_reason=qualification_reason,
            mbb_requested=calibration_method == "moving_block_bootstrap_quantile",
        )

    try:
        _validate_input_periods(stationarity_regime)
    except ValueError:
        return _unresolved_csv_report(
            source_bytes=source_bytes,
            source_digest=source_digest,
            detector_id=detector_id,
            stationarity_regime=stationarity_regime,
            fp_target=fp_target,
            statistic_column=statistic_column,
            stream_column=stream_column,
            seed=seed,
            unavailable_reason="observation_coordinates_malformed",
            qualification_reason="csv_coordinates_malformed",
            mbb_requested=calibration_method == "moving_block_bootstrap_quantile",
        )
    calibration_start = _require_aware(stationarity_regime.calibration_period.start)
    calibration_end = _require_aware(stationarity_regime.calibration_period.end)
    holdout_start = _require_aware(stationarity_regime.holdout_stationary_period.start)
    holdout_end = _require_aware(stationarity_regime.holdout_stationary_period.end)
    if calibration_end <= calibration_start or holdout_end <= holdout_start:
        raise ValueError("calibration and holdout periods must have positive duration")

    calibration_rows = [
        row
        for row in parsed_rows
        if calibration_start <= row.coordinate.observed_at < calibration_end
    ]
    holdout_rows = [
        row for row in parsed_rows if holdout_start <= row.coordinate.observed_at < holdout_end
    ]
    if not calibration_rows:
        raise ValueError("no statistic observations in the declared calibration period")

    calibration_groups = _group_statistic_observations(calibration_rows)
    holdout_groups = _group_statistic_observations(holdout_rows)
    holdout_streams = [
        [row.statistic for row in holdout_groups[stream_id]] for stream_id in sorted(holdout_groups)
    ]
    calibration_window = CalibrationInputWindow(
        start=calibration_start,
        end=calibration_end,
        observations=tuple(row.coordinate for row in calibration_rows),
    )
    holdout_window = CalibrationInputWindow(
        start=holdout_start,
        end=holdout_end,
        observations=tuple(row.coordinate for row in holdout_rows),
    )
    reasons = ["finite_csv_does_not_establish_stationarity_or_independence"]
    calibration_ids = [row.coordinate.observation_id for row in calibration_rows]
    holdout_ids = [row.coordinate.observation_id for row in holdout_rows]
    duplicate_identity = (
        len(calibration_ids) != len(set(calibration_ids))
        or len(holdout_ids) != len(set(holdout_ids))
        or bool(set(calibration_ids) & set(holdout_ids))
    )
    shared_stream_ids = tuple(sorted(set(calibration_groups) & set(holdout_groups)))
    if not holdout_rows:
        reasons.append("holdout_observations_unavailable")
    source_separation = (
        "overlapping_observation_identity"
        if duplicate_identity
        else "holdout_unavailable"
        if not holdout_rows
        else "disjoint_observation_coordinates"
    )

    bootstrap_lineage = None
    holdout_has_result = bool(holdout_rows) and not duplicate_identity
    if calibration_method == "raw_empirical_quantile":
        calibration_streams = [
            [row.statistic for row in calibration_groups[stream_id]]
            for stream_id in sorted(calibration_groups)
        ]
    else:
        if bootstrap_streams < 1:
            raise ValueError("bootstrap_streams must be positive")
        calibration_streams, bootstrap_lineage = _bootstrap_calibration_streams(
            calibration_groups,
            calibration_window=calibration_window,
            block_length=stationarity_regime.block_length,
            replicates_per_source_stream=bootstrap_streams,
            seed=seed,
        )

    if duplicate_identity:
        reasons.append("observation_identity_reused")
    if shared_stream_ids:
        reasons.append("stream_groups_span_both_windows")

    report = calibrate_detector(
        detector_id=detector_id,
        stationarity_regime=stationarity_regime,
        fp_target=fp_target,
        calibration_streams=calibration_streams,
        holdout_streams=holdout_streams if holdout_has_result else [],
        seed=seed,
    )
    if duplicate_identity:
        report = _with_unavailable_holdout_reason(
            report,
            reason="observation_identity_reused",
        )
    provenance = CalibrationInputProvenance(
        profile="finite_csv",
        qualification_status="unqualified",
        qualification_reasons=tuple(dict.fromkeys(reasons)),
        source_sha256=source_digest,
        source_byte_length=len(source_bytes),
        calibration_window=calibration_window,
        holdout_window=holdout_window,
        shared_stream_ids=shared_stream_ids,
        source_separation=source_separation,
        calibration_method=calibration_method,
        bootstrap=bootstrap_lineage,
    )
    return _bind_input_provenance(
        report,
        provenance=provenance,
        calibration_method=calibration_method,
    )


def _unresolved_csv_report(
    *,
    source_bytes: bytes,
    source_digest: str,
    detector_id: str,
    stationarity_regime: StationarityRegime,
    fp_target: FpTarget,
    statistic_column: str,
    stream_column: str,
    seed: int,
    unavailable_reason: Literal[
        "observation_coordinates_unavailable",
        "observation_coordinates_malformed",
        "calibration_observations_unavailable",
    ],
    qualification_reason: Literal[
        "csv_coordinate_columns_unavailable",
        "csv_coordinates_malformed",
        "calibration_observations_unavailable",
    ],
    mbb_requested: bool = False,
) -> CalibrationReport:
    """Retain a raw threshold while recording that no holdout was resolved."""

    streams = _load_statistic_streams_from_bytes(
        source_bytes,
        statistic_column=statistic_column,
        stream_column=stream_column,
    )
    report = calibrate_detector(
        detector_id=detector_id,
        stationarity_regime=stationarity_regime,
        fp_target=fp_target,
        calibration_streams=streams,
        holdout_streams=[],
        seed=seed,
    )
    report = _with_unavailable_holdout_reason(report, reason=unavailable_reason)
    reasons = [
        "finite_csv_does_not_establish_stationarity_or_independence",
        qualification_reason,
    ]
    if mbb_requested:
        reasons.append("mbb_route_unavailable")
    provenance = CalibrationInputProvenance(
        profile="finite_csv_unresolved",
        qualification_status="unqualified",
        qualification_reasons=tuple(dict.fromkeys(reasons)),
        source_sha256=source_digest,
        source_byte_length=len(source_bytes),
        source_separation="not_established",
        calibration_method="raw_empirical_quantile",
    )
    return _bind_input_provenance(
        report,
        provenance=provenance,
        calibration_method="raw_empirical_quantile",
    )


def _with_unavailable_holdout_reason(
    report: CalibrationReport,
    *,
    reason: Literal[
        "no_rows_in_declared_holdout_period",
        "observation_coordinates_unavailable",
        "observation_coordinates_malformed",
        "observation_identity_reused",
        "calibration_observations_unavailable",
    ],
) -> CalibrationReport:
    payload = report.model_dump(mode="python")
    payload["empirical_stationary_holdout"] = UnavailableStationaryHoldout(
        status="unavailable",
        reason=reason,
    ).model_dump(mode="python")
    return CalibrationReport.model_validate(payload)


def moving_block_bootstrap(
    values: list[float],
    *,
    block_length: int,
    sample_size: int,
    seed: int = 0,
    algorithm: BootstrapAlgorithm = _CURRENT_BOOTSTRAP_ALGORITHM,
) -> list[float]:
    """Sample a stream with replacement while preserving local autocorrelation.

    Args:
        values: Finite stationary observations in time order.
        block_length: Number of adjacent observations kept in each sampled block.
        sample_size: Number of observations in the returned stream.
        seed: Deterministic seed for the selected sampling algorithm.
        algorithm: Versioned sampler. The default is the current v2 sampler;
            select v1 to reproduce the previous seeded sequence.
    """

    sampled_values, _ = moving_block_bootstrap_with_indices(
        values,
        block_length=block_length,
        sample_size=sample_size,
        seed=seed,
        algorithm=algorithm,
    )
    return sampled_values


def moving_block_bootstrap_with_indices(
    values: list[float],
    *,
    block_length: int,
    sample_size: int,
    seed: int = 0,
    algorithm: BootstrapAlgorithm = _CURRENT_BOOTSTRAP_ALGORITHM,
) -> tuple[list[float], list[int]]:
    """Return a bootstrap sample and the exact source indices used to build it.

    Args:
        values: Finite stationary observations in time order.
        block_length: Number of adjacent observations kept in each sampled block.
        sample_size: Number of observations in the returned stream.
        seed: Deterministic seed for the selected sampling algorithm.
        algorithm: Versioned sampler. The default is the current v2 sampler;
            select v1 to reproduce the previous seeded sequence.
    """

    if not values:
        raise ValueError("values must not be empty")
    if block_length <= 0:
        raise ValueError("block_length must be positive")
    if block_length > len(values):
        raise ValueError("block_length cannot exceed the source stream length")
    if sample_size <= 0:
        raise ValueError("sample_size must be positive")

    sampled_indices, _ = _derive_mbb_indices(
        len(values),
        block_length=block_length,
        sample_size=sample_size,
        seed=seed,
        algorithm=algorithm,
    )
    return [values[index] for index in sampled_indices], sampled_indices


def bootstrap_stationary_streams(
    values: list[float],
    *,
    block_length: int,
    stream_length: int,
    n_streams: int,
    seed: int = 0,
    algorithm: BootstrapAlgorithm = _CURRENT_BOOTSTRAP_ALGORITHM,
) -> list[list[float]]:
    """Create no-drift replay streams from one stationary statistic series.

    Args:
        values: Finite stationary observations in time order.
        block_length: Number of adjacent observations kept in each sampled block.
        stream_length: Number of observations in each returned stream.
        n_streams: Number of independent seeded streams to create.
        seed: Base deterministic seed.
        algorithm: Versioned sampler. The default is the current v2 sampler;
            select v1 to reproduce the previous seeded sequences.
    """

    if n_streams <= 0:
        raise ValueError("n_streams must be positive")
    return [
        moving_block_bootstrap(
            values,
            block_length=block_length,
            sample_size=stream_length,
            seed=seed + index,
            algorithm=algorithm,
        )
        for index in range(n_streams)
    ]


def stratified_bootstrap_stationary_streams(
    strata_values: dict[str, list[float]],
    *,
    block_length: int,
    stream_length: int,
    n_streams: int,
    seed: int = 0,
    algorithm: BootstrapAlgorithm = _CURRENT_BOOTSTRAP_ALGORITHM,
) -> list[list[float]]:
    """Create no-drift streams by bootstrapping within declared strata.

    The current algorithm samples contiguous blocks within each stratum before
    interleaving the strata. The legacy identity retains the previous seeded
    output for replay.

    Args:
        strata_values: Nonempty time-ordered observations per declared stratum.
        block_length: Number of adjacent within-stratum observations per block.
        stream_length: Number of interleaved observations in each output.
        n_streams: Number of independently seeded streams to create.
        seed: Base deterministic seed.
        algorithm: Versioned sampler. The default is the current v2 sampler;
            select v1 to reproduce the previous seeded sequences.
    """

    if not strata_values:
        raise ValueError("strata_values must not be empty")
    if any(not values for values in strata_values.values()):
        raise ValueError("strata_values must not contain empty strata")
    if n_streams <= 0:
        raise ValueError("n_streams must be positive")

    strata = sorted(strata_values)
    streams: list[list[float]] = []
    for stream_index in range(n_streams):
        if algorithm == _LEGACY_BOOTSTRAP_ALGORITHM:
            stream: list[float] = []
            for offset in range(stream_length):
                stratum = strata[offset % len(strata)]
                sample = moving_block_bootstrap(
                    strata_values[stratum],
                    block_length=block_length,
                    sample_size=1,
                    seed=seed + stream_index * stream_length + offset,
                    algorithm=algorithm,
                )
                stream.extend(sample)
            streams.append(stream)
            continue

        sampled_by_offset: dict[int, float] = {}
        for stratum_index, stratum in enumerate(strata):
            offsets = range(stratum_index, stream_length, len(strata))
            if not offsets:
                continue
            sampled_values = moving_block_bootstrap(
                strata_values[stratum],
                block_length=block_length,
                sample_size=len(offsets),
                seed=seed + stream_index * len(strata) + stratum_index,
                algorithm=algorithm,
            )
            sampled_by_offset.update(zip(offsets, sampled_values, strict=True))
        streams.append([sampled_by_offset[offset] for offset in range(stream_length)])
    return streams


def max_statistic_quantile(streams: list[list[float]], quantile: float) -> float:
    """Return a quantile of per-stream maximum statistics."""

    _require_streams(streams, "streams")
    if quantile <= 0.0 or quantile >= 1.0:
        raise ValueError("quantile must be inside (0, 1)")
    maxima = sorted(max(stream) for stream in streams)
    index = min(len(maxima) - 1, max(0, math.ceil(quantile * len(maxima)) - 1))
    return maxima[index]


def time_varying_thresholds(streams: list[list[float]], quantile: float) -> list[float]:
    """Compute per-time thresholds for sequential online monitoring."""

    _require_streams(streams, "streams")
    horizon = max(len(stream) for stream in streams)
    thresholds: list[float] = []
    for index in range(horizon):
        values_at_index = [stream[index] for stream in streams if index < len(stream)]
        values_at_index.sort()
        threshold_index = min(
            len(values_at_index) - 1,
            max(0, math.ceil(quantile * len(values_at_index)) - 1),
        )
        thresholds.append(values_at_index[threshold_index])
    return thresholds


def first_alarm_index(stream: list[float], threshold: float) -> int | None:
    """Return the first threshold-crossing index or None."""

    for index, value in enumerate(stream):
        if value > threshold:
            return index
    return None


def first_alarm_index_with_thresholds(
    stream: list[float],
    thresholds: list[float],
) -> int | None:
    """Return the first index crossing its matching time-varying threshold."""

    if not thresholds:
        raise ValueError("thresholds must not be empty")
    for index, value in enumerate(stream):
        threshold = thresholds[min(index, len(thresholds) - 1)]
        if value > threshold:
            return index
    return None


def average_run_length(streams: list[list[float]], threshold: float) -> float:
    """Estimate average run length before false alarm on replay streams."""

    _require_streams(streams, "streams")
    run_lengths: list[int] = []
    for stream in streams:
        alarm_index = first_alarm_index(stream, threshold)
        run_lengths.append(len(stream) if alarm_index is None else alarm_index + 1)
    return sum(run_lengths) / len(run_lengths)


def binomial_wilson_interval(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for an empirical alert probability."""

    if n <= 0:
        raise ValueError("n must be positive")
    if successes < 0 or successes > n:
        raise ValueError("successes must be in [0, n]")
    phat = successes / n
    denominator = 1.0 + z**2 / n
    centre = phat + z**2 / (2.0 * n)
    radius = z * math.sqrt((phat * (1.0 - phat) + z**2 / (4.0 * n)) / n)
    low = (centre - radius) / denominator
    high = (centre + radius) / denominator
    return max(0.0, low), min(1.0, high)


def synthetic_delay_test(
    stationary_stream: list[float],
    *,
    threshold: float,
    shift: float,
) -> SyntheticDelayResult:
    """Inject a simple mean shift and report threshold-crossing delay."""

    if not stationary_stream:
        raise ValueError("stationary_stream must not be empty")
    change_point = len(stationary_stream) // 2
    shifted = [
        value if index < change_point else value + shift
        for index, value in enumerate(stationary_stream)
    ]
    alarm_index = first_alarm_index(shifted[change_point:], threshold)
    delay = len(stationary_stream) if alarm_index is None else alarm_index + 1
    return SyntheticDelayResult(min_detectable_shift=shift, median_delay_windows=delay)


def load_statistic_streams(
    path: Path,
    *,
    statistic_column: str,
    stream_column: str,
) -> list[list[float]]:
    """Load statistic streams from a CSV file."""

    return _load_statistic_streams_from_bytes(
        path.read_bytes(),
        statistic_column=statistic_column,
        stream_column=stream_column,
    )


def main(argv: list[str] | None = None) -> int:
    """Run detector calibration from the command line."""

    parser = argparse.ArgumentParser(description="Calibrate a DDM-15.7 detector")
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--model-version", default="unknown")
    parser.add_argument("--detector-id", required=True)
    parser.add_argument("--stationarity-regime", required=True)
    parser.add_argument("--reference-period", required=True)
    parser.add_argument("--calibration-period", required=True)
    parser.add_argument("--holdout-period", required=True)
    parser.add_argument("--target-fp-budget", required=True, type=float)
    parser.add_argument("--seasonality-strata", default="")
    parser.add_argument("--block-length", required=True, type=int)
    parser.add_argument("--statistic-csv", required=True)
    parser.add_argument("--statistic-column", default="statistic")
    parser.add_argument("--stream-column", default="stream_id")
    parser.add_argument("--observation-id-column", default="observation_id")
    parser.add_argument("--observed-at-column", default="observed_at")
    parser.add_argument(
        "--calibration-method",
        choices=("raw_empirical_quantile", "moving_block_bootstrap_quantile"),
        default="raw_empirical_quantile",
    )
    parser.add_argument("--bootstrap-streams", type=int, default=100)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)

    regime = StationarityRegime(
        id=args.stationarity_regime,
        model_id=args.model_id,
        model_version=args.model_version,
        reference_period=_parse_period(args.reference_period),
        calibration_period=_parse_period(args.calibration_period),
        holdout_stationary_period=_parse_period(args.holdout_period),
        seasonality_strata=_split_csv(args.seasonality_strata),
        block_length=args.block_length,
        invalidation_triggers=[
            "model_version_change",
            "feature_transform_change",
            "upstream_schema_change",
            "label_delay_distribution_shift",
            "business_policy_change",
        ],
    )
    report = calibrate_detector_from_csv(
        detector_id=args.detector_id,
        stationarity_regime=regime,
        fp_target=FpTarget(horizon="30d", alpha=args.target_fp_budget),
        statistic_csv=Path(args.statistic_csv),
        statistic_column=args.statistic_column,
        stream_column=args.stream_column,
        observation_id_column=args.observation_id_column,
        observed_at_column=args.observed_at_column,
        calibration_method=args.calibration_method,
        bootstrap_streams=args.bootstrap_streams,
        seed=args.seed,
    )
    Path(args.output).write_text(
        json.dumps(report.model_dump(mode="json", by_alias=True), indent=2),
        encoding="utf-8",
    )
    return 0


class _DeterministicRng:
    """Tiny deterministic generator for reproducible bootstrap sampling."""

    def __init__(self, seed: int) -> None:
        self._state = seed & 0x7FFFFFFF

    def randrange(self, stop: int) -> int:
        if stop <= 0:
            raise ValueError("stop must be positive")
        self._state = (1103515245 * self._state + 12345) & 0x7FFFFFFF
        return self._state % stop


def _derive_mbb_indices(
    source_length: int,
    *,
    block_length: int,
    sample_size: int,
    seed: int,
    algorithm: BootstrapAlgorithm,
) -> tuple[list[int], list[int]]:
    if source_length <= 0:
        raise ValueError("source stream must not be empty")
    if block_length <= 0 or block_length > source_length:
        raise ValueError("block length must be within the source stream length")
    if sample_size <= 0:
        raise ValueError("sample_size must be positive")

    if algorithm == _LEGACY_BOOTSTRAP_ALGORITHM:
        rng: _DeterministicRng | random.Random = _DeterministicRng(seed)
    elif algorithm == _CURRENT_BOOTSTRAP_ALGORITHM:
        rng = random.Random(seed)  # noqa: S311 - simulation sampling is not security-sensitive
    else:
        raise ValueError(f"unsupported bootstrap algorithm: {algorithm}")
    sampled_indices: list[int] = []
    block_starts: list[int] = []
    max_start = source_length - block_length + 1
    while len(sampled_indices) < sample_size:
        start = rng.randrange(max_start)
        block_starts.append(start)
        sampled_indices.extend(range(start, start + block_length))
    return sampled_indices[:sample_size], block_starts


def _parse_period(raw: str) -> Period:
    parts = [part.strip() for part in raw.split(",", maxsplit=1)]
    if len(parts) != 2:
        raise ValueError("period must be formatted as start,end")
    return Period(start=datetime.fromisoformat(parts[0]), end=datetime.fromisoformat(parts[1]))


def _split_csv(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _require_streams(streams: list[list[float]], name: str) -> None:
    if not streams:
        raise ValueError(f"{name} must not be empty")
    if any(not stream for stream in streams):
        raise ValueError(f"{name} must not contain empty streams")


def _caller_stream_provenance() -> CalibrationInputProvenance:
    """Label numeric-only calls whose source coordinates were not resolved."""

    return CalibrationInputProvenance(
        profile="caller_supplied_streams",
        qualification_status="unqualified",
        qualification_reasons=("source_artifact_not_bound", "observation_coordinates_not_supplied"),
        source_separation="not_established",
        calibration_method="raw_empirical_quantile",
    )


def _bind_input_provenance(
    report: CalibrationReport,
    *,
    provenance: CalibrationInputProvenance,
    calibration_method: Literal[
        "raw_empirical_quantile", "moving_block_bootstrap_quantile"
    ],
) -> CalibrationReport:
    """Attach producer-created lineage and validate its method binding."""

    payload = report.model_dump(mode="python")
    payload["input_provenance"] = provenance.model_dump(mode="python")
    payload["calibration_method"] = calibration_method
    return CalibrationReport.model_validate(payload)


def _validate_input_periods(regime: StationarityRegime) -> None:
    """Require timezone-aware nonempty periods for a source-resolved CSV route."""

    periods = (
        regime.calibration_period,
        regime.holdout_stationary_period,
    )
    for period in periods:
        start = _require_aware(period.start)
        end = _require_aware(period.end)
        if end <= start:
            raise ValueError("calibration and holdout periods must have positive duration")


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("source observation and selection times must include a timezone")
    return value


def _parse_statistic_observations(
    source_bytes: bytes,
    *,
    statistic_column: str,
    stream_column: str,
    observation_id_column: str,
    observed_at_column: str,
) -> tuple[list[_StatisticObservation] | None, str]:
    """Parse typed observation coordinates, or name the missing coordinate seam."""

    try:
        text = source_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, "csv_coordinates_malformed"
    reader = csv.DictReader(io.StringIO(text, newline=""))
    fieldnames = reader.fieldnames or []
    required = (
        statistic_column,
        stream_column,
        observation_id_column,
        observed_at_column,
    )
    if len(set(required)) != len(required) or len(set(fieldnames)) != len(fieldnames):
        return None, "csv_coordinates_malformed"
    if any(name not in fieldnames for name in required):
        return None, "csv_coordinate_columns_unavailable"

    observations: list[_StatisticObservation] = []
    try:
        for row_number, row in enumerate(reader, start=2):
            if None in row or any(row.get(name) is None for name in required):
                return None, "csv_coordinates_malformed"
            stream_id = row[stream_column].strip()
            observation_id = row[observation_id_column].strip()
            timestamp_text = row[observed_at_column].strip()
            if not stream_id or not observation_id or not timestamp_text:
                return None, "csv_coordinates_malformed"
            timestamp = datetime.fromisoformat(timestamp_text.replace("Z", "+00:00"))
            _require_aware(timestamp)
            statistic = float(row[statistic_column])
            if not math.isfinite(statistic):
                raise ValueError("statistic must be finite")
            coordinate = CalibrationObservationCoordinate(
                row_number=row_number,
                observation_id=observation_id,
                stream_id=stream_id,
                observed_at=timestamp,
            )
            observations.append(_StatisticObservation(coordinate, statistic))
    except (TypeError, ValueError):
        return None, "csv_coordinates_malformed"
    return observations, ""


def _load_statistic_streams_from_bytes(
    source_bytes: bytes,
    *,
    statistic_column: str,
    stream_column: str,
) -> list[list[float]]:
    """Read numeric-only CSV groups when typed observation columns are absent."""

    try:
        text = source_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("statistic CSV must be UTF-8") from exc
    grouped: dict[str, list[float]] = {}
    reader = csv.DictReader(io.StringIO(text, newline=""))
    for row in reader:
        stream_id = row.get(stream_column)
        statistic = row.get(statistic_column)
        if stream_id is None or statistic is None or not stream_id.strip():
            raise ValueError("CSV is missing required statistic or stream column")
        value = float(statistic)
        if not math.isfinite(value):
            raise ValueError("statistic values must be finite")
        grouped.setdefault(stream_id.strip(), []).append(value)
    return list(grouped.values())


def _group_statistic_observations(
    observations: Sequence[_StatisticObservation],
) -> dict[str, list[_StatisticObservation]]:
    grouped: dict[str, list[_StatisticObservation]] = defaultdict(list)
    for observation in observations:
        grouped[observation.coordinate.stream_id].append(observation)
    return {
        stream_id: sorted(
            rows,
            key=lambda row: (row.coordinate.observed_at, row.coordinate.row_number),
        )
        for stream_id, rows in grouped.items()
    }


def _observation_coordinate_digest(
    coordinates: Sequence[CalibrationObservationCoordinate],
) -> str:
    payload = [coordinate.model_dump(mode="json") for coordinate in coordinates]
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


def _bootstrap_index_plan_digest(draws: Sequence[BootstrapIndexDraw]) -> str:
    payload = [draw.model_dump(mode="json") for draw in draws]
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _validate_bootstrap_draw_sources(
    calibration_window: CalibrationInputWindow,
    lineage: BootstrapIndexLineage,
) -> None:
    groups: dict[str, list[CalibrationObservationCoordinate]] = defaultdict(list)
    for coordinate in calibration_window.observations:
        groups[coordinate.stream_id].append(coordinate)
    ordered_groups = {
        stream_id: sorted(
            coordinates,
            key=lambda coordinate: (coordinate.observed_at, coordinate.row_number),
        )
        for stream_id, coordinates in groups.items()
    }
    if not ordered_groups:
        raise ValueError("MBB lineage has no source streams")
    expected_pairs = [
        (stream_id, replicate)
        for stream_id in sorted(ordered_groups)
        for replicate in range(lineage.replicates_per_source_stream)
    ]
    if len(expected_pairs) != len(lineage.draws):
        raise ValueError("MBB replicate count disagrees with selected source streams")
    for index, (draw, expected_pair) in enumerate(zip(lineage.draws, expected_pairs, strict=True)):
        stream_id, _ = expected_pair
        if draw.source_stream_id != stream_id or draw.seed != lineage.seed + index:
            raise ValueError("MBB draw identity or seed does not match its declared plan")
        source_rows = ordered_groups[stream_id]
        expected_indices, expected_starts = _derive_mbb_indices(
            len(source_rows),
            block_length=lineage.block_length,
            sample_size=draw.sample_size,
            seed=draw.seed,
            algorithm=lineage.algorithm,
        )
        if draw.block_starts != tuple(expected_starts):
            raise ValueError("MBB block starts do not follow the declared algorithm and seed")
        if draw.sample_size != len(expected_indices):
            raise ValueError("MBB sample size does not match its deterministic source indices")


def _bootstrap_calibration_streams(
    calibration_groups: dict[str, list[_StatisticObservation]],
    *,
    calibration_window: CalibrationInputWindow,
    block_length: int,
    replicates_per_source_stream: int,
    seed: int,
) -> tuple[list[list[float]], BootstrapIndexLineage]:
    streams: list[list[float]] = []
    draws: list[BootstrapIndexDraw] = []
    for stream_id in sorted(calibration_groups):
        source_rows = calibration_groups[stream_id]
        values = [row.statistic for row in source_rows]
        for _ in range(replicates_per_source_stream):
            draw_seed = seed + len(draws)
            sampled_values, sampled_indices = moving_block_bootstrap_with_indices(
                values,
                block_length=block_length,
                sample_size=len(values),
                seed=draw_seed,
                algorithm=_CURRENT_BOOTSTRAP_ALGORITHM,
            )
            block_offsets = range(0, len(sampled_indices), block_length)
            block_starts = tuple(sampled_indices[offset] for offset in block_offsets)
            draws.append(
                BootstrapIndexDraw(
                    source_stream_id=stream_id,
                    seed=draw_seed,
                    sample_size=len(sampled_indices),
                    block_starts=block_starts,
                )
            )
            streams.append(sampled_values)

    lineage = BootstrapIndexLineage(
        algorithm=_CURRENT_BOOTSTRAP_ALGORITHM,
        seed=seed,
        block_length=block_length,
        replicates_per_source_stream=replicates_per_source_stream,
        generated_stream_count=len(draws),
        sampled_observation_count=sum(draw.sample_size for draw in draws),
        source_coordinate_sha256=_observation_coordinate_digest(
            calibration_window.observations
        ),
        index_plan_sha256=_bootstrap_index_plan_digest(draws),
        draws=tuple(draws),
    )
    return streams, lineage


if __name__ == "__main__":
    sys.exit(main())
