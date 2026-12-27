"""Define executable causal tasks and persisted execution-result bundles.

Execution bundles are the post-readiness boundary object: Scientist runners
consume task specs such as ``BoundsEstimationTask`` and ``TemporalDTRTask``,
emit result rows, and persist a ``CausalExecutionBundle`` for downstream
governance, reporting, and artifact loading.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import AwareDatetime, Field, model_validator

from polisyos.ir._internal.validation import ensure_unique_ids
from polisyos.ir.artifacts import ArtifactStore, ArtifactTaskBinding, InputRef
from polisyos.ir.artifacts.contracts import ArtifactID, ArtifactOwnerDeclaration, CanonInfo
from polisyos.ir.artifacts.io import _get_owned_json_artifact, _put_owned_json_artifact
from polisyos.ir.governance.policy_spec import SyntheticTemporalAdaptationRule
from polisyos.ir.kernel.base import ID_PATTERN, KernelModel
from polisyos.ir.migrations.base import (
    CompatibilityMode,
    IRRepresentationRegistration,
    ResolvedSchemaAdmission,
    register_ir_representation,
    register_schema_version,
)
from polisyos.ir.model_layer.canon import CanonSpec
from polisyos.ir.observation.contracts import (
    IdentificationMode,
    ObservationFamily,
    StrategicResponseChannel,
)
from polisyos.ir.registry.refs import (
    BoundsBundleRef,
    CausalExecutionBundleRef,
    DynamicTreatmentRegimeRef,
    EffectTrajectoryBundleRef,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from polisyos.ir.analytics.dynamic_regime import (
        ContinuousTimeQuery,
        TemporalInterventionTrajectory,
    )
    from polisyos.ir.governance.policy_spec import TemporalInterventionSequence
    from polisyos.ir.observation.bundles import (
        BoundsEstimationBundle,
        DTRTreatmentSequenceBundleManifest,
    )
    from polisyos.ir.observation.contract_compilers import BoundsEstimationInput
else:
    from polisyos.ir.analytics.dynamic_regime import (
        ContinuousTimeQuery,
        TemporalInterventionTrajectory,
    )
    from polisyos.ir.governance.policy_spec import TemporalInterventionSequence
    from polisyos.ir.observation.bundles import (
        BoundsEstimationBundle,
        DTRTreatmentSequenceBundleManifest,
    )
    from polisyos.ir.observation.contract_compilers import BoundsEstimationInput


SCHEMA_VERSION_PATTERN = r"^\d+\.\d+$"
_CAUSAL_EXECUTION_SCHEMA_NAME = "ir.causal_execution_bundle"
_CAUSAL_EXECUTION_SCHEMA_VERSION = "1.0"
_CAUSAL_EXECUTION_ADAPTIVE_SCHEMA_VERSION = "1.1"
_CAUSAL_EXECUTION_PROGRAM_SCHEMA_VERSION = "1.2"


class BoundsEstimationTask(KernelModel):
    """Package one bounds-estimation run assembled from observation contracts.

    This task couples compiler output (``bounds_input``) with the strategy
    catalog in ``bundle`` and optional estimator parameters. Bounds runners can
    execute this object directly after readiness checks pass.
    """

    task_id: str = Field(..., pattern=ID_PATTERN)
    bounds_input: BoundsEstimationInput
    bundle: BoundsEstimationBundle
    params: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TemporalDTRObservation(KernelModel):
    """One source observation with event time and actual availability time."""

    observation_id: str = Field(..., pattern=ID_PATTERN)
    source: str = Field(..., min_length=1)
    metric: str = Field(..., min_length=1)
    unit: str = Field(..., min_length=1)
    event_at: AwareDatetime
    available_at: AwareDatetime
    value: float = Field(allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_observation_times(self) -> TemporalDTRObservation:
        if self.available_at < self.event_at:
            raise ValueError("temporal_dtr_observation_available_before_event")
        return self


class TemporalDTRTask(KernelModel):
    """Executable dynamic treatment regime task for sequential interventions.

    Tasks can be backed by a neutral dynamic-treatment payload, a bundle
    manifest, an explicit temporal intervention sequence, or raw step payloads.
    """

    task_id: str = Field(..., pattern=ID_PATTERN)
    dtr_method: Literal["q_learning", "a_learning", "owl", "dr_dtr"] = "q_learning"
    dynamic_treatment_data: dict[str, Any] | None = None
    bundle_manifest: DTRTreatmentSequenceBundleManifest | None = None
    temporal_sequence: TemporalInterventionSequence | None = None
    sequence_id: str | None = Field(default=None, pattern=ID_PATTERN)
    dynamic_intervention_id: str | None = Field(default=None, pattern=ID_PATTERN)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    compiled_interventions: Any | None = None
    identification_mode: IdentificationMode = IdentificationMode.SEQUENTIAL
    strategic_response_expected: bool = False
    transmission_channels: list[StrategicResponseChannel] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    n_units: int = Field(default=10, ge=10)
    time_ids: list[Any] = Field(default_factory=list)
    covariate_names: list[str] = Field(default_factory=list)
    outcome: list[float] | None = None
    continuous_time_query: ContinuousTimeQuery | None = None
    intervention_trajectory: TemporalInterventionTrajectory | None = None
    observations: list[TemporalDTRObservation] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    params: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_source(self) -> TemporalDTRTask:
        has_adaptive_rule = bool(
            self.temporal_sequence
            and any(step.adaptation_rule is not None for step in self.temporal_sequence.steps)
        ) or any(step.get("adaptation_rule") is not None for step in self.steps)
        if has_adaptive_rule:
            if self.dynamic_treatment_data is not None or (
                self.bundle_manifest is not None and self.bundle_manifest.contract_payload
            ):
                raise ValueError("synthetic_adaptation_cannot_change_provided_treatment_data")
            if self.temporal_sequence is not None and self.steps:
                raise ValueError("synthetic_adaptation_requires_single_sequence_source")
        observation_ids = [row.observation_id for row in self.observations]
        if len(observation_ids) != len(set(observation_ids)):
            raise ValueError("temporal_dtr_observation_ids_must_be_unique")
        has_manifest_payload = bool(
            self.bundle_manifest is not None and self.bundle_manifest.contract_payload
        )
        if any(
            (
                self.dynamic_treatment_data is not None,
                has_manifest_payload,
                self.temporal_sequence is not None,
                bool(self.steps),
            )
        ):
            return self
        raise ValueError(
            "temporal DTR task requires one of dynamic_treatment_data, "
            "bundle_manifest.contract_payload, temporal_sequence, or steps"
        )


class BoundsEstimationEntry(KernelModel):
    """Store the outcome of one bounds-estimation task.

    ``status`` is read by downstream reporting and governance: ``ok`` means the
    interval can be surfaced, while ``blocked`` means callers should inspect
    ``warnings`` and avoid treating ``interval`` as decision-grade output.
    """

    task_id: str = Field(..., pattern=ID_PATTERN)
    family: ObservationFamily
    status: Literal["ok", "blocked"]
    interval: tuple[float, float] | None = None
    width: float | None = None
    informative: bool = False
    warnings: list[str] = Field(default_factory=list)
    bounds_bundle_ref: BoundsBundleRef | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _derive_width(self) -> BoundsEstimationEntry:
        if self.interval is not None and self.width is None:
            object.__setattr__(self, "width", float(self.interval[1] - self.interval[0]))
        return self


class TemporalDTRAdaptiveDecision(KernelModel):
    """Persist the selected synthetic action and its exact source observations."""

    step_id: str = Field(..., pattern=ID_PATTERN)
    rule_id: str = Field(..., pattern=ID_PATTERN)
    rule_version: str = Field(..., min_length=1)
    rule_snapshot: SyntheticTemporalAdaptationRule
    decision_at: AwareDatetime
    decision_deadline: AwareDatetime
    branch: Literal["triggered", "not_triggered", "missing"]
    action_id: str = Field(..., pattern=ID_PATTERN)
    used_observations: list[TemporalDTRObservation] = Field(default_factory=list)
    fallback_reason: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_selected_observations(self) -> TemporalDTRAdaptiveDecision:
        if (self.rule_snapshot.rule_id, self.rule_snapshot.rule_version) != (
            self.rule_id,
            self.rule_version,
        ):
            raise ValueError("adaptive_decision_rule_snapshot_binding_mismatch")
        if (
            self.decision_at != self.rule_snapshot.decision_at
            or self.decision_deadline != self.rule_snapshot.decision_deadline
        ):
            raise ValueError("adaptive_decision_window_binding_mismatch")
        expected_action = {
            "triggered": self.rule_snapshot.on_trigger.action_id,
            "not_triggered": self.rule_snapshot.on_no_trigger.action_id,
            "missing": self.rule_snapshot.on_missing.action_id,
        }[self.branch]
        if self.action_id != expected_action:
            raise ValueError("adaptive_decision_action_does_not_match_rule_branch")
        if self.branch == "missing":
            if self.used_observations or self.fallback_reason is None:
                raise ValueError("adaptive_missing_branch_requires_fallback_reason")
        elif len(self.used_observations) != 1 or self.fallback_reason is not None:
            raise ValueError("adaptive_resolved_branch_requires_one_observation")
        if any(
            row.metric != self.rule_snapshot.observed_metric
            or row.unit != self.rule_snapshot.unit
            or row.event_at > self.decision_at
            or row.available_at > self.decision_at
            or (self.decision_at - row.event_at).total_seconds()
            > self.rule_snapshot.max_signal_age_seconds
            for row in self.used_observations
        ):
            raise ValueError("adaptive_decision_used_observation_outside_as_of_window")
        if self.branch != "missing":
            row = self.used_observations[0]
            rule = self.rule_snapshot
            matches = {
                "gt": row.value > rule.threshold,
                "gte": row.value >= rule.threshold,
                "lt": row.value < rule.threshold,
                "lte": row.value <= rule.threshold,
            }[rule.comparison]
            expected_branch = "triggered" if matches else "not_triggered"
            if self.branch != expected_branch:
                raise ValueError("adaptive_decision_branch_does_not_match_observation")
        return self

    @classmethod
    def select(
        cls,
        sequence: TemporalInterventionSequence,
        observations: Sequence[TemporalDTRObservation],
    ) -> list[TemporalDTRAdaptiveDecision]:
        """Select predeclared actions from only observations known at each decision."""

        decisions: list[TemporalDTRAdaptiveDecision] = []
        for step in sequence.steps:
            rule = step.adaptation_rule
            if rule is None:
                continue

            matching = [
                row
                for row in observations
                if row.metric == rule.observed_metric and row.unit == rule.unit
            ]
            known = [
                row
                for row in matching
                if row.event_at <= rule.decision_at and row.available_at <= rule.decision_at
            ]
            visible = [
                row
                for row in known
                if (rule.decision_at - row.event_at).total_seconds() <= rule.max_signal_age_seconds
            ]
            selected_observation: TemporalDTRObservation | None = None
            branch: str
            fallback_reason: str | None = None
            if not visible:
                branch = "missing"
                if any(
                    (rule.decision_at - row.event_at).total_seconds() > rule.max_signal_age_seconds
                    for row in known
                ):
                    fallback_reason = "observation_expired_before_decision"
                else:
                    fallback_reason = "no_matching_observation"
                action = rule.on_missing
            else:
                latest_key = max((row.available_at, row.event_at) for row in visible)
                latest = [row for row in visible if (row.available_at, row.event_at) == latest_key]
                if len(latest) != 1:
                    branch = "missing"
                    fallback_reason = "ambiguous_latest_observations"
                    action = rule.on_missing
                else:
                    selected_observation = latest[0]
                    matches = {
                        "gt": selected_observation.value > rule.threshold,
                        "gte": selected_observation.value >= rule.threshold,
                        "lt": selected_observation.value < rule.threshold,
                        "lte": selected_observation.value <= rule.threshold,
                    }[rule.comparison]
                    branch = "triggered" if matches else "not_triggered"
                    action = rule.on_trigger if matches else rule.on_no_trigger

            decisions.append(
                cls(
                    step_id=step.step_id,
                    rule_id=rule.rule_id,
                    rule_version=rule.rule_version,
                    rule_snapshot=rule,
                    decision_at=rule.decision_at,
                    decision_deadline=rule.decision_deadline,
                    branch=branch,
                    action_id=action.action_id,
                    used_observations=(
                        [] if selected_observation is None else [selected_observation]
                    ),
                    fallback_reason=fallback_reason,
                )
            )
        return decisions

    def assignment(self) -> int:
        """Return the declared branch value, independently of the action label."""
        return {
            "triggered": self.rule_snapshot.on_trigger,
            "not_triggered": self.rule_snapshot.on_no_trigger,
            "missing": self.rule_snapshot.on_missing,
        }[self.branch].treatment_assignment


class TemporalDTRProgramTrajectory(KernelModel):
    """Record active members after each synthetic step, including explicit holds."""

    sequence: TemporalInterventionSequence
    observations: list[TemporalDTRObservation]
    active_intervention_ids_by_step: list[list[str]]

    @staticmethod
    def _available(
        sequence: TemporalInterventionSequence, observations: Sequence[TemporalDTRObservation]
    ) -> list[TemporalDTRObservation]:
        cutoffs: dict[tuple[str, str], datetime] = {}
        for step in sequence.steps:
            rule = step.adaptation_rule
            if rule is not None:
                if rule.assignment_scope != "intervention":
                    raise ValueError("temporal_program_requires_intervention_scope")
                key = (rule.observed_metric, rule.unit)
                cutoffs[key] = max(rule.decision_at, cutoffs.get(key, rule.decision_at))
        if not cutoffs:
            raise ValueError("temporal_program_requires_adaptation")
        return [
            row
            for row in observations
            if (cutoff := cutoffs.get((row.metric, row.unit))) is not None
            and row.event_at <= cutoff
            and row.available_at <= cutoff
        ]

    @staticmethod
    def _members(
        sequence: TemporalInterventionSequence, decisions: Sequence[TemporalDTRAdaptiveDecision]
    ) -> list[list[str]]:
        assignments = {decision.step_id: decision.assignment() for decision in decisions}
        active: dict[str, None] = {}
        history: list[list[str]] = []
        for step in sequence.steps:
            if step.adaptation_rule is None or assignments[step.step_id]:
                active[step.intervention_id] = None
            else:
                active.pop(step.intervention_id, None)
            history.append(list(active))
        return history

    @classmethod
    def resolve(
        cls, sequence: TemporalInterventionSequence, observations: Sequence[TemporalDTRObservation]
    ) -> TemporalDTRProgramTrajectory:
        """Apply each branch only to its own intervention, in sequence order."""
        available = cls._available(sequence, observations)
        decisions = TemporalDTRAdaptiveDecision.select(sequence, available)
        return cls(
            sequence=sequence,
            observations=available,
            active_intervention_ids_by_step=cls._members(sequence, decisions),
        )

    def late_observations(
        self, *, step_id: str, as_of: datetime
    ) -> tuple[TemporalDTRObservation, ...]:
        """Explain a late release only when a later decision has made it visible.

        The original choice and its explanation are never revised. Observations
        released after every relevant decision are outside this recorded history.
        """
        if as_of.utcoffset() is None:
            raise ValueError("temporal_program_audit_requires_aware_time")
        step = next((step for step in self.sequence.steps if step.step_id == step_id), None)
        if step is None or step.adaptation_rule is None:
            raise ValueError("temporal_program_adaptive_step_required")
        rule = step.adaptation_rule
        return tuple(
            row
            for row in self.observations
            if row.metric == rule.observed_metric
            and row.unit == rule.unit
            and row.event_at <= rule.decision_at < row.available_at <= as_of
        )

    @model_validator(mode="after")
    def _replay_members(self) -> TemporalDTRProgramTrajectory:
        if (
            self.observations != self._available(self.sequence, self.observations)
            or len({row.observation_id for row in self.observations}) != len(self.observations)
            or any(not row.source.strip() for row in self.observations)
        ):
            raise ValueError("temporal_program_observation_set_invalid")
        decisions = TemporalDTRAdaptiveDecision.select(self.sequence, self.observations)
        if self.active_intervention_ids_by_step != self._members(self.sequence, decisions):
            raise ValueError("temporal_program_membership_replay_mismatch")
        return self


class TemporalDTRExecutionEntry(KernelModel):
    """Store one dynamic-treatment execution result and its artifact refs.

    Temporal DTR runners write ``value_estimate`` plus optional trajectory and
    policy refs; downstream governance reads ``status`` to decide whether the
    sequence result is usable or blocked.
    """

    task_id: str = Field(..., pattern=ID_PATTERN)
    sequence_id: str | None = Field(default=None, pattern=ID_PATTERN)
    dynamic_intervention_id: str | None = Field(default=None, pattern=ID_PATTERN)
    status: Literal["ok", "blocked"]
    dtr_method: Literal["q_learning", "a_learning", "owl", "dr_dtr"]
    value_estimate: float | None = None
    warnings: list[str] = Field(default_factory=list)
    dynamic_treatment_regime_ref: DynamicTreatmentRegimeRef | None = None
    effect_trajectory_bundle_ref: EffectTrajectoryBundleRef | None = None
    adaptive_decisions: list[TemporalDTRAdaptiveDecision] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    program_trajectory: TemporalDTRProgramTrajectory | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_program(self) -> TemporalDTRExecutionEntry:
        trajectory = self.program_trajectory
        if trajectory is None:
            if any(
                row.rule_snapshot.assignment_scope == "intervention"
                for row in self.adaptive_decisions or ()
            ):
                raise ValueError("temporal_program_trajectory_missing")
            return self
        if (
            self.status != "blocked"
            or self.value_estimate is not None
            or self.dynamic_treatment_regime_ref is not None
            or self.effect_trajectory_bundle_ref is not None
            or self.metadata.get("dynamic_treatment_evidence") != "synthetic_not_observed"
        ):
            raise ValueError("temporal_program_synthetic_only")
        if (
            self.sequence_id != trajectory.sequence.sequence_id
            or self.dynamic_intervention_id != trajectory.sequence.dynamic_intervention_id
            or self.adaptive_decisions
            != TemporalDTRAdaptiveDecision.select(trajectory.sequence, trajectory.observations)
        ):
            raise ValueError("temporal_program_decision_replay_mismatch")
        return self


class CausalExecutionBundle(KernelModel):
    """Persist bounds and sequential-treatment outputs with status and lineage metadata.

    Groups bounds and temporal treatment results emitted by Scientist runners
    so downstream governance, reporting, and artifact loading can treat the
    execution step as a single IR artifact.
    """

    schema_version: str = Field("1.0", pattern=SCHEMA_VERSION_PATTERN)
    bounds_results: list[BoundsEstimationEntry] = Field(default_factory=list)
    temporal_results: list[TemporalDTRExecutionEntry] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_unique_ids(self) -> CausalExecutionBundle:
        has_adaptive_decisions = any(
            entry.adaptive_decisions is not None for entry in self.temporal_results
        )
        if self.schema_version not in {
            _CAUSAL_EXECUTION_SCHEMA_VERSION,
            _CAUSAL_EXECUTION_ADAPTIVE_SCHEMA_VERSION,
            _CAUSAL_EXECUTION_PROGRAM_SCHEMA_VERSION,
        }:
            raise ValueError("causal_execution_bundle_schema_version_unsupported")
        has_program = any(entry.program_trajectory is not None for entry in self.temporal_results)
        if has_program and self.schema_version != _CAUSAL_EXECUTION_PROGRAM_SCHEMA_VERSION:
            if "schema_version" in self.model_fields_set:
                raise ValueError("temporal_program_requires_schema_1_2")
            object.__setattr__(self, "schema_version", _CAUSAL_EXECUTION_PROGRAM_SCHEMA_VERSION)
        if not has_program and self.schema_version == _CAUSAL_EXECUTION_PROGRAM_SCHEMA_VERSION:
            raise ValueError("temporal_program_trajectory_missing")
        if has_adaptive_decisions and self.schema_version == _CAUSAL_EXECUTION_SCHEMA_VERSION:
            if "schema_version" in self.model_fields_set:
                raise ValueError("adaptive_causal_execution_bundle_requires_schema_1_1")
            object.__setattr__(self, "schema_version", _CAUSAL_EXECUTION_ADAPTIVE_SCHEMA_VERSION)
        ensure_unique_ids(
            self.bounds_results,
            key_fn=lambda item: item.task_id,
            label="bounds_results.task_id",
        )
        ensure_unique_ids(
            self.temporal_results,
            key_fn=lambda item: item.task_id,
            label="temporal_results.task_id",
        )
        return self

    def root_artifact_ids(self) -> tuple[ArtifactID, ...]:
        """Return result artifacts that act as lineage roots for this execution bundle."""
        root_ids: set[str] = set()
        for bounds_entry in self.bounds_results:
            if bounds_entry.bounds_bundle_ref is not None:
                root_ids.add(str(bounds_entry.bounds_bundle_ref.artifact_id))
        for temporal_entry in self.temporal_results:
            if temporal_entry.dynamic_treatment_regime_ref is not None:
                root_ids.add(str(temporal_entry.dynamic_treatment_regime_ref.artifact_id))
            if temporal_entry.effect_trajectory_bundle_ref is not None:
                root_ids.add(str(temporal_entry.effect_trajectory_bundle_ref.artifact_id))
        return tuple(ArtifactID.model_validate(artifact_id) for artifact_id in sorted(root_ids))

    def artifact_task_bindings(self) -> tuple[ArtifactTaskBinding, ...]:
        """Map execution task ids onto the artifacts they produced."""
        bindings: list[ArtifactTaskBinding] = []
        for bounds_entry in sorted(self.bounds_results, key=lambda item: item.task_id):
            bounds_produced: list[ArtifactID] = []
            if bounds_entry.bounds_bundle_ref is not None:
                bounds_produced.append(bounds_entry.bounds_bundle_ref.artifact_id)
            bindings.append(
                ArtifactTaskBinding(
                    task_id=bounds_entry.task_id,
                    task_kind="bounds_estimation",
                    produced_artifact_ids=tuple(sorted(bounds_produced, key=str)),
                    metadata={"status": bounds_entry.status, "family": bounds_entry.family.value},
                )
            )
        for temporal_entry in sorted(self.temporal_results, key=lambda item: item.task_id):
            temporal_produced: list[ArtifactID] = []
            if temporal_entry.dynamic_treatment_regime_ref is not None:
                temporal_produced.append(temporal_entry.dynamic_treatment_regime_ref.artifact_id)
            if temporal_entry.effect_trajectory_bundle_ref is not None:
                temporal_produced.append(temporal_entry.effect_trajectory_bundle_ref.artifact_id)
            bindings.append(
                ArtifactTaskBinding(
                    task_id=temporal_entry.task_id,
                    task_kind="temporal_dtr",
                    produced_artifact_ids=tuple(sorted(temporal_produced, key=str)),
                    metadata={"status": temporal_entry.status, "method": temporal_entry.dtr_method},
                )
            )
        return tuple(bindings)


_OWNER_SCHEMA_NAME = "ir.causal_execution_bundle"
_OWNER_SCHEMA_VERSION = _CAUSAL_EXECUTION_PROGRAM_SCHEMA_VERSION
_OWNER_WIRE_POLICY = ("ir.owner.causalexecutionbundle.wire", "1")


def _owner_payload_version(payload: object) -> str:
    """Require an embedded source version; a DTO default is not historical evidence."""
    if not isinstance(payload, dict):
        raise TypeError("Owned CausalExecutionBundle payload must be a JSON object")
    version = payload.get("schema_version")
    if type(version) is not str or not version.strip():
        raise ValueError("Owned CausalExecutionBundle payload requires an explicit schema_version")
    return version


def _validate_owner_source(
    payload: object, admission: ResolvedSchemaAdmission
) -> CausalExecutionBundle:
    """Validate bytes only under this owner exact registered source representation."""
    registration = admission.source_registration
    if registration.schema_name != _OWNER_SCHEMA_NAME:
        raise ValueError("Owned CausalExecutionBundle source has the wrong schema name")
    if registration.payload_version != _owner_payload_version(payload):
        raise ValueError(
            "Owned CausalExecutionBundle payload version disagrees with its representation"
        )
    return CausalExecutionBundle.model_validate(payload)


def _project_owner_source(
    source: CausalExecutionBundle,
    admission: ResolvedSchemaAdmission,
) -> CausalExecutionBundle:
    """Preserve the validated source value when no semantic projection is declared."""
    if not isinstance(source, CausalExecutionBundle):
        raise TypeError("Owned CausalExecutionBundle source was not validated by its owner")
    if admission.source_registration.payload_version != source.schema_version:
        raise ValueError("Owned CausalExecutionBundle projection would change the source version")
    return source


def _validate_owner_profile(
    profile: CanonInfo,
    registration: IRRepresentationRegistration,
) -> bool:
    """Accept only the canonical profile used by this family real writer."""
    expected = CanonInfo.from_spec(CanonSpec(forbid_floats=False))
    return registration.profile_ref is None and profile == expected


_causalexecutionbundle_owner = ArtifactOwnerDeclaration(
    contract_id="ir.observation.causal_execution_bundle.v1",
    dto_fqn="polisyos.ir.observation.causal_execution.CausalExecutionBundle",
    abi_key="ir.causal_execution_bundle",
    registry_key="ir.causal_execution_bundle",
    kind="ir.causal_execution_bundle",
    media_type="application/json",
    purpose="ir.causal_execution_bundle.typed_consumer",
    policy_revision="ir.observation.causal_execution_bundle.v1.owner-admission.v1",
    accepted_wire_policies=(_OWNER_WIRE_POLICY,),
    payload_version_of=_owner_payload_version,
    validate_source=_validate_owner_source,
    project_for_consumer=_project_owner_source,
    validate_profile=_validate_owner_profile,
)


for _registered_version, _is_current in (
    (_CAUSAL_EXECUTION_SCHEMA_VERSION, False),
    (_CAUSAL_EXECUTION_ADAPTIVE_SCHEMA_VERSION, False),
    (_OWNER_SCHEMA_VERSION, True),
):
    register_schema_version(
        _OWNER_SCHEMA_NAME,
        _registered_version,
        compatibility=CompatibilityMode.NONE,
        notes=(
            "CausalExecutionBundle exact owner-admitted representation "
            + (
                "with synthetic program trajectories."
                if _is_current
                else "retained for existing artifacts."
            ),
        ),
    )
    register_ir_representation(
        registry_key=_causalexecutionbundle_owner.registry_key,
        owner_ref=_causalexecutionbundle_owner.contract_id,
        dto_abi=_causalexecutionbundle_owner.dto_fqn,
        wire_policy_ref=_OWNER_WIRE_POLICY[0],
        wire_policy_revision=_OWNER_WIRE_POLICY[1],
        schema_name=_OWNER_SCHEMA_NAME,
        schema_version=_registered_version,
        payload_version=_registered_version,
        profile_ref=None,
        readable=True,
        writable=True,
        current=_is_current,
        default_write=_is_current,
    )


def persist_causal_execution_bundle(
    store: ArtifactStore,
    bundle: CausalExecutionBundle,
    *,
    inputs: list[InputRef] | None = None,
    schema_name: str = _CAUSAL_EXECUTION_SCHEMA_NAME,
    schema_version: str | None = None,
) -> CausalExecutionBundleRef:
    """Persist a source-validated CausalExecutionBundle under its exact owned representation."""
    # Historical bundles retain their original representation. Never reissue
    # an effect or a regime from generated assignments as a new result.
    for entry in bundle.temporal_results:
        synthetic = (
            entry.metadata.get("source_precedence") in ("sequence_steps", "temporal_sequence")
            or entry.metadata.get("dynamic_treatment_evidence") == "synthetic_not_observed"
            or bool(entry.adaptive_decisions)
            or entry.program_trajectory is not None
        )
        if synthetic and (
            entry.status != "blocked"
            or entry.value_estimate is not None
            or entry.effect_trajectory_bundle_ref is not None
            or entry.dynamic_treatment_regime_ref is not None
        ):
            raise ValueError("synthetic_temporal_result_cannot_be_issued")
    resolved_schema_version = schema_version or bundle.schema_version
    if resolved_schema_version != bundle.schema_version:
        raise ValueError("causal_execution_bundle_schema_version_mismatch")
    selected = _put_owned_json_artifact(
        store,
        bundle.model_dump(mode="json"),
        owner=_causalexecutionbundle_owner,
        schema_name=schema_name,
        schema_version=resolved_schema_version,
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False),
    )
    return CausalExecutionBundleRef.model_validate(selected)


def load_causal_execution_bundle(
    store: ArtifactStore, ref: CausalExecutionBundleRef
) -> CausalExecutionBundle:
    """Read CausalExecutionBundle only after its trusted owner admits the stored representation."""
    return _get_owned_json_artifact(store, ref, owner=_causalexecutionbundle_owner)


__all__ = [
    "BoundsEstimationEntry",
    "BoundsEstimationTask",
    "CausalExecutionBundle",
    "TemporalDTRExecutionEntry",
    "TemporalDTRTask",
    "load_causal_execution_bundle",
    "persist_causal_execution_bundle",
]
