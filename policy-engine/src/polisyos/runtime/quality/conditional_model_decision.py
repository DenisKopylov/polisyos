"""Read a bounded policy decision under competing, selected causal models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import fsum, isclose
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from polisyos.core import errors as core_errors
from polisyos.core.artifacts import (
    ArtifactRef,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.ir.governance import ConstraintSpec
from polisyos.runtime.quality.n5_modelwise_program_comparison import read_modelwise_program
from polisyos.scientist.evidence.claims import ClaimPublishability, ClaimSupportStatus
from polisyos.scientist.policy_design import (
    MeasurementScope,
    SignalDecision,
    check_measured_hard_bound,
    resolve_measurement_source_ancestry,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactManifest, ArtifactStore, InputRef
    from polisyos.runtime.quality.n5_modelwise_program_comparison import ModelwiseComparisonRead

_DECISION_KIND = "runtime.quality.conditional_model_decision"
_OBSERVATION_KIND = "runtime.quality.finite_trial_observation"
_CANON = CanonSpec(forbid_floats=False)
_ARMS: tuple[_Arm, ...] = ("enacted", "alternative")
_READ_ERROR = (KeyError, ValueError, OSError, core_errors.PolicyOSError)
_EPSILON = 1e-9

type _Arm = Literal["enacted", "alternative"]
type _Signal = Literal["below", "at_or_above"]
type _DecisionRule = Literal["conditional_model_decision.v1", "conditional_model_decision.v2"]
type _Name = Annotated[str, Field(pattern=r"\S")]
type _Probability = Annotated[FiniteFloat, Field(ge=0, le=1)]
type _ObservationState = Literal[
    "eligible",
    "dependent",
    "dependent_conflict",
    "scope_mismatch",
    "not_available_as_of",
    "outside_decision_window",
    "incomplete_population",
    "cyclic_or_unresolved",
]
_DECISION_SCHEMA_VERSIONS: dict[_DecisionRule, str] = {
    "conditional_model_decision.v1": "1",
    "conditional_model_decision.v2": "2",
}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DecisionStratum(_Model):
    """Declared group binding and hard loss limit for a native comparison row."""

    group: _Name
    hard_loss_ceiling: _Probability
    native_row_index: Annotated[int, Field(ge=0, le=31, strict=True)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class DiscriminatingProbe(_Model):
    """Controlled measurement in one selected arm and stratum."""

    group: _Name
    arm: _Arm
    threshold: Annotated[FiniteFloat, Field(gt=0, lt=1)]
    expected_by: AwareDatetime
    decision_deadline: AwareDatetime
    on_time_probability: _Probability
    cost: Annotated[FiniteFloat, Field(ge=0)]
    cost_unit: _Name
    addressee: _Name


class FiniteTrialObservation(_Model):
    """Captured binary outcomes for a declared finite population and candidate probe."""

    schema_version: Literal["1"] = "1"
    case_id: _Name
    scope: MeasurementScope
    measurement_version: _Name
    region: _Name
    group: _Name
    arm: _Arm
    observed_at: AwareDatetime
    available_at: AwareDatetime
    outcomes: Annotated[dict[_Name, bool], Field(min_length=1, max_length=4096)]
    source_ref: ArtifactRef

    @model_validator(mode="after")
    def _check_time_roles(self) -> FiniteTrialObservation:
        if self.observed_at > self.available_at:
            raise ValueError("finite_trial_observation_dated_after_availability")
        return self


class ConditionalModelDecisionRequest(_Model):
    """Select one exact N5 comparison, decision scope, and observed local evidence."""

    schema_version: Literal["1"] = "1"
    case_id: _Name
    comparison_ref: ArtifactRef
    scope: MeasurementScope
    measurement_version: _Name
    strata: Annotated[tuple[DecisionStratum, ...], Field(min_length=1, max_length=32)]
    decision_started_at: AwareDatetime
    as_of: AwareDatetime
    probe: DiscriminatingProbe
    observations: tuple[ArtifactRef, ...] = Field(default=(), max_length=64)
    previous_ref: ArtifactRef | None = None

    @model_validator(mode="after")
    def _check_case_and_units(self) -> ConditionalModelDecisionRequest:
        groups = {row.group for row in self.strata}
        if len(groups) != len(self.strata) or groups != self.scope.denominator.keys():
            raise ValueError("conditional_model_decision_denominator_mismatch")
        if self.probe.group not in groups or self.probe.cost_unit != self.scope.unit:
            raise ValueError("conditional_model_decision_probe_scope_or_cost_unit_mismatch")
        if not (
            self.decision_started_at <= self.as_of
            and self.decision_started_at
            < self.probe.decision_deadline
            <= self.decision_started_at + timedelta(days=self.scope.horizon_days)
        ):
            raise ValueError("conditional_model_decision_time_scope_mismatch")
        return self


class ConditionalModelBranch(_Model):
    """Modelwise calculation and explicit support status for one hypothesis."""

    model_ref: ArtifactRef
    losses: dict[_Arm, float]
    group_losses: dict[_Arm, dict[str, float]]
    hard_limit_violations: dict[_Arm, tuple[str, ...]]
    preferred_options: tuple[_Arm, ...]
    probe_value: float
    predicted_signal: _Signal
    support: ClaimSupportStatus
    reason: Literal["observationally_open", "incompatible_probe_signal"]


class ProbeEvidenceRead(_Model):
    """Lineage and admissibility disposition of a selected evidence input."""

    observation_ref: ArtifactRef
    source_ref: ArtifactRef | None = None
    status: _ObservationState
    observed_fraction: float | None = None
    signal: _Signal | None = None


class ConditionalProbeRead(_Model):
    """Costed useful information with independently visible availability."""

    group: str
    arm: _Arm
    threshold: float
    expected_by: datetime
    decision_deadline: datetime
    addressee: str
    cost: float
    cost_unit: str
    timely_probability: float
    # Core JSON omits None-valued fields when storing a model.
    gross_value: float | None = None
    net_value: float | None = None
    signal_decisions: tuple[SignalDecision, ...]


class ConditionalModelDecision(_Model):
    """Recomputed candidate decision and its independent ceilings."""

    rule_version: _DecisionRule
    case_id: str
    comparison_ref: ArtifactRef
    as_of: datetime
    scope: MeasurementScope
    measurement_version: str
    region: str
    valid_time_scope: str
    tx_time_scope: str
    comparison_horizon: Literal["one_static_step"] = "one_static_step"
    hard_group_limits: dict[str, float]
    native_row_indexes: dict[str, int] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    branch_weights: Literal["equal_over_remaining_models_for_voi_only"] = (
        "equal_over_remaining_models_for_voi_only"
    )
    branches: tuple[ConditionalModelBranch, ...]
    evidence: tuple[ProbeEvidenceRead, ...]
    effective_independent_observations: int
    support: ClaimSupportStatus
    applicability: Literal["selected_local_measurement_scope_only"] = (
        "selected_local_measurement_scope_only"
    )
    causality: Literal["conditional_simulation"] = "conditional_simulation"
    law: Literal["unestablished"] = "unestablished"
    mandate: Literal["unestablished"] = "unestablished"
    publishability: Literal[ClaimPublishability.BLOCKED] = ClaimPublishability.BLOCKED
    authoritative_for: Literal["candidate_analysis"] = "candidate_analysis"
    may_not_use_for: tuple[
        Literal["deployment"], Literal["publication"], Literal["claim_authority"]
    ] = ("deployment", "publication", "claim_authority")
    common_options: tuple[_Arm, ...]
    conditional_options: tuple[_Arm, ...]
    probe: ConditionalProbeRead
    next_step: Literal["compare_common_options", "request_probe", "retain_conditional_comparison"]
    limitations: tuple[str, ...]


class _DecisionArtifact(_Model):
    request: ConditionalModelDecisionRequest
    result: ConditionalModelDecision


@dataclass(frozen=True)
class _EvidenceCandidate:
    index: int
    capture_id: str
    ancestry: set[str]
    sample_ids: frozenset[str]
    reading: float
    signal: _Signal


class ConditionalModelDecisionRead(_Model):
    """Replay of an issued decision with its predecessor's rule and options as issued."""

    decision_ref: ArtifactRef
    previous_ref: ArtifactRef | None = None
    result: ConditionalModelDecision
    newly_incompatible_models: tuple[ArtifactRef, ...] = ()
    previous_options: tuple[_Arm, ...] | None = None
    previous_rule_version: _DecisionRule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    historical_rule: bool = Field(default=False, exclude_if=lambda value: not value)


