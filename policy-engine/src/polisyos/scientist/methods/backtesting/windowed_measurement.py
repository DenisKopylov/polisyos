"""Compute and replay cohort rates against the selected variable definition."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from decimal import Context, Decimal
from typing import ClassVar, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactStore,
    InputRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    read_core_json_artifact,
    read_core_manifest_profile,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import (
    SelectedVariableBindingRef,
    VariableRepresentation,
    VariableRepresentationRef,
    VariableSemanticDefinitionRef,
    WindowedRateDefinition,
    load_variable_representation,
)

_EVENT_KIND = "scientist.windowed_measurement_events"
_RATE_KIND = "scientist.windowed_measurement_observation"
_FORECAST_KIND = "scientist.windowed_measurement_forecast"
_PRODUCER = ProducerInfo(component=__name__, version="1.0.0")


class _WindowedMeasurementContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class WindowedMeasurementEvent(_WindowedMeasurementContract):
    """One pseudonymous subject event recorded by a selected source."""

    event_id: str = Field(min_length=1)
    subject_id: str = Field(min_length=1)
    event: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    occurred_at: AwareDatetime


class WindowedMeasurementEvents(_WindowedMeasurementContract):
    """Declared observation coverage and its exact input event rows."""

    ARTIFACT_KIND: ClassVar[str] = _EVENT_KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.WindowedMeasurementEvents"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    population_ref: str = Field(min_length=1)
    coverage_ref: str = Field(min_length=1)
    coverage_start: AwareDatetime
    observed_through: AwareDatetime
    available_at: AwareDatetime
    events: tuple[WindowedMeasurementEvent, ...]

    @model_validator(mode="after")
    def _validate_coverage(self) -> WindowedMeasurementEvents:
        if not self.coverage_start <= self.observed_through <= self.available_at:
            raise ValueError("windowed_measurement_event_coverage_invalid")
        if any(
            not self.coverage_start <= event.occurred_at <= self.observed_through
            for event in self.events
        ):
            raise ValueError("windowed_measurement_event_outside_coverage")
        if len({event.event_id for event in self.events}) != len(self.events):
            raise ValueError("windowed_measurement_duplicate_event")
        return self


class WindowedMeasurementEventsRef(SelectedVariableBindingRef):
    """Exact event panel revision used by the rate computation."""

    kind: Literal["scientist.windowed_measurement_events"] = _EVENT_KIND
    media_type: Literal["application/json"] = "application/json"


class WindowedRateObservationRef(SelectedVariableBindingRef):
    """Exact rate observation revision available for user projection and evaluation."""

    kind: Literal["scientist.windowed_measurement_observation"] = _RATE_KIND
    media_type: Literal["application/json"] = "application/json"


class WindowedRateSelection(_WindowedMeasurementContract):
    """Select one immutable variable, event vintage, and local cohort period."""

    representation_ref: VariableRepresentationRef
    event_panel_ref: WindowedMeasurementEventsRef
    cohort_start: date
    cohort_end: date
    as_of: AwareDatetime

    @model_validator(mode="after")
    def _validate_period(self) -> WindowedRateSelection:
        if self.cohort_start >= self.cohort_end:
            raise ValueError("windowed_measurement_cohort_period_invalid")
        return self

    def lineage_inputs(self) -> list[InputRef]:
        """Bind both immutable operands of the observation calculation."""
        return [
            input_ref_from_artifact_ref(self.representation_ref, role="measurement_definition"),
            input_ref_from_artifact_ref(self.event_panel_ref, role="event_vintage"),
        ]


class WindowedRateObservation(_WindowedMeasurementContract):
    """Measured cohort outcomes and their visible losses of coverage."""

    ARTIFACT_KIND: ClassVar[str] = _RATE_KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.WindowedRateObservation"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    selection: WindowedRateSelection
    title: str
    definition_revision: str
    numerator_ref: VariableSemanticDefinitionRef
    denominator_ref: VariableSemanticDefinitionRef
    population_ref: str
    cohort_event: str
    window_start_event: str
    window_end_event: str
    window_days: int
    time_zone: str
    coverage_ref: str
    channels: tuple[str, ...]
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    mature_denominator: int = Field(ge=0)
    right_censored: int = Field(ge=0)
    missing_start: int = Field(ge=0)
    status: Literal["complete", "incomplete", "empty"]
    rate: Decimal | None = None
    authority_purpose: Literal["measurement_review"] = "measurement_review"


class WindowedRateComparison(_WindowedMeasurementContract):
    """Describe a like-for-like rate comparison or its concrete limitation."""

    baseline_ref: WindowedRateObservationRef
    current_ref: WindowedRateObservationRef
    status: Literal["comparable", "definition_changed", "incomplete_coverage"]
    changed_axes: tuple[str, ...] = ()
    baseline_observed_share: Decimal | None
    current_observed_share: Decimal | None
    rate_delta: Decimal | None = None


class WindowedRateForecastRef(SelectedVariableBindingRef):
    """An exact carry-forward cohort forecast and its measurement definition."""

    kind: Literal["scientist.windowed_measurement_forecast"] = _FORECAST_KIND
    media_type: Literal["application/json"] = "application/json"


class WindowedRateForecast(_WindowedMeasurementContract):
    """Candidate baseline carried from a complete, earlier cohort observation."""

    ARTIFACT_KIND: ClassVar[str] = _FORECAST_KIND
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.scientist.WindowedRateForecast"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"

    baseline_ref: WindowedRateObservationRef
    representation_ref: VariableRepresentationRef
    cohort_start: date
    cohort_end: date
    issued_at: AwareDatetime
    point: Decimal
    method: Literal["last_complete_cohort_rate"] = "last_complete_cohort_rate"
    authority_purpose: Literal["candidate_baseline_only"] = "candidate_baseline_only"

    def lineage_inputs(self) -> list[InputRef]:
        """Keep the forecast bound to both the prior observation and its measure."""
        return [
            input_ref_from_artifact_ref(self.baseline_ref, role="prior_observation"),
            input_ref_from_artifact_ref(self.representation_ref, role="measurement_definition"),
        ]


class WindowedRateForecastEvaluation(_WindowedMeasurementContract):
    """Score the forecast only against a complete observation of its exact measure."""

    forecast_ref: WindowedRateForecastRef
    outcome_ref: WindowedRateObservationRef
    status: Literal["observed", "incomplete_outcome", "definition_changed"]
    observed_share: Decimal | None
    observed_minus_forecast: Decimal | None = None


def persist_windowed_measurement_events(
    store: ArtifactStore,
    panel: WindowedMeasurementEvents,
    *,
    source_ref: SelectedVariableBindingRef,
) -> WindowedMeasurementEventsRef:
    """Persist one event vintage after reconciling its rows with the selected source."""
    if read_core_json_artifact(store, source_ref).value != panel.model_dump(mode="json"):
        raise ValueError("windowed_measurement_event_source_mismatch")
    return WindowedMeasurementEventsRef.model_validate(
        store.put_json(
            panel,
            PutOptions(
                kind=panel.ARTIFACT_KIND,
                media_type=panel.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(name=panel.ARTIFACT_SCHEMA_NAME, version="1.0"),
                producer=_PRODUCER,
                inputs=[input_ref_from_artifact_ref(source_ref, role="event_source")],
            ),
            return_selected_profile=True,
        ).model_dump()
    )


def _read_event_panel(
    store: ArtifactStore, ref: WindowedMeasurementEventsRef
) -> WindowedMeasurementEvents:
    panel = validate_core_model_json_artifact(WindowedMeasurementEvents, store, ref)
    manifest = store.get_manifest(ref)
    if manifest.producer != _PRODUCER or len(manifest.inputs) != 1:
        raise ValueError("windowed_measurement_event_owner_mismatch")
    (source_edge,) = manifest.inputs
    if source_edge.role != "event_source" or source_edge.manifest_profile_sha256 is None:
        raise ValueError("windowed_measurement_event_source_mismatch")
    upstream, _ = read_core_manifest_profile(
        store,
        source_edge.artifact_id,
        manifest_profile_sha256=source_edge.manifest_profile_sha256,
    )
    source_ref = SelectedVariableBindingRef(
        artifact_id=source_edge.artifact_id,
        kind=upstream.kind,
        media_type=upstream.media_type,
        manifest_profile_sha256=source_edge.manifest_profile_sha256,
    )
    if read_core_json_artifact(store, source_ref).value != panel.model_dump(mode="json"):
        raise ValueError("windowed_measurement_event_source_mismatch")
    return panel


def _subject_outcome(
    events: dict[str, list[datetime]],
    rule: WindowedRateDefinition,
    observed_through: datetime,
) -> Literal["completed", "not_completed", "right_censored", "missing_start"]:
    starts = events.get(rule.start_event)
    if not starts:
        return "missing_start"
    start = min(starts).astimezone(UTC)
    until = start + timedelta(days=rule.window_days)
    if until > observed_through:
        return "right_censored"
    if any(start <= end <= until for end in events.get(rule.end_event, [])):
        return "completed"
    return "not_completed"


def _cohort_subjects(
    panel: WindowedMeasurementEvents,
    selection: WindowedRateSelection,
    rule: WindowedRateDefinition,
    population_ref: str,
) -> dict[str, dict[str, list[datetime]]]:
    zone = ZoneInfo(rule.time_zone)
    cohort_start = datetime.combine(selection.cohort_start, time.min, tzinfo=zone)
    cohort_end = datetime.combine(selection.cohort_end, time.min, tzinfo=zone)
    if (
        panel.population_ref != population_ref
        or panel.coverage_ref != rule.coverage_ref
        or panel.available_at > selection.as_of
        or panel.coverage_start > cohort_start
        or panel.observed_through < cohort_end
    ):
        raise ValueError("windowed_measurement_selected_coverage_mismatch")

    subjects: dict[str, dict[str, list[datetime]]] = {}
    selected_events = {rule.cohort_event, rule.start_event, rule.end_event}
    for row in panel.events:
        if row.channel in rule.channels and row.event in selected_events:
            subjects.setdefault(row.subject_id, {}).setdefault(row.event, []).append(
                row.occurred_at
            )
    cohort = {}
    for subject, events in subjects.items():
        memberships = events.get(rule.cohort_event)
        if memberships:
            entry_date = min(memberships).astimezone(zone).date()
            if selection.cohort_start <= entry_date < selection.cohort_end:
                cohort[subject] = events
    return cohort


def _recompute_rate(
    store: ArtifactStore, selection: WindowedRateSelection
) -> WindowedRateObservation:
    representation = load_variable_representation(store, selection.representation_ref)
    rule = representation.windowed_rate
    population_ref = representation.population_ref
    numerator_ref = representation.numerator_ref
    denominator_ref = representation.denominator_ref
    if rule is None or population_ref is None or numerator_ref is None or denominator_ref is None:
        raise ValueError("windowed_measurement_definition_required")
    panel = _read_event_panel(store, selection.event_panel_ref)
    cohort = _cohort_subjects(panel, selection, rule, population_ref)
    outcomes = Counter(
        _subject_outcome(events, rule, panel.observed_through) for events in cohort.values()
    )
    denominator = outcomes.total()
    completed = outcomes["completed"]
    mature = completed + outcomes["not_completed"]
    status: Literal["complete", "incomplete", "empty"] = "empty"
    if denominator:
        status = "complete" if mature == denominator else "incomplete"
    return WindowedRateObservation(
        selection=selection,
        title=rule.title,
        definition_revision=representation.revision,
        numerator_ref=numerator_ref,
        denominator_ref=denominator_ref,
        population_ref=population_ref,
        cohort_event=rule.cohort_event,
        window_start_event=rule.start_event,
        window_end_event=rule.end_event,
        window_days=rule.window_days,
        time_zone=rule.time_zone,
        coverage_ref=rule.coverage_ref,
        channels=rule.channels,
        numerator=completed,
        denominator=denominator,
        mature_denominator=mature,
        right_censored=outcomes["right_censored"],
        missing_start=outcomes["missing_start"],
        status=status,
        rate=_share(completed, denominator) if status == "complete" else None,
    )


def materialize_windowed_rate(
    store: ArtifactStore, selection: WindowedRateSelection
) -> WindowedRateObservationRef:
    """Calculate and persist one measured rate with its declared data and concept."""
    observation = _recompute_rate(store, selection)
    return WindowedRateObservationRef.model_validate(
        store.put_json(
            observation,
            PutOptions(
                kind=observation.ARTIFACT_KIND,
                media_type=observation.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(name=observation.ARTIFACT_SCHEMA_NAME, version="1.0"),
                producer=_PRODUCER,
                inputs=selection.lineage_inputs(),
            ),
            return_selected_profile=True,
        ).model_dump()
    )


def read_windowed_rate(
    store: ArtifactStore, ref: WindowedRateObservationRef
) -> WindowedRateObservation:
    """Reopen a verifiable rate projection from the selected event and definition."""
    observation = validate_core_model_json_artifact(WindowedRateObservation, store, ref)
    manifest = store.get_manifest(ref)
    if (
        manifest.producer != _PRODUCER
        or manifest.inputs != observation.selection.lineage_inputs()
        or _recompute_rate(store, observation.selection) != observation
    ):
        raise ValueError("windowed_measurement_observation_replay_mismatch")
    return observation


def read_windowed_cohort_members(
    store: ArtifactStore, ref: WindowedRateObservationRef
) -> tuple[str, ...]:
    """Reopen the exact measured denominator and return its canonical subject keys."""
    observation = read_windowed_rate(store, ref)
    if observation.status != "complete":
        raise ValueError("windowed_measurement_cohort_not_complete")
    selected = observation.selection
    representation = load_variable_representation(store, selected.representation_ref)
    rule = representation.windowed_rate
    if rule is None:
        raise ValueError("windowed_measurement_definition_required")
    panel = _read_event_panel(store, selected.event_panel_ref)
    cohort = _cohort_subjects(panel, selected, rule, observation.population_ref)
    if len(cohort) != observation.denominator:
        raise ValueError("windowed_measurement_cohort_replay_mismatch")
    return tuple(sorted(cohort))


def _measurement_axes(representation: VariableRepresentation) -> dict[str, object]:
    rule = representation.windowed_rate
    if rule is None:
        raise ValueError("windowed_measurement_definition_required")
    return {
        "semantic_definition_ref": representation.semantic_definition_ref,
        "numerator_ref": representation.numerator_ref,
        "denominator_ref": representation.denominator_ref,
        "population_ref": representation.population_ref,
        **rule.model_dump(exclude={"title"}),
    }


def _share(numerator: int, denominator: int) -> Decimal | None:
    return (
        Context(prec=28).divide(Decimal(numerator), Decimal(denominator)) if denominator else None
    )


def compare_windowed_rates(
    store: ArtifactStore,
    baseline_ref: WindowedRateObservationRef,
    current_ref: WindowedRateObservationRef,
) -> WindowedRateComparison:
    """Use exact definitions to decide whether two measured rates can be compared."""
    baseline = read_windowed_rate(store, baseline_ref)
    current = read_windowed_rate(store, current_ref)
    before_axes = _measurement_axes(
        load_variable_representation(store, baseline.selection.representation_ref)
    )
    after_axes = _measurement_axes(
        load_variable_representation(store, current.selection.representation_ref)
    )
    changed = tuple(axis for axis in before_axes if before_axes[axis] != after_axes[axis])
    status: Literal["comparable", "definition_changed", "incomplete_coverage"]
    delta = None
    if changed:
        status = "definition_changed"
    elif baseline.rate is None or current.rate is None:
        status = "incomplete_coverage"
    else:
        status = "comparable"
        delta = current.rate - baseline.rate
    return WindowedRateComparison(
        baseline_ref=baseline_ref,
        current_ref=current_ref,
        status=status,
        changed_axes=changed,
        baseline_observed_share=_share(baseline.mature_denominator, baseline.denominator),
        current_observed_share=_share(current.mature_denominator, current.denominator),
        rate_delta=delta,
    )


def _recompute_baseline_forecast(
    store: ArtifactStore,
    baseline_ref: WindowedRateObservationRef,
    *,
    cohort_start: date,
    cohort_end: date,
    issued_at: datetime,
) -> WindowedRateForecast:
    baseline = read_windowed_rate(store, baseline_ref)
    representation = load_variable_representation(store, baseline.selection.representation_ref)
    definition = representation.windowed_rate
    if baseline.rate is None or definition is None:
        raise ValueError("windowed_measurement_forecast_baseline_incomplete")
    target_start = datetime.combine(cohort_start, time.min, tzinfo=ZoneInfo(definition.time_zone))
    if (
        issued_at.tzinfo is None
        or issued_at.utcoffset() is None
        or not baseline.selection.as_of <= issued_at < target_start
        or not baseline.selection.cohort_end <= cohort_start < cohort_end
    ):
        raise ValueError("windowed_measurement_forecast_time_scope_mismatch")
    return WindowedRateForecast(
        baseline_ref=baseline_ref,
        representation_ref=baseline.selection.representation_ref,
        cohort_start=cohort_start,
        cohort_end=cohort_end,
        issued_at=issued_at,
        point=baseline.rate,
    )


def materialize_windowed_rate_forecast(
    store: ArtifactStore,
    baseline_ref: WindowedRateObservationRef,
    *,
    cohort_start: date,
    cohort_end: date,
    issued_at: datetime,
) -> WindowedRateForecastRef:
    """Persist a candidate carry-forward baseline before the forecast cohort begins."""
    forecast = _recompute_baseline_forecast(
        store, baseline_ref, cohort_start=cohort_start, cohort_end=cohort_end, issued_at=issued_at
    )
    return WindowedRateForecastRef.model_validate(
        store.put_json(
            forecast,
            PutOptions(
                kind=forecast.ARTIFACT_KIND,
                media_type=forecast.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(name=forecast.ARTIFACT_SCHEMA_NAME, version="1.0"),
                producer=_PRODUCER,
                inputs=forecast.lineage_inputs(),
            ),
            return_selected_profile=True,
        ).model_dump()
    )


def read_windowed_rate_forecast(
    store: ArtifactStore, ref: WindowedRateForecastRef
) -> WindowedRateForecast:
    """Reopen and recompute the candidate baseline's declared scope and value."""
    forecast = validate_core_model_json_artifact(WindowedRateForecast, store, ref)
    manifest = store.get_manifest(ref)
    if (
        manifest.producer != _PRODUCER
        or manifest.inputs != forecast.lineage_inputs()
        or forecast
        != _recompute_baseline_forecast(
            store,
            forecast.baseline_ref,
            cohort_start=forecast.cohort_start,
            cohort_end=forecast.cohort_end,
            issued_at=forecast.issued_at,
        )
    ):
        raise ValueError("windowed_measurement_forecast_replay_mismatch")
    return forecast


