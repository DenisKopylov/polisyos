"""Replay one issued forecast against explicitly dated data revisions."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.ir.artifacts import normalize_input_refs

from .orchestrator import BacktestOrchestrator, TrustScreeningMode
from .plan import HistoricalReplaySourceSelection, HistoricalValidationPlan, PredictionSource

if TYPE_CHECKING:
    from datetime import datetime

    from polisyos.core.artifacts import FileSystemCAS

_AVAILABILITY_BASIS = "operator_normalized_release_times"


class DatedReplayVintage(BaseModel):
    """One normalized observation or published forecast with retained primary lineage."""

    ARTIFACT_KIND: ClassVar[str] = "scientist.backtest.dated_vintage"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.DatedReplayVintage"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    role: Literal["observation", "issued_forecast"]
    source_revision: str = Field(min_length=1)
    metric: str = Field(min_length=1)
    population: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    period_end: date
    available_at: AwareDatetime | None = None
    value: Decimal
    confidence_interval: tuple[Decimal, Decimal] | None = None
    confidence_level: Decimal | None = Field(default=None, gt=0, lt=1)
    method_revision: str | None = Field(default=None, min_length=1)
    calibration_basis: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _check_role(self) -> DatedReplayVintage:
        if self.role == "observation":
            if any(
                value is not None
                for value in (
                    self.confidence_interval,
                    self.confidence_level,
                    self.method_revision,
                    self.calibration_basis,
                )
            ):
                raise ValueError("dated_replay_observation_contains_forecast_fields")
            if self.available_at is not None and self.available_at.date() < self.period_end:
                raise ValueError("dated_replay_observation_precedes_period_end")
        elif (
            self.method_revision is None
            or self.calibration_basis is None
            or self.confidence_interval is None
            or self.confidence_level is None
            or not self.confidence_interval[0] <= self.value <= self.confidence_interval[1]
        ):
            raise ValueError("dated_replay_forecast_basis_incomplete")
        return self


class DatedReplaySelection(BaseModel):
    """Select immutable forecast and outcome revisions at two knowledge cutoffs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1)
    forecast_cutoff: AwareDatetime
    evaluation_cutoff: AwareDatetime
    forecast_ref: ArtifactRef
    baseline_ref: ArtifactRef
    outcome_ref: ArtifactRef

    @model_validator(mode="after")
    def _check_scope(self) -> DatedReplaySelection:
        if self.forecast_cutoff >= self.evaluation_cutoff:
            raise ValueError("dated_replay_cutoffs_unordered")
        if any(
            ref.manifest_profile_sha256 is None
            or ref.kind != DatedReplayVintage.ARTIFACT_KIND
            or ref.media_type != DatedReplayVintage.ARTIFACT_MEDIA_TYPE
            for ref in (self.forecast_ref, self.baseline_ref, self.outcome_ref)
        ):
            raise ValueError("dated_replay_exact_vintage_required")
        return self


def persist_dated_replay_vintage(
    store: FileSystemCAS, vintage: DatedReplayVintage, primary_sources: tuple[ArtifactRef, ...]
) -> ArtifactRef:
    """Store a normalized vintage linked to the exact primary release captures."""
    if not primary_sources or any(ref.manifest_profile_sha256 is None for ref in primary_sources):
        raise ValueError("dated_replay_primary_sources_required")
    for ref in primary_sources:
        store.get_bytes(ref)
    return store.put_json(
        vintage.model_dump(mode="json"),
        PutOptions(
            kind=vintage.ARTIFACT_KIND,
            media_type=vintage.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=vintage.ARTIFACT_SCHEMA_NAME,
                version=vintage.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[
                input_ref_from_artifact_ref(ref, role="primary_source") for ref in primary_sources
            ],
        ),
        return_selected_profile=True,
    )


def _read_vintage(store: FileSystemCAS, ref: ArtifactRef) -> DatedReplayVintage:
    vintage = validate_core_model_json_artifact(DatedReplayVintage, store, ref)
    inputs = store.get_manifest(ref).inputs
    if not inputs:
        raise ValueError("dated_replay_primary_sources_required")
    for edge in inputs:
        profile = edge.manifest_profile_sha256
        if edge.role != "primary_source" or profile is None:
            raise ValueError("dated_replay_primary_source_profile_required")
        manifest = store.get_manifest_by_profile(edge.artifact_id, profile)
        store.get_bytes(
            ArtifactRef(
                artifact_id=edge.artifact_id,
                kind=manifest.kind,
                media_type=manifest.media_type,
                manifest_profile_sha256=profile,
            )
        )
    return vintage


def _availability(vintage: DatedReplayVintage, cutoff: datetime) -> str:
    if vintage.available_at is None:
        return "availability_unestablished"
    return "available" if vintage.available_at <= cutoff else "not_available_at_cutoff"