def persist_finite_trial_observation(
    store: ArtifactStore, value: FiniteTrialObservation
) -> ArtifactRef:
    """Persist a controlled evidence capture with the exact selected upstream source."""
    value = FiniteTrialObservation.model_validate(value)
    if resolve_measurement_source_ancestry(store, (value.source_ref,)) is None:
        raise ValueError("finite_trial_observation_source_unresolved")
    _require_capture(store, value)
    return _put(store, _OBSERVATION_KIND, value, _observation_inputs(value))


def execute_conditional_model_decision(
    store: ArtifactStore, request: ConditionalModelDecisionRequest
) -> ArtifactRef:
    """Calculate and retain a historical candidate decision for later replay."""
    request = ConditionalModelDecisionRequest.model_validate(request)
    result = _recompute(store, request, rule_version="conditional_model_decision.v2")
    _previous(store, request, rule_version=result.rule_version)
    return _put(
        store,
        _DECISION_KIND,
        _DecisionArtifact(request=request, result=result),
        _decision_inputs(request),
        schema_version=_DECISION_SCHEMA_VERSIONS[result.rule_version],
    )


def read_conditional_model_decision(
    store: ArtifactStore, ref: ArtifactRef
) -> ConditionalModelDecisionRead:
    """Open the selected result, replay inputs, and derive any branch-specific change."""
    value = _read_decision(store, ref)
    rule_version = value.result.rule_version
    previous = _previous(store, value.request, rule_version=rule_version)
    # Reuse the predecessor's replayed evidence when the current rule evaluates compatibility.
    previous_signals = (
        _eligible_signals(previous.evidence)
        if previous is not None and rule_version == "conditional_model_decision.v2"
        else set()
    )
    refuted = (
        {
            str(branch.model_ref.artifact_id)
            for branch in previous.branches
            if branch.support is ClaimSupportStatus.REFUTED
            or _incompatible_signal(branch.predicted_signal, previous_signals)
        }
        if previous is not None
        else set()
    )
    return ConditionalModelDecisionRead(
        decision_ref=ref,
        previous_ref=value.request.previous_ref,
        result=value.result,
        newly_incompatible_models=tuple(
            branch.model_ref
            for branch in value.result.branches
            if previous is not None
            and branch.support is ClaimSupportStatus.REFUTED
            and str(branch.model_ref.artifact_id) not in refuted
        ),
        previous_options=previous.conditional_options if previous is not None else None,
        previous_rule_version=previous.rule_version if previous is not None else None,
        historical_rule=rule_version == "conditional_model_decision.v1",
    )