def evaluate_windowed_rate_forecast(
    store: ArtifactStore,
    forecast_ref: WindowedRateForecastRef,
    outcome_ref: WindowedRateObservationRef,
) -> WindowedRateForecastEvaluation:
    """Observe a forecast using the same exact rate scope and outcome definition."""
    forecast = read_windowed_rate_forecast(store, forecast_ref)
    outcome = read_windowed_rate(store, outcome_ref)
    if (
        outcome.selection.cohort_start != forecast.cohort_start
        or outcome.selection.cohort_end != forecast.cohort_end
        or outcome.selection.as_of < forecast.issued_at
    ):
        raise ValueError("windowed_measurement_forecast_outcome_scope_mismatch")
    status: Literal["observed", "incomplete_outcome", "definition_changed"]
    delta = None
    if outcome.selection.representation_ref != forecast.representation_ref:
        status = "definition_changed"
    elif outcome.rate is None:
        status = "incomplete_outcome"
    else:
        status = "observed"
        delta = outcome.rate - forecast.point
    return WindowedRateForecastEvaluation(
        forecast_ref=forecast_ref,
        outcome_ref=outcome_ref,
        status=status,
        observed_share=_share(outcome.mature_denominator, outcome.denominator),
        observed_minus_forecast=delta,
    )