def _plan(
    *,
    source: DatedReplayVintage,
    source_ref: ArtifactRef,
    outcome: DatedReplayVintage,
    origin: Literal["issued_forecast", "reconstructed_baseline"],
) -> HistoricalValidationPlan:
    interval = source.confidence_interval
    return HistoricalValidationPlan(
        plan_id=origin,
        jurisdiction=outcome.population,
        historical_replay_source=HistoricalReplaySourceSelection(source_data_ref=source_ref),
        prediction_source=PredictionSource.PROVIDED,
        predicted_outcomes={source.metric: [float(source.value)]},
        ground_truth_outcomes={source.metric: [float(outcome.value)]},
        prediction_intervals=None
        if interval is None
        else {source.metric: [(float(interval[0]), float(interval[1]))]},
        confidence_level=float(source.confidence_level or Decimal("0.95")),
        metadata={"prediction_origin": origin, "source_revision": source.source_revision},
    )


def run_dated_replay(store: FileSystemCAS, selection: DatedReplaySelection) -> dict[str, object]:
    """Persist a diagnostic and expose unavailable sources and comparison limits."""
    forecast = _read_vintage(store, selection.forecast_ref)
    baseline = _read_vintage(store, selection.baseline_ref)
    outcome = _read_vintage(store, selection.outcome_ref)
    vintages = (forecast, baseline, outcome)
    if (
        forecast.role != "issued_forecast"
        or baseline.role != "observation"
        or outcome.role != "observation"
        or forecast.period_end != outcome.period_end
        or baseline.period_end >= outcome.period_end
        or baseline.period_end > selection.forecast_cutoff.date()
        or forecast.period_end <= selection.forecast_cutoff.date()
        or len({(row.metric, row.population, row.unit) for row in vintages}) != 1
    ):
        raise ValueError("dated_replay_vintage_scope_mismatch")
    availability = {
        "issued_forecast": _availability(forecast, selection.forecast_cutoff),
        "reconstructed_baseline": _availability(baseline, selection.forecast_cutoff),
        "outcome": _availability(outcome, selection.evaluation_cutoff),
    }
    if outcome.available_at is not None and outcome.available_at <= selection.forecast_cutoff:
        raise ValueError("dated_replay_outcome_already_available_at_forecast_cutoff")
    plans: list[HistoricalValidationPlan] = []
    if availability["outcome"] == "available":
        if availability["issued_forecast"] == "available":
            plans.append(
                _plan(
                    source=forecast,
                    source_ref=selection.forecast_ref,
                    outcome=outcome,
                    origin="issued_forecast",
                )
            )
        if availability["reconstructed_baseline"] == "available":
            plans.append(
                _plan(
                    source=baseline,
                    source_ref=selection.baseline_ref,
                    outcome=outcome,
                    origin="reconstructed_baseline",
                )
            )
    sources = {}
    for role, vintage in (
        ("issued_forecast", forecast),
        ("reconstructed_baseline", baseline),
        ("outcome", outcome),
    ):
        if availability[role] == "available":
            sources[role] = vintage.model_dump(mode="json")
        else:
            sources[role] = vintage.model_dump(
                mode="json", include={"source_revision", "period_end", "available_at"}
            )
    lineage = normalize_input_refs(
        [
            input_ref_from_artifact_ref(selection.forecast_ref, role="issued_forecast"),
            input_ref_from_artifact_ref(selection.baseline_ref, role="reconstructed_baseline"),
            input_ref_from_artifact_ref(selection.outcome_ref, role="observed_outcome"),
        ]
    )
    report, ref = BacktestOrchestrator(cas=store).run_with_ref(
        plans,
        report_id=selection.case_id,
        inputs=lineage,
        metadata={
            "dated_replay_selection": selection.model_dump(mode="json"),
            "dated_replay_availability": availability,
            "dated_replay_availability_basis": _AVAILABILITY_BASIS,
        },
        trust_screening=TrustScreeningMode.PREDICTIVE_ONLY_BRIDGE_PENDING,
    )
    errors = {scenario.scenario_id: scenario.mae for scenario in report.scenarios}
    forecast_error = errors.get("issued_forecast")
    baseline_error = errors.get("reconstructed_baseline")
    if forecast_error is None or baseline_error is None:
        comparison = "comparison_unavailable"
    elif baseline_error < forecast_error:
        comparison = "baseline_lower_error"
    elif forecast_error < baseline_error:
        comparison = "issued_forecast_lower_error"
    else:
        comparison = "equal_error"
    return {
        "selection": selection.model_dump(mode="json"),
        "sources": sources,
        "availability": availability,
        "availability_basis": _AVAILABILITY_BASIS,
        "comparison": comparison,
        "applicability": {
            "comparison_unavailable": "not_established",
            "baseline_lower_error": "limited_by_baseline",
        }.get(comparison, "diagnostic_only"),
        "scope": "retrospective_predictive_diagnostic",
        "report_ref": ref.model_dump(mode="json"),
        "report": report.model_dump(mode="json"),
    }