def _put(
    store: ArtifactStore,
    kind: str,
    payload: BaseModel,
    inputs: list[InputRef],
    *,
    schema_version: str = "1",
) -> ArtifactRef:
    return store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=_schema(kind, schema_version),
            inputs=inputs,
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def _schema(kind: str, version: str) -> SchemaInfo:
    return SchemaInfo(name=f"polisyos.{kind}", version=version)


def _load[T: BaseModel](
    store: ArtifactStore,
    ref: ArtifactRef,
    kind: str,
    model: type[T],
    *,
    schema_versions: tuple[str, ...] = ("1",),
) -> tuple[T, ArtifactManifest]:
    if not ref.manifest_profile_sha256 or ref.kind != kind or not store.verify(ref).ok:
        raise ValueError("conditional_model_decision_selected_artifact_required")
    manifest = store.get_manifest(ref)
    if manifest.artifact_schema not in tuple(_schema(kind, version) for version in schema_versions):
        raise ValueError("conditional_model_decision_wrong_schema")
    return model.model_validate(load_core_json_artifact(store, ref)), manifest


def _observation_inputs(value: FiniteTrialObservation) -> list[InputRef]:
    return [input_ref_from_artifact_ref(value.source_ref, role="independent_capture")]


def _require_capture(store: ArtifactStore, observation: FiniteTrialObservation) -> None:
    if observation.source_ref.manifest_profile_sha256 is None:
        raise ValueError("finite_trial_observation_selected_source_required")
    source = load_core_json_artifact(store, observation.source_ref)
    if not isinstance(source, dict) or source.get("capture") != observation.model_dump(
        mode="json", exclude={"source_ref"}
    ):
        raise ValueError("finite_trial_observation_capture_mismatch")


