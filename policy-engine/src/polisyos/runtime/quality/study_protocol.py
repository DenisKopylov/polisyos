"""Replay preregistered finite studies against separately observed delivery and outcomes."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, localcontext
from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core import RunManifest
from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.ir import CausalGraphModelRef, load_causal_graph_model
from polisyos.runtime.quality.policy_trajectory import PolicyTrajectoryTrust
from polisyos.scientist.policy_design import PolicySlice

if TYPE_CHECKING:
    from collections.abc import Hashable, Iterable

    from polisyos.core.artifacts import FileSystemCAS, InputRef


_REGISTRATION = "runtime.quality.study_registration"
_EXPOSURE = "runtime.quality.study_first_exposure"
_OUTCOME = "runtime.quality.study_window_outcome"
_REMEDY = "runtime.quality.study_instrument_basis"
_STUDY = "runtime.quality.study_protocol"
_RULE = "study-protocol.finite-intent-to-treat.v2"
_INSTRUMENT_METHOD = "causal.design.causal_experiment_designer@1.0.0"
_PRODUCER = ProducerInfo(component="polisyos.runtime.quality.study_protocol", version="1.0")
_VERSIONED_PRODUCER = ProducerInfo(
    component="polisyos.runtime.quality.study_protocol", version="1.1"
)
_Name = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]
_Count = Annotated[int, Field(strict=True, ge=0, le=10_000)]
_Measure = Annotated[
    Decimal, Field(allow_inf_nan=False, ge=-1_000_000, le=1_000_000, decimal_places=6)
]
_Arm = Literal["treatment", "comparison"]
_Exclusion = Literal["ineligible_on_baseline", "duplicate_baseline_identity", "withdrawn"]
_WindowStatus = Literal["confirmatory_eligible", "descriptive_only", "unreturned"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class StudyVerifier(_Record):
    """Independently appointed key with a finite local authorization interval."""

    identity: _Name
    public_key_pem: str = Field(min_length=1, max_length=4096)
    permitted_from: AwareDatetime
    permitted_until: AwareDatetime

    @model_validator(mode="after")
    def _valid_interval(self) -> Self:
        if self.permitted_from >= self.permitted_until:
            raise ValueError("study_verifier_interval_invalid")
        return self


class StudyProtocolTrust(_Record):
    """Trust supplied by the operator for one local study and its separate clocks."""

    trajectory: PolicyTrajectoryTrust
    registration: StudyVerifier
    exposure: StudyVerifier
    outcome: StudyVerifier
    instrument: StudyVerifier | None = None


class StudyMetric(_Record):
    """Predeclared metric and the outcome field, unit, and reduction it uses."""

    metric_id: _Name
    definition_version: _Name
    unit: _Name
    observed_field: _Name
    definition: str = Field(min_length=1, max_length=1200)
    reduction: Literal["mean_difference_by_assignment"] = "mean_difference_by_assignment"


class StudyWindow(_Record):
    """A named half-open measurement window declared before collection."""

    window_id: _Name
    start_at: AwareDatetime
    end_at: AwareDatetime

    @model_validator(mode="after")
    def _nonempty(self) -> Self:
        if not self.start_at < self.end_at <= self.start_at + timedelta(days=366):
            raise ValueError("study_window_interval_invalid")
        return self


class StudyAssignment(_Record):
    """One pseudonymous unit in the frozen intention-to-treat denominator."""

    unit_id: _Name
    group: _Name
    arm: _Arm


class StudyStoppingRule(_Record):
    """Maximum deviations and minimum retained observations set before the first look."""

    minimum_per_arm: Annotated[int, Field(strict=True, ge=1, le=10_000)]
    maximum_missing: _Count
    maximum_assignment_deviations: _Count
    maximum_measurement_width: _Measure = Field(ge=0)
    allowed_exclusions: tuple[_Exclusion, ...] = Field(default=(), max_length=3)
    stop_on: Literal["planned_window_end"] = "planned_window_end"
    looks_per_window: Literal[1] = 1


class StudyRegistration(_Record):
    """One signed immutable revision binding a design to its exact executable program."""

    study_id: _Name
    revision: Annotated[int, Field(strict=True, ge=1)]
    previous_registration_ref: ArtifactRef | None = None
    rollout_ref: ArtifactRef
    policy_ref: ArtifactRef
    strategy_id: _Name
    case_id: _Name
    scope: PolicySlice
    registered_at: AwareDatetime
    metric: StudyMetric
    receipt_field: _Name
    windows: tuple[StudyWindow, ...] = Field(min_length=1, max_length=12)
    assignments: tuple[StudyAssignment, ...] = Field(min_length=2, max_length=10_000)
    stopping: StudyStoppingRule
    comparison: Literal["preassigned_comparison"] = "preassigned_comparison"

    @model_validator(mode="after")
    def _frozen_denominators(self) -> Self:
        if (self.previous_registration_ref is None) != (self.revision == 1):
            raise ValueError("study_revision_predecessor_required")
        if not _distinct(window.window_id for window in self.windows) or any(
            left.end_at > right.start_at for left, right in pairwise(self.windows)
        ):
            raise ValueError("study_windows_overlap_or_repeat")
        if not _distinct(row.unit_id for row in self.assignments) or (
            {row.arm for row in self.assignments} != {"treatment", "comparison"}
        ):
            raise ValueError("study_assignments_repeat_or_lack_comparison")
        return self


class StudyExposureUnit(_Record):
    """Receipt status for one intended member, including an unresolved observation."""

    unit_id: _Name
    receipt_status: Literal["received", "not_received", "unknown"] = "unknown"
    received_at: AwareDatetime | None = None

    @model_validator(mode="before")
    @classmethod
    def _legacy_receipt_status(cls, value: object) -> object:
        """Keep old signed rows readable without promoting missing receipt to nonreceipt."""
        if not isinstance(value, dict) or "receipt_status" in value:
            return value
        normalized = dict(value)
        normalized["receipt_status"] = (
            "received" if normalized.get("received_at") is not None else "unknown"
        )
        return normalized

    @model_validator(mode="after")
    def _status_matches_clock(self) -> Self:
        if (self.receipt_status == "received") != (self.received_at is not None):
            raise ValueError("study_exposure_receipt_status_clock_mismatch")
        return self


class StudyExposure(_Record):
    """Independent chronology binding the receipt witnessed before first exposure."""

    registration_ref: ArtifactRef
    policy_ref: ArtifactRef
    strategy_id: _Name
    scope: PolicySlice
    registration_seen_at: AwareDatetime
    first_at: AwareDatetime | None = None
    observed_until: AwareDatetime
    recorded_at: AwareDatetime
    units: tuple[StudyExposureUnit, ...] = Field(min_length=1, max_length=10_000)

    @model_validator(mode="after")
    def _record_clock(self) -> Self:
        actual = [row.received_at for row in self.units if row.received_at is not None]
        if (
            not _distinct(row.unit_id for row in self.units)
            or (min(actual) if actual else None) != self.first_at
            or not self.registration_seen_at < (self.first_at or self.observed_until)
            or (actual and not max(actual) < self.observed_until)
            or not self.observed_until <= self.recorded_at
        ):
            raise ValueError("study_exposure_denominator_or_clock_invalid")
        return self


class StudyOutcomeUnit(_Record):
    """An observed point or interval, an explicit missing record, or an exclusion."""

    unit_id: _Name
    status: Literal["observed", "missing", "excluded"]
    measured_at: AwareDatetime | None = None
    lower: _Measure | None = None
    upper: _Measure | None = None
    exclusion: _Exclusion | None = None

    @model_validator(mode="after")
    def _validate_disposition(self) -> Self:
        if self.status == "observed":
            if (
                self.measured_at is None
                or self.lower is None
                or self.upper is None
                or self.lower > self.upper
                or self.exclusion is not None
            ):
                raise ValueError("study_observed_outcome_requires_bounds")
        elif any(value is not None for value in (self.measured_at, self.lower, self.upper)) or (
            self.exclusion is not None
        ) != (self.status == "excluded"):
            raise ValueError("study_unobserved_outcome_must_remain_distinct")
        return self


class StudyOutcome(_Record):
    """Independently measured results for one exact version, method and window."""

    registration_ref: ArtifactRef
    exposure_ref: ArtifactRef
    policy_ref: ArtifactRef
    strategy_id: _Name
    scope: PolicySlice
    metric: StudyMetric
    window: StudyWindow
    recorded_at: AwareDatetime
    units: tuple[StudyOutcomeUnit, ...] = Field(min_length=1, max_length=10_000)
    look: Annotated[int, Field(strict=True, ge=1)]

    @model_validator(mode="after")
    def _verify_known_outcomes(self) -> Self:
        if not _distinct(row.unit_id for row in self.units) or any(
            row.measured_at is not None and row.measured_at > self.recorded_at for row in self.units
        ):
            raise ValueError("study_outcome_duplicate_or_recorded_before_measurement")
        return self


class StudyInstrumentUnit(_Record):
    """Observed instrument and actual treatment for one registered unit."""

    unit_id: _Name
    instrument_received: Annotated[bool, Field(strict=True)]
    treatment_received: Annotated[bool, Field(strict=True)]


class StudyInstrumentAssumption(_Record):
    """A same-study reviewer assumption and the basis for judging it."""

    property: Literal["assignment_independence", "exclusion", "monotonicity", "stable_receipt"]
    basis: str = Field(min_length=6, max_length=1200)


class StudyInstrumentBasis(_Record):
    """Independent suitability review addressed to an exact diagnostic run."""

    run_ref: ArtifactRef
    diagnosis_ref: ArtifactRef
    graph_ref: ArtifactRef
    registration_ref: ArtifactRef
    window_id: _Name
    reviewed_at: AwareDatetime
    treatment: _Name
    instrument: _Name
    assumptions: tuple[StudyInstrumentAssumption, ...] = Field(min_length=4, max_length=4)
    units: tuple[StudyInstrumentUnit, ...] = Field(min_length=2, max_length=10_000)

    @model_validator(mode="after")
    def _validate_assessment(self) -> Self:
        if not _distinct(row.property for row in self.assumptions) or not _distinct(
            row.unit_id for row in self.units
        ):
            raise ValueError("study_instrument_basis_repeats_subject_or_assumption")
        return self


class StudyProtocolRequest(_Record):
    """Exact local view of one registered study at an explicit knowledge cutoff."""

    rollout_ref: ArtifactRef
    registration_ref: ArtifactRef
    exposure_ref: ArtifactRef | None = None
    outcome_refs: tuple[ArtifactRef, ...] = Field(default=(), max_length=24)
    known_at: AwareDatetime
    remedy_basis_ref: ArtifactRef | None = None


class StudyWindowRead(_Record):
    """Calculated results and qualification for one registered measurement window."""

    window_id: _Name
    start_at: AwareDatetime
    end_at: AwareDatetime
    status: _WindowStatus
    intended_denominator: _Count
    treatment_assigned_denominator: _Count | None = None
    treatment_receipt_bounds: tuple[_Count, _Count] | None = None
    treatment_receipt_unknown_count: _Count | None = None
    observed_denominator: _Count
    treatment_count: _Count
    comparison_count: _Count
    excluded_count: _Count
    assignment_deviations: _Count | None = None
    treatment_mean: Decimal | None = None
    control_mean: Decimal | None = None
    mean_difference: Decimal | None = None
    difference_bounds: tuple[Decimal, Decimal] | None = None
    zero_count: _Count = 0
    issues: tuple[str, ...] = ()
    outcome_ref: ArtifactRef | None = None
    received_outcome_refs: tuple[ArtifactRef, ...] = ()
    reported_window: StudyWindow | None = None
    reported_policy_ref: ArtifactRef | None = None
    outcome_recorded_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _receipt_bounds_fit_roster(self) -> Self:
        if self.treatment_receipt_bounds is not None and (
            self.treatment_receipt_bounds[0] > self.treatment_receipt_bounds[1]
            or self.treatment_assigned_denominator is None
            or self.treatment_receipt_bounds[1] > self.treatment_assigned_denominator
        ):
            raise ValueError("study_treatment_receipt_bounds_exceed_assignment_roster")
        if self.treatment_receipt_unknown_count is not None and (
            self.treatment_assigned_denominator is None
            or self.treatment_receipt_unknown_count > self.treatment_assigned_denominator
        ):
            raise ValueError("study_treatment_receipt_unknown_count_exceeds_roster")
        if self.treatment_receipt_bounds == (0, 0) and (
            self.mean_difference is not None or self.difference_bounds is not None
        ):
            raise ValueError("study_effect_unavailable_at_zero_treatment_receipt")
        return self


class StudyRemedyRead(_Record):
    """Result of a bounded instrument suitability review on exact same-run inputs."""

    status: Literal["candidate", "refused"]
    instrument: _Name
    basis_ref: ArtifactRef
    run_ref: ArtifactRef
    diagnosis_ref: ArtifactRef
    graph_ref: ArtifactRef
    method: str
    assumptions: tuple[str, ...]
    first_stage_difference: Decimal | None = None
    reasons: tuple[str, ...] = ()


class StudyProtocolRead(_Record):
    """Fresh historical or current read of the selected protocol and signed input chain."""

    result_ref: ArtifactRef
    request: StudyProtocolRequest
    registration_ref: ArtifactRef
    policy_ref: ArtifactRef
    population: _Name
    scope: PolicySlice
    registration: StudyRegistration
    exposure_ref: ArtifactRef | None = None
    first_exposure_at: AwareDatetime | None = None
    registration_seen_at: AwareDatetime | None = None
    exposure_observed_until: AwareDatetime | None = None
    exposure_recorded_at: AwareDatetime | None = None
    metric: StudyMetric
    windows: tuple[StudyWindowRead, ...]
    remedy: StudyRemedyRead | None = None
    source_artifact_schema_version: Literal["1.0", "1.1"]
    source_projection_rule_version: Literal[
        "study-protocol.finite-intent-to-treat.v1",
        "study-protocol.finite-intent-to-treat.v2",
    ]
    rule_version: Literal["study-protocol.finite-intent-to-treat.v2"] = _RULE
    authoritative_for: Literal["selected_local_study_evidence"] = "selected_local_study_evidence"
    may_not_use_for: tuple[str, ...] = (
        "field_conduct",
        "institutional_authority",
        "population_coverage_beyond_registered_assignments",
        "effect_of_receipt_without_separate_identification",
        "operative_posterior",
        "publication",
    )


class _StoredStudy(_Record):
    request: StudyProtocolRequest
    registration: StudyRegistration
    first_exposure_at: AwareDatetime | None = None
    registration_seen_at: AwareDatetime | None = None
    exposure_observed_until: AwareDatetime | None = None
    exposure_recorded_at: AwareDatetime | None = None
    windows: tuple[StudyWindowRead, ...]
    remedy: StudyRemedyRead | None = None
    rule_version: Literal[
        "study-protocol.finite-intent-to-treat.v1",
        "study-protocol.finite-intent-to-treat.v2",
    ] = _RULE


@dataclass(frozen=True, slots=True)
class _SignatureCheck:
    verifier: Ed25519Verifier
    key: str
    role: StudyVerifier


def _distinct[T: Hashable](values: Iterable[T]) -> bool:
    items = tuple(values)
    return len(set(items)) == len(items)


def _schema(kind: str) -> SchemaInfo:
    version = "1.1" if kind in {_EXPOSURE, _STUDY} else "1.0"
    return SchemaInfo(name=f"polisyos.{kind}", version=version)


def _producer(kind: str) -> ProducerInfo:
    return _VERSIONED_PRODUCER if kind in {_EXPOSURE, _STUDY} else _PRODUCER


def _artifact_contract_matches(store: FileSystemCAS, ref: ArtifactRef, kind: str) -> bool:
    manifest = store.get_manifest(ref)
    accepted = [(_schema(kind), _producer(kind))]
    if kind in {_EXPOSURE, _STUDY}:
        accepted.append((SchemaInfo(name=f"polisyos.{kind}", version="1.0"), _PRODUCER))
    return (manifest.artifact_schema, manifest.producer) in accepted


def _legacy_study_projection_shape(store: FileSystemCAS, ref: ArtifactRef) -> bool:
    """Accept only the original v1 projection shape for a v1 manifest."""
    body = load_core_json_artifact(store, ref)
    if not isinstance(body, dict) or body.get("rule_version") != (
        "study-protocol.finite-intent-to-treat.v1"
    ):
        return False
    windows = body.get("windows")
    if not isinstance(windows, list):
        return False
    new_window_fields = {
        "treatment_assigned_denominator",
        "treatment_receipt_bounds",
        "treatment_receipt_unknown_count",
    }
    return all(
        isinstance(window, dict) and not new_window_fields.intersection(window)
        for window in windows
    )


def _edge(ref: ArtifactRef, role: str) -> InputRef:
    if ref.manifest_profile_sha256 is None:
        raise ValueError(f"study_exact_selected_input_required:{role}")
    return input_ref_from_artifact_ref(ref, role=role)


def _same(left: ArtifactRef, right: ArtifactRef) -> bool:
    return artifact_ref_identity_key(left) == artifact_ref_identity_key(right)


def _put(store: FileSystemCAS, row: _Record, kind: str, edges: list[InputRef]) -> ArtifactRef:
    return store.put_json(
        row,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=_schema(kind),
            producer=_producer(kind),
            inputs=edges,
        ),
        return_selected_profile=True,
    )


def _load[T: _Record](store: FileSystemCAS, ref: ArtifactRef, kind: str, model: type[T]) -> T:
    _edge(ref, "selected")
    if (
        ref.kind != kind
        or ref.media_type != "application/json"
        or not _artifact_contract_matches(store, ref, kind)
    ):
        raise ValueError(f"study_selected_record_owner_mismatch:{kind}")
    if kind == _EXPOSURE:
        # Inspect stored keys before the compatibility validator supplies a
        # conservative status for legacy missing receipt timestamps.
        current = store.get_manifest(ref).artifact_schema == _schema(_EXPOSURE)
        body = load_core_json_artifact(store, ref)
        if not isinstance(body, dict) or not isinstance(body.get("units"), list):
            raise ValueError("study_exposure_schema_status_mismatch")
        if (not current and body.get("first_at") is None) or any(
            not isinstance(unit, dict) or ("receipt_status" in unit) != current
            for unit in body["units"]
        ):
            raise ValueError("study_exposure_schema_status_mismatch")
    return validate_core_model_json_artifact(model, store, ref)


def _match_edges(store: FileSystemCAS, ref: ArtifactRef, edges: list[InputRef]) -> None:
    if list(store.get_manifest(ref).inputs) != edges:
        raise ValueError("study_selected_input_lineage_mismatch")


def _registration_edges(row: StudyRegistration) -> list[InputRef]:
    edges = [_edge(row.rollout_ref, "rollout"), _edge(row.policy_ref, "program")]
    if row.previous_registration_ref is not None:
        edges.append(_edge(row.previous_registration_ref, "previous_registration"))
    return edges


def _exposure_edges(row: StudyExposure) -> list[InputRef]:
    return [_edge(row.registration_ref, "registration"), _edge(row.policy_ref, "program")]


def _outcome_edges(row: StudyOutcome) -> list[InputRef]:
    return [
        _edge(row.registration_ref, "registration"),
        _edge(row.exposure_ref, "exposure"),
        _edge(row.policy_ref, "program"),
    ]


def _instrument_edges(row: StudyInstrumentBasis) -> list[InputRef]:
    return [
        _edge(row.run_ref, "run"),
        _edge(row.diagnosis_ref, "diagnosis"),
        _edge(row.graph_ref, "causal_graph"),
        _edge(row.registration_ref, "registration"),
    ]


def _request_edges(row: StudyProtocolRequest) -> list[InputRef]:
    edges = [_edge(row.rollout_ref, "rollout"), _edge(row.registration_ref, "registration")]
    if row.exposure_ref is not None:
        edges.append(_edge(row.exposure_ref, "exposure"))
    edges.extend(_edge(ref, "outcome") for ref in row.outcome_refs)
    if row.remedy_basis_ref is not None:
        edges.append(_edge(row.remedy_basis_ref, "instrument_basis"))
    return edges


def persist_study_registration(store: FileSystemCAS, record: StudyRegistration) -> ArtifactRef:
    """Persist the precise protocol for signature by the appointed registration owner."""
    return _put(store, record, _REGISTRATION, _registration_edges(record))


def persist_study_exposure(store: FileSystemCAS, record: StudyExposure) -> ArtifactRef:
    """Persist independent first exposure and assignment receipt facts for signing."""
    return _put(store, record, _EXPOSURE, _exposure_edges(record))


def persist_study_outcome(store: FileSystemCAS, record: StudyOutcome) -> ArtifactRef:
    """Persist one returned outcome roster for signature by the measurement owner."""
    return _put(store, record, _OUTCOME, _outcome_edges(record))


def persist_study_instrument_basis(
    store: FileSystemCAS, record: StudyInstrumentBasis
) -> ArtifactRef:
    """Persist the selected same-run suitability facts for independent attestation."""
    return _put(store, record, _REMEDY, _instrument_edges(record))


def _checks(trust: StudyProtocolTrust) -> dict[str, _SignatureCheck]:
    roles = {
        "registration": trust.registration,
        "exposure": trust.exposure,
        "outcome": trust.outcome,
    }
    if trust.instrument is not None:
        roles["instrument"] = trust.instrument
    checks = {}
    for name, role in roles.items():
        verifier = Ed25519Verifier(strict_identity=True)
        key = verifier.load_trusted_key_pem(role.public_key_pem.encode(), identity=role.identity)
        checks[name] = _SignatureCheck(verifier, key, role)
    if not _distinct(item.role.identity for item in checks.values()) or not _distinct(
        item.key for item in checks.values()
    ):
        raise ValueError("study_roles_require_independent_signers")
    return checks


def _verified(
    store: FileSystemCAS, ref: ArtifactRef, at: AwareDatetime, check: _SignatureCheck
) -> bool:
    result = store.verify_signature(ref, check.verifier)
    return (
        result.ok
        and result.key_id == check.key
        and result.signer_identity == check.role.identity
        and check.role.permitted_from <= at < check.role.permitted_until
    )


def _rollout_issues(
    store: FileSystemCAS,
    registration: StudyRegistration,
    request: StudyProtocolRequest,
    trust: StudyProtocolTrust,
    exposure: StudyExposure | None,
) -> set[str]:
    from polisyos.runtime.quality.rollout_evaluation import (
        RolloutEvaluationTrust,
        read_rollout_evaluation,
    )

    rollout = read_rollout_evaluation(
        store, request.rollout_ref, trust=RolloutEvaluationTrust(trajectory=trust.trajectory)
    )
    reasons = set()
    if (
        not _same(registration.rollout_ref, request.rollout_ref)
        or rollout.selected_program_ref is None
        or not _same(registration.policy_ref, rollout.selected_program_ref)
        or (registration.strategy_id, registration.case_id, registration.scope)
        != (rollout.selected_strategy_id, rollout.case_id, rollout.scope)
    ):
        reasons.add("selected_rollout_program_or_scope_mismatch")
    study = rollout.study
    counts = Counter((row.arm, row.group) for row in registration.assignments)
    expected = {
        ("treatment", study.target_group): study.treated_n,
        ("comparison", study.comparison_group): study.comparison_n,
    }
    if counts != expected:
        reasons.add("selected_study_assignment_denominator_mismatch")
    if registration.stopping.minimum_per_arm < study.required_n_per_arm:
        reasons.add("selected_study_power_floor_weakened")
    if study.identifiability_status != "conditional":
        reasons.add("selected_study_design_unqualified")
    if registration.registered_at < rollout.request.as_of:
        reasons.add("selected_rollout_unavailable_at_registration")
    if (registration.metric.metric_id, registration.metric.unit) != (
        study.outcome_id,
        rollout.request.profile.outcome_unit,
    ):
        reasons.add("selected_study_metric_mismatch")
    if (
        rollout.first_start_on is None
        or registration.windows[0].start_at.astimezone(UTC).date()
        < max(rollout.first_start_on, study.observation_on)
        or registration.windows[-1].end_at
        > datetime.combine(study.expected_result_on + timedelta(days=1), time.min, UTC)
    ):
        reasons.add("selected_study_window_mismatch")
    if (
        exposure is not None
        and rollout.first_start_on is not None
        and exposure.first_at is not None
        and exposure.first_at.astimezone(UTC).date() < rollout.first_start_on
    ):
        reasons.add("study_first_exposure_before_selected_rollout_start")
    return reasons


def _registration(
    store: FileSystemCAS, request: StudyProtocolRequest, check: _SignatureCheck
) -> tuple[StudyRegistration, set[str]]:
    ref = request.registration_ref
    row = _load(store, ref, _REGISTRATION, StudyRegistration)
    _match_edges(store, ref, _registration_edges(row))
    reasons = set()
    if row.registered_at > request.known_at:
        reasons.add("study_registration_unavailable_at_cutoff")
    if not _verified(store, ref, row.registered_at, check):
        reasons.add("study_registration_signature_or_mandate_missing")
    if row.previous_registration_ref is not None:
        previous = _load(store, row.previous_registration_ref, _REGISTRATION, StudyRegistration)
        _match_edges(store, row.previous_registration_ref, _registration_edges(previous))
        if (
            not _verified(store, row.previous_registration_ref, previous.registered_at, check)
            or (row.study_id, row.case_id, row.scope, row.revision)
            != (previous.study_id, previous.case_id, previous.scope, previous.revision + 1)
            or row.registered_at <= previous.registered_at
            or (
                row.metric != previous.metric
                and row.metric.definition_version == previous.metric.definition_version
            )
        ):
            reasons.add("study_amended_registration_lineage_unqualified")
    return row, reasons


def _exposure(
    store: FileSystemCAS,
    request: StudyProtocolRequest,
    registration: StudyRegistration,
    check: _SignatureCheck,
) -> tuple[StudyExposure | None, set[str]]:
    ref = request.exposure_ref
    if ref is None:
        return None, {"study_first_exposure_unreturned"}
    row = _load(store, ref, _EXPOSURE, StudyExposure)
    _match_edges(store, ref, _exposure_edges(row))
    reasons = set()
    if row.recorded_at > request.known_at:
        return None, {"study_first_exposure_unavailable_at_cutoff"}
    if not _verified(store, ref, row.recorded_at, check):
        return None, {"study_exposure_signature_or_mandate_missing"}
    if (
        not _same(row.registration_ref, request.registration_ref)
        or not _same(row.policy_ref, registration.policy_ref)
        or (row.scope, row.strategy_id) != (registration.scope, registration.strategy_id)
    ):
        reasons.add("study_observed_exposure_revision_or_scope_mismatch")
    if (
        not registration.registered_at
        <= row.registration_seen_at
        < (row.first_at or row.observed_until)
    ):
        reasons.add("study_registration_not_witnessed_before_first_exposure")
    return row, reasons


def _assignment_deviations(
    registration: StudyRegistration,
    exposure: StudyExposure,
    window: StudyWindow,
) -> int | None:
    assigned = {item.unit_id: item.arm for item in registration.assignments}
    observed = {item.unit_id: item for item in exposure.units}
    if assigned.keys() != observed.keys():
        return None
    deviations = 0
    for unit_id, arm in assigned.items():
        receipt = observed[unit_id]
        if receipt.receipt_status == "unknown":
            return None
        if arm == "treatment":
            deviations += receipt.receipt_status == "not_received" or (
                receipt.received_at is not None and receipt.received_at > window.start_at
            )
        else:
            deviations += receipt.received_at is not None and receipt.received_at < window.end_at
    return deviations


def _treatment_receipt_coverage(
    registration: StudyRegistration, exposure: StudyExposure, window: StudyWindow
) -> tuple[tuple[int, int], int] | None:
    assigned = {item.unit_id: item.arm for item in registration.assignments}
    observed = {item.unit_id: item for item in exposure.units}
    if assigned.keys() != observed.keys() or exposure.observed_until < window.start_at:
        return None
    treatment_ids = (unit_id for unit_id, arm in assigned.items() if arm == "treatment")
    receipts = tuple(observed[unit_id] for unit_id in treatment_ids)
    confirmed = sum(
        row.receipt_status == "received"
        and row.received_at is not None
        and row.received_at <= window.start_at
        for row in receipts
    )
    unknown = sum(row.receipt_status == "unknown" for row in receipts)
    return (confirmed, confirmed + unknown), unknown


def _outcomes(
    store: FileSystemCAS, request: StudyProtocolRequest, check: _SignatureCheck
) -> dict[str, list[tuple[ArtifactRef, StudyOutcome]]]:
    selected: dict[str, list[tuple[ArtifactRef, StudyOutcome]]] = {}
    if not _distinct(artifact_ref_identity_key(ref) for ref in request.outcome_refs):
        raise ValueError("study_outcome_ref_repeated")
    for ref in request.outcome_refs:
        row = _load(store, ref, _OUTCOME, StudyOutcome)
        _match_edges(store, ref, _outcome_edges(row))
        if row.recorded_at <= request.known_at and _verified(store, ref, row.recorded_at, check):
            selected.setdefault(row.window.window_id, []).append((ref, row))
    return selected


def _reduce(
    treatment: list[StudyOutcomeUnit], comparison: list[StudyOutcomeUnit]
) -> tuple[Decimal | None, Decimal | None, tuple[Decimal, Decimal] | None]:
    def bounds(rows: list[StudyOutcomeUnit]) -> tuple[Decimal, Decimal] | None:
        if not rows:
            return None
        low = sum((item.lower for item in rows if item.lower is not None), Decimal(0))
        high = sum((item.upper for item in rows if item.upper is not None), Decimal(0))
        return low / len(rows), high / len(rows)

    with localcontext() as context:
        context.prec = 34
        treatment_bounds, control_bounds = bounds(treatment), bounds(comparison)
        difference = (
            (treatment_bounds[0] - control_bounds[1], treatment_bounds[1] - control_bounds[0])
            if treatment_bounds is not None and control_bounds is not None
            else None
        )
        treatment_mean = (
            treatment_bounds[0]
            if treatment_bounds is not None and treatment_bounds[0] == treatment_bounds[1]
            else None
        )
        control_mean = (
            control_bounds[0]
            if control_bounds is not None and control_bounds[0] == control_bounds[1]
            else None
        )
        return treatment_mean, control_mean, difference


def _window(
    registration: StudyRegistration,
    request: StudyProtocolRequest,
    window: StudyWindow,
    exposure: StudyExposure | None,
    current: list[tuple[ArtifactRef, StudyOutcome]],
    base_reasons: set[str],
) -> StudyWindowRead:
    issues = set(base_reasons)
    deviations = None
    receipt_coverage = None
    if exposure is not None:
        if window.end_at > exposure.observed_until:
            issues.add("study_exposure_history_incomplete")
        else:
            deviations = _assignment_deviations(registration, exposure, window)
            if deviations is None:
                issues.add("study_exposure_denominator_unverified")
                if any(row.receipt_status == "unknown" for row in exposure.units):
                    issues.add("study_exposure_receipt_unknown")
            elif deviations > registration.stopping.maximum_assignment_deviations:
                issues.add("study_assignment_deviation_limit_exceeded")
        receipt_coverage = _treatment_receipt_coverage(registration, exposure, window)
    assigned_treatment = sum(row.arm == "treatment" for row in registration.assignments)
    scope = {
        "window_id": window.window_id,
        "start_at": window.start_at,
        "end_at": window.end_at,
        "intended_denominator": len(registration.assignments),
        "treatment_assigned_denominator": assigned_treatment,
        "treatment_receipt_bounds": receipt_coverage[0] if receipt_coverage is not None else None,
        "treatment_receipt_unknown_count": receipt_coverage[1]
        if receipt_coverage is not None
        else None,
        "assignment_deviations": deviations,
        "received_outcome_refs": tuple(ref for ref, _ in current),
    }
    if receipt_coverage is not None and receipt_coverage[0] == (0, 0):
        issues.add("study_effect_unavailable_at_zero_treatment_receipt")
    if len(current) != 1:
        issues.add("study_window_unreturned" if not current else "study_unplanned_repeat_look")
        return StudyWindowRead(
            **scope,
            status="unreturned" if not current else "descriptive_only",
            observed_denominator=0,
            treatment_count=0,
            comparison_count=0,
            excluded_count=0,
            issues=tuple(sorted(issues)),
        )
    ref, outcome = current[0]
    exact_scope = _same(outcome.policy_ref, registration.policy_ref) and (
        outcome.scope,
        outcome.strategy_id,
        outcome.metric,
    ) == (registration.scope, registration.strategy_id, registration.metric)
    if (
        not _same(outcome.registration_ref, request.registration_ref)
        or request.exposure_ref is None
        or not _same(outcome.exposure_ref, request.exposure_ref)
        or not exact_scope
    ):
        issues.add("study_outcome_revision_or_scope_mismatch")
    if (
        outcome.window != window
        or outcome.recorded_at < window.end_at
        or (
            exposure is not None
            and exposure.first_at is not None
            and window.start_at < exposure.first_at
        )
    ):
        issues.add("study_outcome_window_or_cutoff_mismatch")
    if outcome.look != registration.stopping.looks_per_window:
        issues.add("study_unplanned_repeat_look")

    assigned = {item.unit_id: item.arm for item in registration.assignments}
    if not assigned.keys() <= {row.unit_id for row in outcome.units}:
        issues.add("study_intended_outcome_roster_not_returned")
    groups: dict[_Arm, list[StudyOutcomeUnit]] = {"treatment": [], "comparison": []}
    excluded = 0
    for row in outcome.units:
        if row.unit_id not in assigned:
            issues.add("study_outcome_subject_not_assigned")
        elif row.status == "excluded":
            if row.exclusion in registration.stopping.allowed_exclusions:
                excluded += 1
            else:
                issues.add("study_outcome_exclusion_unregistered")
        elif row.status == "observed" and row.measured_at is not None:
            if not window.start_at <= row.measured_at < window.end_at:
                issues.add("study_outcome_window_or_cutoff_mismatch")
            elif exact_scope:
                groups[assigned[row.unit_id]].append(row)
    counts = {arm: len(rows) for arm, rows in groups.items()}
    seen = sum(counts.values())
    missing = len(assigned) - seen
    if missing > registration.stopping.maximum_missing:
        issues.add("study_outcome_denominator_incomplete")
    elif missing:
        issues.add("study_outcome_available_case_only")
    if min(counts.values()) < registration.stopping.minimum_per_arm:
        issues.add("study_stopping_minimum_per_arm_unmet")
    observed = [row for rows in groups.values() for row in rows]
    if any(
        row.upper - row.lower > registration.stopping.maximum_measurement_width
        for row in observed
        if row.upper is not None and row.lower is not None
    ):
        issues.add("study_outcome_measurement_too_noisy")
    treatment, comparison, bounds = _reduce(groups["treatment"], groups["comparison"])
    return StudyWindowRead(
        **scope,
        status="descriptive_only" if issues else "confirmatory_eligible",
        treatment_count=counts["treatment"],
        comparison_count=counts["comparison"],
        observed_denominator=seen,
        excluded_count=excluded,
        treatment_mean=treatment,
        control_mean=comparison,
        mean_difference=(
            bounds[0]
            if receipt_coverage is not None
            and receipt_coverage[0] != (0, 0)
            and bounds is not None
            and bounds[0] == bounds[1]
            else None
        ),
        difference_bounds=(
            bounds if receipt_coverage is not None and receipt_coverage[0] != (0, 0) else None
        ),
        zero_count=sum(row.lower == row.upper == 0 for row in observed),
        issues=tuple(sorted(issues)),
        outcome_ref=ref,
        reported_window=outcome.window,
        reported_policy_ref=outcome.policy_ref,
        outcome_recorded_at=outcome.recorded_at,
    )


def _instrument_graph_support(
    store: FileSystemCAS, basis: StudyInstrumentBasis, outcome: str
) -> bool:
    from polisyos.foundry.methods import controlled_builtin_foundry_method_registry_scope

    graph = load_causal_graph_model(
        ensure_ir_artifact_store(store),
        CausalGraphModelRef.model_validate(basis.graph_ref.model_dump(mode="json")),
    )
    if (
        graph.dag_projection_refusal_code() is not None
        or not {basis.treatment, outcome, basis.instrument} <= set(graph.nodes)
        or len({basis.treatment, outcome, basis.instrument}) != 3
    ):
        return False
    with controlled_builtin_foundry_method_registry_scope() as (registry, _):
        method = registry.get(_INSTRUMENT_METHOD)
        result = method.pure_step(
            {"graph": graph},
            {"mode": "optimal_iv", "treatment": basis.treatment, "outcome": outcome},
        )["design_result"]
    return frozenset({basis.instrument}) in result["all_valid_iv_sets"]


def _remedy_run(store: FileSystemCAS, basis: StudyInstrumentBasis) -> RunManifest:
    manifest = store.get_manifest(basis.run_ref)
    if basis.run_ref.kind != "core.run_manifest" or manifest.artifact_schema != SchemaInfo(
        name="polisyos.core.RunManifest", version="0.1.0"
    ):
        raise ValueError("study_instrument_requires_native_run_manifest")
    return RunManifest.model_validate(load_core_json_artifact(store, basis.run_ref))


def _first_stage(
    basis: StudyInstrumentBasis,
    registration: StudyRegistration,
    exposure: StudyExposure,
    window: StudyWindow,
) -> Decimal | None:
    registered = {row.unit_id for row in registration.assignments}
    observed: dict[str, bool] = {}
    for row in exposure.units:
        if row.receipt_status == "unknown":
            return None
        observed[row.unit_id] = row.received_at is not None and row.received_at <= window.start_at
    if (
        {row.unit_id for row in basis.units} != registered
        or observed.keys() != registered
        or any(observed[row.unit_id] != row.treatment_received for row in basis.units)
    ):
        return None
    offered = [row.treatment_received for row in basis.units if row.instrument_received]
    withheld = [row.treatment_received for row in basis.units if not row.instrument_received]
    minimum = max(2, registration.stopping.minimum_per_arm)
    if min(len(offered), len(withheld)) < minimum:
        return None
    with localcontext() as context:
        context.prec = 34
        return Decimal(sum(offered)) / len(offered) - Decimal(sum(withheld)) / len(withheld)


def _read_remedy(
    store: FileSystemCAS,
    request: StudyProtocolRequest,
    trust: StudyProtocolTrust,
    check: _SignatureCheck | None,
    exposure: StudyExposure | None,
) -> StudyRemedyRead | None:
    ref = request.remedy_basis_ref
    if ref is None:
        return None
    basis = _load(store, ref, _REMEDY, StudyInstrumentBasis)
    _match_edges(store, ref, _instrument_edges(basis))
    selected = _load(store, basis.diagnosis_ref, _STUDY, _StoredStudy)
    run = _remedy_run(store, basis)
    reason = None
    difference = None
    if check is None or not _verified(store, ref, basis.reviewed_at, check):
        reason = "study_instrument_independent_review_unverified"
    elif (
        selected.request.remedy_basis_ref is not None
        or not _same(basis.registration_ref, request.registration_ref)
        or selected.request.model_copy(update={"known_at": request.known_at})
        != request.model_copy(update={"remedy_basis_ref": None})
        or selected.request.known_at > request.known_at
        or run.status not in {"ok", "success"}
        or run.finished_at is None
        or run.finished_at.tzinfo is None
        or not run.finished_at <= basis.reviewed_at <= request.known_at
        or not any(_same(basis.diagnosis_ref, ref) for ref in run.outputs)
        or not all(
            any(_same(required, ref) for ref in run.inputs)
            for required in (
                basis.registration_ref,
                basis.graph_ref,
                request.exposure_ref,
                *request.outcome_refs,
            )
            if required is not None
        )
    ):
        reason = "study_instrument_diagnosis_not_same_run"
    else:
        diagnosis = read_study_protocol(store, basis.diagnosis_ref, trust=trust)
        window_qualified = any(
            window.window_id == basis.window_id
            and window.status == "descriptive_only"
            and window.outcome_ref is not None
            and "study_assignment_deviation_limit_exceeded" in window.issues
            and set(window.issues)
            <= {
                "study_assignment_deviation_limit_exceeded",
                "study_outcome_measurement_too_noisy",
            }
            for window in diagnosis.windows
        )
        window = next(
            (item for item in selected.registration.windows if item.window_id == basis.window_id),
            None,
        )
        if (
            not window_qualified
            or window is None
            or basis.treatment != selected.registration.receipt_field
            or exposure is None
            or window.end_at > exposure.observed_until
            or not _same(exposure.registration_ref, request.registration_ref)
            or not _same(exposure.policy_ref, selected.registration.policy_ref)
            or (exposure.scope, exposure.strategy_id)
            != (
                selected.registration.scope,
                selected.registration.strategy_id,
            )
        ):
            reason = "study_instrument_remedial_scope_unestablished"
        else:
            difference = _first_stage(basis, selected.registration, exposure, window)
            if difference is None or difference < Decimal("0.1"):
                reason = "study_instrument_first_stage_unqualified"
            elif not _instrument_graph_support(
                store, basis, selected.registration.metric.observed_field
            ):
                reason = "study_instrument_unsupported_by_selected_graph"
    return StudyRemedyRead(
        status="candidate" if reason is None else "refused",
        instrument=basis.instrument,
        basis_ref=ref,
        run_ref=basis.run_ref,
        diagnosis_ref=basis.diagnosis_ref,
        graph_ref=basis.graph_ref,
        method=_INSTRUMENT_METHOD,
        assumptions=tuple(f"{item.property}: {item.basis}" for item in basis.assumptions),
        first_stage_difference=difference,
        reasons=() if reason is None else (reason,),
    )


def _evaluate(
    store: FileSystemCAS, request: StudyProtocolRequest, trust: StudyProtocolTrust
) -> _StoredStudy:
    checks = _checks(trust)
    registration, issues = _registration(store, request, checks["registration"])
    exposure, exposure_issues = _exposure(store, request, registration, checks["exposure"])
    issues.update(exposure_issues)
    issues.update(_rollout_issues(store, registration, request, trust, exposure))
    outcomes = _outcomes(store, request, checks["outcome"])
    if set(outcomes) - {window.window_id for window in registration.windows}:
        issues.add("study_unregistered_window_received")
    windows = tuple(
        _window(
            registration,
            request,
            window,
            exposure,
            outcomes.get(window.window_id, []),
            issues,
        )
        for window in registration.windows
    )
    remedy = _read_remedy(store, request, trust, checks.get("instrument"), exposure)
    return _StoredStudy(
        request=request,
        registration=registration,
        first_exposure_at=exposure.first_at if exposure is not None else None,
        registration_seen_at=exposure.registration_seen_at if exposure is not None else None,
        exposure_observed_until=exposure.observed_until if exposure is not None else None,
        exposure_recorded_at=exposure.recorded_at if exposure is not None else None,
        windows=windows,
        remedy=remedy,
    )


def execute_study_protocol(
    store: FileSystemCAS, request: StudyProtocolRequest, *, trust: StudyProtocolTrust
) -> ArtifactRef:
    """Materialize the bounded study assessment and its exact source edges."""
    record = _evaluate(store, request, trust)
    return _put(store, record, _STUDY, _request_edges(record.request))


def read_study_protocol(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: StudyProtocolTrust
) -> StudyProtocolRead:
    """Recalculate the selected protocol and authenticated observations from source."""
    manifest = store.get_manifest(ref)
    record = _load(store, ref, _STUDY, _StoredStudy)
    _match_edges(store, ref, _request_edges(record.request))
    evaluated = _evaluate(store, record.request, trust)
    schema = manifest.artifact_schema
    source_projection_rule_version = record.rule_version
    if schema == _schema(_STUDY) and record != evaluated:
        raise ValueError("study_retained_projection_differs_from_native_inputs")
    if schema != _schema(_STUDY):
        # A v1.0 projection predates explicit receipt uncertainty. Its content is
        # retained, but its derived view is rebuilt from the same signed inputs.
        if not _legacy_study_projection_shape(store, ref):
            raise ValueError("study_legacy_projection_profile_mismatch")
        record = evaluated
    return StudyProtocolRead(
        **record.model_dump(),
        result_ref=ref,
        source_artifact_schema_version=schema.version if schema is not None else "1.0",
        source_projection_rule_version=source_projection_rule_version,
        registration_ref=record.request.registration_ref,
        exposure_ref=record.request.exposure_ref,
        policy_ref=record.registration.policy_ref,
        population=record.registration.scope.group,
        scope=record.registration.scope,
        metric=record.registration.metric,
    )