def _decision_inputs(request: ConditionalModelDecisionRequest) -> list[InputRef]:
    inputs = [input_ref_from_artifact_ref(request.comparison_ref, role="modelwise_comparison")]
    inputs.extend(
        input_ref_from_artifact_ref(ref, role=f"probe_observation:{index}")
        for index, ref in enumerate(request.observations)
    )
    if request.previous_ref is not None:
        inputs.append(input_ref_from_artifact_ref(request.previous_ref, role="previous_decision"))
    return inputs


def _read_decision(store: ArtifactStore, ref: ArtifactRef) -> _DecisionArtifact:
    value, manifest = _load(
        store,
        ref,
        _DECISION_KIND,
        _DecisionArtifact,
        schema_versions=tuple(_DECISION_SCHEMA_VERSIONS.values()),
    )
    rule_version = value.result.rule_version
    if manifest.artifact_schema != _schema(_DECISION_KIND, _DECISION_SCHEMA_VERSIONS[rule_version]):
        raise ValueError("conditional_model_decision_rule_mismatch")
    if manifest.inputs != _decision_inputs(value.request):
        raise ValueError("conditional_model_decision_manifest_mismatch")
    if _recompute(store, value.request, rule_version=rule_version) != value.result:
        raise ValueError("conditional_model_decision_replay_mismatch")
    return value


def _previous(
    store: ArtifactStore, request: ConditionalModelDecisionRequest, *, rule_version: _DecisionRule
) -> ConditionalModelDecision | None:
    if request.previous_ref is None:
        return None
    previous = _read_decision(store, request.previous_ref)
    changing = {"as_of", "observations", "previous_ref", "strata"}
    old = previous.request
    if (
        old.model_dump(exclude=changing) != request.model_dump(exclude=changing)
        or _stratum_rows(old, previous.result.rule_version) != _stratum_rows(request, rule_version)
        or {row.group: row.hard_loss_ceiling for row in old.strata}
        != {row.group: row.hard_loss_ceiling for row in request.strata}
        or old.as_of >= request.as_of
        or request.observations[: len(old.observations)] != old.observations
        or len(request.observations) <= len(old.observations)
    ):
        raise ValueError("conditional_model_decision_update_scope_mismatch")
    return previous.result


def _recompute(
    store: ArtifactStore, request: ConditionalModelDecisionRequest, *, rule_version: _DecisionRule
) -> ConditionalModelDecision:
    row_indexes = _stratum_rows(request, rule_version)
    native = read_modelwise_program(store, request.comparison_ref)
    _require_comparison_scope(request, native, row_indexes)
    evidence = _read_evidence(store, request, native.region)
    signals = _eligible_signals(evidence)
    branches = _branches(request, native, row_indexes, signals)
    remaining = tuple(
        branch for branch in branches if branch.support is not ClaimSupportStatus.REFUTED
    )
    if not remaining and rule_version == "conditional_model_decision.v1":
        # Replay the issued v1 result. New decisions retain the incompatible evidence.
        branches = _branches(request, native, row_indexes, set())
        remaining = branches
    _, options = _best_options(remaining)
    common = tuple(
        arm for arm in _ARMS if remaining and all(arm in row.preferred_options for row in remaining)
    )
    probe = _assess_probe(request, remaining)
    if not remaining:
        support = ClaimSupportStatus.UNSUPPORTED
    elif len(remaining) == 1:
        support = ClaimSupportStatus.WEAKLY_SUPPORTED
    else:
        support = ClaimSupportStatus.CONTESTED
    if common:
        next_step = "compare_common_options"
    elif probe.net_value is not None and probe.net_value > _EPSILON:
        next_step = "request_probe"
    else:
        next_step = "retain_conditional_comparison"
    limitations = [
        "model_outputs_are_conditional",
        "legal_authority_unestablished",
        "mandate_unestablished",
    ]
    if rule_version == "conditional_model_decision.v2":
        limitations.extend(
            ("native_stratum_group_mapping_declared", "observation_population_roster_unverified")
        )
    if len(signals) > 1:
        limitations.append("independent_observations_disagree")
    if any(row.status == "dependent_conflict" for row in evidence):
        limitations.append("dependent_observations_disagree")
    if signals and not any(branch.predicted_signal in signals for branch in branches):
        limitations.append("none_of_the_candidate_models_explains_the_signal")
    if remaining and not options:
        limitations.append("no_common_arm_within_all_hard_group_limits")
    return ConditionalModelDecision(
        rule_version=rule_version,
        case_id=request.case_id,
        comparison_ref=request.comparison_ref,
        as_of=request.as_of,
        scope=request.scope,
        measurement_version=request.measurement_version,
        region=native.region,
        valid_time_scope=native.valid_time_scope,
        tx_time_scope=native.tx_time_scope,
        comparison_horizon=native.horizon,
        hard_group_limits={row.group: row.hard_loss_ceiling for row in request.strata},
        native_row_indexes=row_indexes if rule_version == "conditional_model_decision.v2" else None,
        branches=branches,
        evidence=evidence,
        effective_independent_observations=sum(row.status == "eligible" for row in evidence),
        support=support,
        common_options=common,
        conditional_options=options,
        probe=probe,
        next_step=next_step,
        limitations=tuple(limitations),
    )


def _stratum_rows(
    request: ConditionalModelDecisionRequest, rule_version: _DecisionRule
) -> dict[str, int]:
    indexes = {
        row.group: row.native_row_index
        for row in request.strata
        if row.native_row_index is not None
    }
    if rule_version == "conditional_model_decision.v1":
        if indexes:
            raise ValueError("conditional_model_decision_native_strata_binding_mismatch")
        return {row.group: index for index, row in enumerate(request.strata)}
    if len(indexes) != len(request.strata) or len(set(indexes.values())) != len(indexes):
        raise ValueError("conditional_model_decision_native_strata_binding_mismatch")
    return indexes


def _require_comparison_scope(
    request: ConditionalModelDecisionRequest,
    native: ModelwiseComparisonRead,
    row_indexes: dict[str, int],
) -> None:
    start, end = (date.fromisoformat(part) for part in native.valid_time_scope.split("/"))
    tx_time = datetime.fromisoformat(native.tx_time_scope)
    expected_rows = set(row_indexes.values())
    if (
        (native.population_scope, native.outcome, native.outcome_unit)
        != (request.scope.population, request.scope.measure, request.scope.unit)
        or request.scope.unit != "probability"
        or not start <= request.decision_started_at.date() <= request.as_of.date() <= end
        or tx_time.tzinfo is None
        or tx_time > request.decision_started_at
        or len(native.contrasts) < 2
        or any(
            len(row.strata) != len(expected_rows)
            or {stratum.row_index for stratum in row.strata} != expected_rows
            for row in native.contrasts
        )
    ):
        raise ValueError("conditional_model_decision_comparison_scope_mismatch")


def _read_evidence(
    store: ArtifactStore, request: ConditionalModelDecisionRequest, region: str
) -> tuple[ProbeEvidenceRead, ...]:
    rows = []
    candidates = []
    for index, ref in enumerate(request.observations):
        try:
            observation, manifest = _load(store, ref, _OBSERVATION_KIND, FiniteTrialObservation)
            if manifest.inputs != _observation_inputs(observation):
                raise ValueError("finite_trial_observation_manifest_mismatch")
            _require_capture(store, observation)
            lineage = resolve_measurement_source_ancestry(store, (ref,))
        except _READ_ERROR:
            rows.append(ProbeEvidenceRead(observation_ref=ref, status="cyclic_or_unresolved"))
            continue
        status = _evidence_status(request, region, observation, lineage)
        if status == "eligible" and lineage is not None:
            reading = sum(observation.outcomes.values()) / len(observation.outcomes)
            candidates.append(
                _EvidenceCandidate(
                    index=index,
                    capture_id=str(observation.source_ref.artifact_id),
                    ancestry=lineage,
                    sample_ids=frozenset(observation.outcomes),
                    reading=reading,
                    signal=_signal(reading, request.probe.threshold),
                )
            )
        rows.append(
            ProbeEvidenceRead(
                observation_ref=ref,
                source_ref=observation.source_ref,
                status=status,
            )
        )
    _collapse_observations(rows, candidates)
    return tuple(rows)


def _collapse_observations(
    rows: list[ProbeEvidenceRead], candidates: list[_EvidenceCandidate]
) -> None:
    """Count one reconciled reading per connected component of evidence."""
    by_index = {item.index: item for item in candidates}
    neighbors = {
        item.index: {
            other.index
            for other in candidates
            if item.ancestry & other.ancestry or item.sample_ids & other.sample_ids
        }
        for item in candidates
    }
    while neighbors:
        queue = [next(iter(neighbors))]
        group = []
        while queue:
            index = queue.pop()
            connected = neighbors.pop(index, None)
            if connected is not None:
                group.append(by_index[index])
                queue.extend(connected)
        captures = {item.capture_id for item in group}
        originals = [item for item in group if not (item.ancestry & (captures - {item.capture_id}))]
        agreed = len({item.signal for item in originals}) == 1
        representative = (
            min(originals, key=lambda item: (item.capture_id, item.index)) if agreed else None
        )
        for item in group:
            status = "dependent" if agreed else "dependent_conflict"
            update: dict[str, object] = {"status": status}
            if item is representative:
                update = {
                    "status": "eligible",
                    "observed_fraction": item.reading,
                    "signal": item.signal,
                }
            rows[item.index] = rows[item.index].model_copy(update=update)


def _evidence_status(
    request: ConditionalModelDecisionRequest,
    region: str,
    observation: FiniteTrialObservation,
    lineage: set[str] | None,
) -> _ObservationState:
    if lineage is None:
        return "cyclic_or_unresolved"
    probe = request.probe
    if (
        observation.case_id,
        observation.scope,
        observation.measurement_version,
        observation.region,
        observation.group,
        observation.arm,
    ) != (
        request.case_id,
        request.scope,
        request.measurement_version,
        region,
        probe.group,
        probe.arm,
    ):
        return "scope_mismatch"
    if observation.available_at > request.as_of:
        return "not_available_as_of"
    if not (
        request.decision_started_at
        <= observation.observed_at
        <= observation.available_at
        < probe.decision_deadline
    ):
        return "outside_decision_window"
    if len(observation.outcomes) != request.scope.denominator[probe.group]:
        return "incomplete_population"
    return "eligible"


def _signal(value: float, threshold: float) -> _Signal:
    return "at_or_above" if value >= threshold else "below"


def _eligible_signals(evidence: tuple[ProbeEvidenceRead, ...]) -> set[_Signal]:
    return {row.signal for row in evidence if row.status == "eligible" and row.signal is not None}


def _incompatible_signal(predicted: _Signal, signals: set[_Signal]) -> bool:
    return len(signals) == 1 and predicted not in signals


def _branches(
    request: ConditionalModelDecisionRequest,
    comparison: ModelwiseComparisonRead,
    row_indexes: dict[str, int],
    signals: set[_Signal],
) -> tuple[ConditionalModelBranch, ...]:
    result = []
    groups = sorted(request.strata, key=lambda row: row_indexes[row.group])
    counts = request.scope.denominator
    metric = "outcome_probability"
    caps = {
        row.group: ConstraintSpec(
            constraint_id=f"hard_group_ceiling_{index}",
            slot_id=metric,
            operator="<=",
            value=Decimal(str(row.hard_loss_ceiling)),
        )
        for index, row in enumerate(groups)
    }
    for contrast in comparison.contrasts:
        rows = {row.row_index: row for row in contrast.strata}
        group_losses = {
            arm: {group.group: getattr(rows[row_indexes[group.group]], arm) for group in groups}
            for arm in _ARMS
        }
        losses = {
            arm: fsum(counts[group] * value for group, value in by_group.items())
            / sum(counts.values())
            for arm, by_group in group_losses.items()
        }
        violations = {
            arm: tuple(
                group
                for group, cap in caps.items()
                if check_measured_hard_bound(
                    cap,
                    cap,
                    {metric: Decimal(str(by_group[group]))},
                    group_matches=group in counts,
                ).status
                != "compliant"
            )
            for arm, by_group in group_losses.items()
        }
        if any(
            not 0 <= loss <= 1 for by_group in group_losses.values() for loss in by_group.values()
        ):
            raise ValueError("conditional_model_decision_non_probability_loss")
        probe_value = group_losses[request.probe.arm][request.probe.group]
        predicted = _signal(probe_value, request.probe.threshold)
        incompatible = _incompatible_signal(predicted, signals)
        ranked = {arm: value for arm, value in losses.items() if not violations[arm]}
        result.append(
            ConditionalModelBranch(
                model_ref=contrast.model_ref,
                losses=losses,
                group_losses=group_losses,
                hard_limit_violations=violations,
                preferred_options=_best(ranked)[1],
                probe_value=probe_value,
                predicted_signal=predicted,
                support=ClaimSupportStatus.REFUTED
                if incompatible
                else ClaimSupportStatus.WEAKLY_SUPPORTED,
                reason="incompatible_probe_signal" if incompatible else "observationally_open",
            )
        )
    return tuple(result)


def _best_options(
    branches: tuple[ConditionalModelBranch, ...],
) -> tuple[float | None, tuple[_Arm, ...]]:
    if not branches:
        return None, ()
    return _best(
        {
            arm: fsum(branch.losses[arm] for branch in branches) / len(branches)
            for arm in _ARMS
            if all(not branch.hard_limit_violations[arm] for branch in branches)
        }
    )


def _best(risks: dict[_Arm, float]) -> tuple[float | None, tuple[_Arm, ...]]:
    if not risks:
        return None, ()
    best = min(risks.values())
    return best, tuple(arm for arm, loss in risks.items() if isclose(loss, best, abs_tol=_EPSILON))


def _assess_probe(
    request: ConditionalModelDecisionRequest, remaining: tuple[ConditionalModelBranch, ...]
) -> ConditionalProbeRead:
    current, _ = _best_options(remaining)
    grouped = {
        signal: tuple(branch for branch in remaining if branch.predicted_signal == signal)
        for signal in {branch.predicted_signal for branch in remaining}
    }
    decisions = []
    for signal, rows in sorted(grouped.items()):
        risk, options = _best_options(rows)
        if risk is not None:
            decisions.append(
                SignalDecision(
                    signal=signal,
                    probability=len(rows) / len(remaining),
                    options=options,
                    risk=risk,
                )
            )
    gross = (
        max(0.0, current - fsum(row.probability * row.risk for row in decisions))
        if current is not None and len(decisions) == len(grouped)
        else None
    )
    probe = request.probe
    timely = (
        probe.on_time_probability
        if request.as_of < probe.expected_by < probe.decision_deadline
        else 0.0
    )
    return ConditionalProbeRead(
        group=probe.group,
        arm=probe.arm,
        threshold=probe.threshold,
        expected_by=probe.expected_by,
        decision_deadline=probe.decision_deadline,
        addressee=probe.addressee,
        cost=probe.cost,
        cost_unit=probe.cost_unit,
        timely_probability=timely,
        gross_value=gross,
        net_value=None if gross is None else timely * gross - probe.cost,
        signal_decisions=tuple(decisions),
    )
