"""Value-of-Information schedulers that decide whether a candidate advances, defers, or retries."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.foundry.methods.selection_history import (
    MethodExecutionRecord,
    RuntimePredictor,
    SelectionHistoryStore,
)
from polisyos.scientist.methods.search.objective import (
    _POLICY_RUNTIME_INVOCATION_ABSENT,
    _POLICY_RUNTIME_INVOCATION_FIELDS,
    ObjectiveScoreAssessment,
    ObjectiveScoreStatus,
    SourceMetricObservation,
    _policy_runtime_invocation_bindings_status,
    _project_score_assessment_source,
    score_assessment_matches_source,
    source_observation_input_refs,
)
from polisyos.scientist.methods.search.voi_models import (
    VOIDecisionRecord,
    VOIDecisionType,
    VOIRunReport,
    stable_voi_decision_id,
)
from polisyos.scientist.orchestration.engine.budget import BudgetState

VOI_RUN_REPORT_KIND = "scientist.voi_run_report"
VOI_RUN_REPORT_SCHEMA_NAME = "polisyos.scientist.search.VOIRunReport"
VOI_RUN_REPORT_SCHEMA_VERSION = "1.0"
VOICostOrigin = Literal["reported", "estimated", "unknown"]
VOICostPredictionBasis = Literal[
    "stage_cost_configuration",
    "reported_history",
    "estimated_history_heuristic",
]


class ParetoSnapshot(BaseModel):
    """Expose assessed and unassessed Pareto positions used by VOI ranking."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    frontier_candidate_hashes: frozenset[str] = Field(default_factory=frozenset)
    near_frontier_candidate_hashes: frozenset[str] = Field(default_factory=frozenset)
    dominated_candidate_hashes: frozenset[str] = Field(default_factory=frozenset)
    unassessed_candidate_hashes: frozenset[str] = Field(default_factory=frozenset)
    assessment_status: Literal[
        "complete", "partial", "no_usable_inputs", "basis_limited", "legacy_limited"
    ] = "legacy_limited"

    def position_for(self, candidate_hash: str) -> str:
        if self.assessment_status != "complete" and (
            candidate_hash in self.frontier_candidate_hashes
            or candidate_hash in self.near_frontier_candidate_hashes
            or candidate_hash in self.dominated_candidate_hashes
        ):
            return "unassessed"
        if candidate_hash in self.unassessed_candidate_hashes:
            return "unassessed"
        if candidate_hash in self.dominated_candidate_hashes:
            return "dominated"
        if candidate_hash in self.frontier_candidate_hashes:
            return "frontier"
        if candidate_hash in self.near_frontier_candidate_hashes:
            return "near_frontier"
        return "unknown"


class ComputeEconomicsDecision(BaseModel):
    """Explain the predicted ROI, governance value, and cost/risk terms for one candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_id: str = Field(min_length=1)
    recommended_action: Literal["advance", "defer", "reject", "retry_cheaper"]
    expected_improvement_per_usd: float | None
    value_proxy_basis: Literal["supplied_numeric_proxy", "not_established"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Basis of the objective proxy used in the improvement ratio.",
    )
    expected_falsification_value: float
    expected_governance_value: float
    timeout_risk: float = Field(ge=0.0, le=1.0)
    replay_cost_usd: float = Field(ge=0.0)
    calibration_debt: float = Field(ge=0.0)
    current_pareto_position: str = Field(min_length=1)
    predicted_metric_vector: dict[str, float] = Field(default_factory=dict)
    promotion_likelihood: float = Field(default=0.0, ge=0.0, le=1.0)
    estimated_wall_seconds: float = Field(default=0.0, ge=0.0)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)
    estimated_cost_basis: VOICostPredictionBasis = "stage_cost_configuration"
    predicted_disagreement: float = Field(default=0.0, ge=0.0)
    exploration_bonus: float = 0.0
    reserved_calibration_budget_usd: float = Field(default=0.0, ge=0.0)
    scheduler_mode: str = Field(default="simple", min_length=1)

    @model_validator(mode="after")
    def _value_proxy_matches_improvement(self) -> ComputeEconomicsDecision:
        proxy_missing = self.value_proxy_basis == "not_established"
        if (self.expected_improvement_per_usd is None) != proxy_missing or (
            proxy_missing and "objective_value" in self.predicted_metric_vector
        ):
            raise ValueError("value proxy basis does not match the recorded improvement")
        return self


class SchedulingDecision(BaseModel):
    """Return the recommended routing action and priority for one funnel ticket."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_id: str = Field(min_length=1)
    priority: float
    next_level: int | None = None
    recommended_action: Literal["advance", "defer", "reject", "retry_cheaper"]
    reason: str = Field(min_length=1)
    economics: ComputeEconomicsDecision


class VOITrainingConfig(BaseModel):
    """Configure sample minima, ridge regularization, exploration, and calibration reserves."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_stage_observations: int = Field(default=5, ge=2, le=1000)
    min_promotion_observations: int = Field(default=4, ge=2, le=1000)
    ridge_alpha: float = Field(default=0.25, ge=0.0, le=100.0)
    cross_domain_weight: float = Field(default=0.0, ge=0.0, le=1.0)
    exploration_fraction_low_utilization: float = Field(default=0.15, ge=0.0, le=1.0)
    exploration_fraction_high_utilization: float = Field(default=0.05, ge=0.0, le=1.0)
    budget_utilization_switch: float = Field(default=0.7, ge=0.0, le=1.0)
    reserved_calibration_budget_fraction: float = Field(
        default=0.15,
        ge=0.0,
        le=0.95,
    )


class VOIModelStatus(BaseModel):
    """Report whether a predictive VOI sub-model is trained, degraded, or insufficiently sampled."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_name: str = Field(min_length=1)
    status: str = Field(min_length=1)
    sample_count: int = Field(default=0, ge=0)
    notes: list[str] = Field(default_factory=list)


class _VOIWorkPacketClaim(BaseModel):
    """Carry the CAS identities joined by the funnel's packet verifier.

    This is a persisted claim, not proof by itself. Snapshot restoration keeps it
    only after reopening the referenced packet and source result in CAS.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    packet_ref: ArtifactRef
    packet_schema_version: Literal["1.1"] = "1.1"
    run_id: str = Field(min_length=1)
    ticket_id: str = Field(min_length=1)
    candidate_hash: str = Field(min_length=1)
    candidate_ref: ArtifactRef
    source_result_ref: ArtifactRef
    stage_level: Literal[3, 4]
    stage_name: Literal["funnel_L3_medium", "funnel_L4_full"]
    fidelity: Literal["medium", "full"]
    evaluation_attempt_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_packet_identity(self) -> _VOIWorkPacketClaim:
        if (
            self.packet_ref.kind != "scientist.search.funnel_native_work_packet"
            or self.candidate_ref.kind != "scientist.policy_design.candidate"
            or self.source_result_ref.kind != "scientist.policy_evaluation_vector"
        ):
            raise ValueError("VOI work-packet claim has an unsupported artifact kind")
        expected = {3: ("funnel_L3_medium", "medium"), 4: ("funnel_L4_full", "full")}
        if (self.stage_name, self.fidelity) != expected[self.stage_level]:
            raise ValueError("VOI work-packet claim stage identity is inconsistent")
        return self


class VOIObservation(BaseModel):
    """Store one expensive-stage training sample for predictive VOI models."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_id: str = Field(min_length=1)
    run_id: str | None = Field(default=None, min_length=1)
    ticket_id: str | None = Field(default=None, min_length=1)
    work_packet_claim: _VOIWorkPacketClaim | None = None
    task_family: str = Field(default="policy", min_length=1)
    domain: str = Field(default="general", min_length=1)
    tenant_hash: str = Field(default="", min_length=0)
    stage_level: int = Field(default=0, ge=0)
    frontier_position: str = Field(default="unknown", min_length=1)
    features: dict[str, float] = Field(default_factory=dict)
    actual_objective_value: float | None = None
    objective_source: dict[str, Any] | None = None
    score_status: ObjectiveScoreStatus = ObjectiveScoreStatus.NOT_ESTABLISHED
    score_assessment: ObjectiveScoreAssessment | None = None
    actual_promising: bool = True
    duration_seconds: float = Field(default=0.0, ge=0.0)
    compute_cost_usd: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    compute_cost_origin: VOICostOrigin = "unknown"
    timeout_occurred: bool = False
    disagreement: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_serializer("score_assessment")
    def _serialize_score_assessment(
        self, assessment: ObjectiveScoreAssessment | None
    ) -> dict[str, Any] | None:
        """Retain the versioned assessment wire format in VOI snapshots."""
        return None if assessment is None else assessment.to_payload()

    @model_validator(mode="before")
    @classmethod
    def _preserve_unbound_legacy_evidence_as_unestablished(cls, value: Any) -> Any:
        """Retain scores only when their persisted source basis can be recomputed."""
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        metadata = payload.get("metadata")
        metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
        if "compute_cost_origin" not in payload and payload.get("compute_cost_usd") is not None:
            metadata.setdefault("legacy_untyped_compute_cost_usd", payload["compute_cost_usd"])
            payload["compute_cost_usd"] = None
            payload["compute_cost_origin"] = "unknown"

        raw_assessment = payload.get("score_assessment")
        if isinstance(raw_assessment, ObjectiveScoreAssessment):
            assessment = raw_assessment
        elif isinstance(raw_assessment, Mapping):
            assessment = ObjectiveScoreAssessment.from_payload(dict(raw_assessment))
        else:
            assessment = None
        raw_source = payload.get("objective_source")
        source = dict(raw_source) if isinstance(raw_source, Mapping) else None
        source_matches = (
            assessment is not None
            and source is not None
            and score_assessment_matches_source(assessment, source)
        )
        if not source_matches:
            legacy_value = payload.get("actual_objective_value")
            if legacy_value is not None:
                metadata.setdefault("legacy_unbound_actual_objective_value", legacy_value)
            payload["metadata"] = metadata
            payload["actual_objective_value"] = None
            payload["score_status"] = ObjectiveScoreStatus.NOT_ESTABLISHED.value
            payload["score_assessment"] = None
            payload["objective_source"] = None
            payload["disagreement"] = None
        else:
            payload["metadata"] = metadata
            payload["score_assessment"] = assessment
            payload["objective_source"] = source
        return payload

    @model_validator(mode="after")
    def _validate_cost_evidence(self) -> VOIObservation:
        if self.compute_cost_origin == "unknown":
            if self.compute_cost_usd is not None:
                raise ValueError("unknown VOI cost cannot carry an amount")
        elif self.compute_cost_usd is None:
            raise ValueError("reported or estimated VOI cost requires an amount")
        if self.score_assessment is None:
            if (
                self.score_status is ObjectiveScoreStatus.AVAILABLE
                or self.actual_objective_value is not None
            ):
                raise ValueError("VOI score without a typed assessment is diagnostic only")
            if self.score_status is not ObjectiveScoreStatus.NOT_ESTABLISHED:
                raise ValueError("VOI score status requires its typed assessment")
            if self.disagreement is not None:
                raise ValueError("VOI disagreement requires an admitted objective score")
        elif (
            self.score_status is not self.score_assessment.status
            or self.actual_objective_value != self.score_assessment.value
            or self.objective_source is None
            or not score_assessment_matches_source(self.score_assessment, self.objective_source)
        ):
            raise ValueError("VOI score differs from its persisted source assessment")
        elif (
            self.score_status is not ObjectiveScoreStatus.AVAILABLE
            and self.disagreement is not None
        ):
            raise ValueError("VOI disagreement requires an available objective score")
        claim = self.work_packet_claim
        if claim is not None and (
            self.run_id != claim.run_id
            or self.ticket_id != claim.ticket_id
            or self.candidate_id != claim.candidate_hash
            or self.stage_level != claim.stage_level
            or self.score_status is not ObjectiveScoreStatus.AVAILABLE
            or self.score_assessment is None
            or self.objective_source is None
            or self.actual_objective_value != self.score_assessment.value
        ):
            raise ValueError("VOI work-packet claim is not joined to its scored observation")
        return self


class PromotionObservation(BaseModel):
    """Attach the eventual promotion label to a previously observed candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_id: str = Field(min_length=1)
    task_family: str = Field(default="policy", min_length=1)
    domain: str = Field(default="general", min_length=1)
    tenant_hash: str = Field(default="", min_length=0)
    frontier_position: str = Field(default="unknown", min_length=1)
    features: dict[str, float] = Field(default_factory=dict)
    promoted: bool
    metadata: dict[str, Any] = Field(default_factory=dict)


class VOIModelSnapshot(BaseModel):
    """Persist predictive VOI training data, stage costs, and calibration metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = Field(default="1.4", pattern=r"^\d+\.\d+$")
    training_config: VOITrainingConfig = Field(default_factory=VOITrainingConfig)
    stage_costs: dict[int, float] = Field(default_factory=dict)
    observations: list[VOIObservation] = Field(default_factory=list)
    promotion_observations: list[PromotionObservation] = Field(default_factory=list)
    calibration_state: dict[str, Any] = Field(default_factory=dict)


def _policy_runtime_vector_schema_supported(version: str, vector: Any) -> bool:
    """Admit only the scalar vector form currently supported by VOI.

    The source producer emits PolicyEvaluationVector 1.2 when the typed
    method_metric_observations field is absent and 1.3 when that distinct
    method-evidence payload is present. VOI's scalar source-concordance has not
    selected the 1.3 method-evidence admission rule, so it refuses that form.
    """
    from polisyos.scientist.policy_design.objectives import PolicyEvaluationVector

    return (
        isinstance(vector, PolicyEvaluationVector)
        and version == "1.2"
        and not vector.method_metric_observations
    )


def _policy_runtime_source_concordance(vector: Any) -> dict[str, Any] | None:
    """Recompute the source projection and retain the typed vector for score replay.

    Search score assessments may select a ``policy_vector_channel`` rule. Replaying
    that rule requires both the current typed channel and its emitted simulation
    source; the projection alone cannot reproduce the assessment.
    """
    try:
        from polisyos.scientist.methods.search.objective import (
            _BALANCE_ALIASES,
            _DEFICIT_ALIASES,
            BudgetDeficitObjective,
        )
        from polisyos.scientist.policy_design.objectives import _score_source_projection

        score_source = vector.score_source
        metadata = vector.metadata
        if not isinstance(score_source, Mapping) or not isinstance(metadata, Mapping):
            return None
        source = dict(score_source)
        projection = _score_source_projection(source)
        if projection is None:
            return None

        def encode(value: Any) -> str:
            return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)

        if encode(projection) != encode(source):
            return None

        measurement = metadata.get("policy_runtime_fiscal_measurement")
        if not isinstance(measurement, Mapping) or set(measurement) != {
            "usable",
            "normalized_value",
            "source_values",
        }:
            return None
        fiscal_aliases = (*_BALANCE_ALIASES, *_DEFICIT_ALIASES)
        source_values = {name: source[name] for name in fiscal_aliases if name in source}
        claimed_source_values = measurement.get("source_values")
        if not isinstance(claimed_source_values, Mapping):
            return None
        if encode(dict(claimed_source_values)) != encode(source_values):
            return None

        objective = BudgetDeficitObjective().evaluate(source_values)
        usable = objective.score_status is ObjectiveScoreStatus.AVAILABLE
        normalized_value = objective.raw_value if usable else None
        expected = {
            "usable": usable,
            "normalized_value": normalized_value,
            "source_values": source_values,
        }
        if encode(dict(measurement)) != encode(expected):
            return None
        if (
            type(source.get("budget_deficit_objective_usable")) is not bool
            or "budget_deficit_objective_value" not in source
            or source.get("budget_deficit_objective_usable") is not usable
            or encode(source["budget_deficit_objective_value"]) != encode(normalized_value)
        ):
            return None
        return {
            **source,
            "policy_evaluation": vector,
            "simulation_results": source,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def _policy_evaluation_vector_source_chain_matches_store(
    store: Any,
    source_result_ref: ArtifactRef,
    candidate_ref: ArtifactRef,
    expected_candidate_id: str,
    *,
    completed_projection_basis: object | None = None,
) -> bool:
    """Reopen, type-check, and replay one complete policy-runtime source vector.

    Both live funnel intake and VOI snapshot restoration use this verifier so a
    typed packet claim cannot survive on a generic JSON mapping or a copied
    source-measurement assertion.
    """
    try:
        from polisyos.core.artifacts import (
            artifact_manifest_profile_sha256,
            input_ref_from_artifact_ref,
            load_core_json_artifact,
        )
        from polisyos.scientist.methods.search.objective import (
            recompute_source_government_balance,
        )
        from polisyos.scientist.policy_design.objectives import PolicyEvaluationVector

        if (
            source_result_ref.kind != "scientist.policy_evaluation_vector"
            or source_result_ref.manifest_profile_sha256 is None
            or candidate_ref.kind != "scientist.policy_design.candidate"
            or candidate_ref.manifest_profile_sha256 is None
        ):
            return False
        result_manifest = store.get_manifest(source_result_ref)
        if (
            result_manifest.artifact_id != source_result_ref.artifact_id
            or result_manifest.kind != source_result_ref.kind
            or result_manifest.media_type != source_result_ref.media_type
            or result_manifest.artifact_schema is None
            or result_manifest.artifact_schema.name
            != "polisyos.scientist.policy_design.PolicyEvaluationVector"
            or artifact_manifest_profile_sha256(result_manifest)
            != source_result_ref.manifest_profile_sha256
        ):
            return False

        payload = load_core_json_artifact(store, source_result_ref)
        if not isinstance(payload, Mapping):
            return False
        vector = PolicyEvaluationVector.model_validate(payload)
        if vector.model_dump(mode="json") != payload:
            return False
        schema_version = result_manifest.artifact_schema.version
        method_inputs = ()
        if schema_version == "1.3" and completed_projection_basis is not None:
            from polisyos.scientist.methods.search.funnel.method_metric_source import (
                selected_method_metric_work_inputs,
            )

            selected_inputs = selected_method_metric_work_inputs(
                store, completed_projection_basis, candidate_ref=candidate_ref, evaluation=vector
            )
            if selected_inputs is None:
                return False
            method_inputs = selected_inputs
        elif not _policy_runtime_vector_schema_supported(schema_version, vector):
            return False
        if vector.candidate_id != expected_candidate_id or not isinstance(
            vector.score_source, Mapping
        ):
            return False
        invocation = vector.metadata.get(
            "policy_runtime_invocation", _POLICY_RUNTIME_INVOCATION_ABSENT
        )
        bootstrap = vector.score_source.get("bootstrap", _POLICY_RUNTIME_INVOCATION_ABSENT)
        if (
            _policy_runtime_invocation_bindings_status(invocation, bootstrap)
            is not ObjectiveScoreStatus.AVAILABLE
        ):
            return False

        expected_inputs = [
            input_ref_from_artifact_ref(candidate_ref, role="candidate"),
            *method_inputs,
        ]
        source_measurement_payload = vector.metadata.get("policy_runtime_source_measurement")
        if source_measurement_payload is not None:
            observation = SourceMetricObservation.model_validate(source_measurement_payload)
            recomputed = recompute_source_government_balance(store, observation)
            if observation.model_dump(mode="json", exclude_none=False) != recomputed.model_dump(
                mode="json", exclude_none=False
            ):
                return False
            expected_inputs.extend(
                input_ref_from_artifact_ref(ref, role=role)
                for role, ref in source_observation_input_refs(observation)
            )

        actual_input_keys = sorted(
            (
                item.role,
                str(item.artifact_id),
                item.manifest_profile_sha256 is None,
                item.manifest_profile_sha256 or "",
            )
            for item in result_manifest.inputs
        )
        expected_input_keys = sorted(
            (
                item.role,
                str(item.artifact_id),
                item.manifest_profile_sha256 is None,
                item.manifest_profile_sha256 or "",
            )
            for item in expected_inputs
        )
        if actual_input_keys != expected_input_keys:
            return False

        return _policy_runtime_source_concordance(vector) is not None
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return False


def _work_packet_claim_matches_store(store: Any, observation: VOIObservation) -> bool:
    """Reopen a claimed packet and recompute its score-source join from CAS."""
    claim = observation.work_packet_claim
    assessment = observation.score_assessment
    if claim is None or assessment is None or observation.objective_source is None:
        return False
    try:
        from polisyos.core.artifacts import (
            artifact_manifest_profile_sha256,
            input_ref_from_artifact_ref,
            load_core_json_artifact,
        )
        from polisyos.scientist.methods.search.funnel.types import FunnelExecutedWorkPacket

        packet_manifest = store.get_manifest(claim.packet_ref)
        if (
            packet_manifest.artifact_id != claim.packet_ref.artifact_id
            or packet_manifest.kind != claim.packet_ref.kind
            or packet_manifest.media_type != claim.packet_ref.media_type
            or packet_manifest.artifact_schema is None
            or packet_manifest.artifact_schema.name
            != "polisyos.scientist.search.FunnelExecutedWorkPacket"
            or packet_manifest.artifact_schema.version != claim.packet_schema_version
            or artifact_manifest_profile_sha256(packet_manifest)
            != claim.packet_ref.manifest_profile_sha256
        ):
            return False
        packet = FunnelExecutedWorkPacket.model_validate(
            load_core_json_artifact(store, claim.packet_ref)
        )
        if (
            packet.schema_version != claim.packet_schema_version
            or packet.run_id != claim.run_id
            or packet.ticket_id != claim.ticket_id
            or packet.candidate_hash != claim.candidate_hash
            or packet.candidate_ref != claim.candidate_ref
            or packet.source_result_ref != claim.source_result_ref
            or packet.stage_level != claim.stage_level
            or packet.stage_name != claim.stage_name
            or packet.fidelity != claim.fidelity
            or packet.evaluation_attempt_id != claim.evaluation_attempt_id
        ):
            return False

        candidate_manifest = store.get_manifest(packet.candidate_ref)
        result_manifest = store.get_manifest(packet.source_result_ref)
        if (
            candidate_manifest.artifact_id != packet.candidate_ref.artifact_id
            or candidate_manifest.kind != packet.candidate_ref.kind
            or candidate_manifest.media_type != packet.candidate_ref.media_type
            or candidate_manifest.artifact_schema is None
            or candidate_manifest.artifact_schema.name
            != "polisyos.scientist.policy_design.PolicyCandidateSchema"
            or candidate_manifest.artifact_schema.version != "1.0"
            or artifact_manifest_profile_sha256(candidate_manifest)
            != packet.candidate_ref.manifest_profile_sha256
            or result_manifest.artifact_id != packet.source_result_ref.artifact_id
            or result_manifest.kind != "scientist.policy_evaluation_vector"
            or result_manifest.media_type != packet.source_result_ref.media_type
            or result_manifest.artifact_schema is None
            or result_manifest.artifact_schema.name
            != "polisyos.scientist.policy_design.PolicyEvaluationVector"
            or artifact_manifest_profile_sha256(result_manifest)
            != packet.source_result_ref.manifest_profile_sha256
        ):
            return False
        from polisyos.scientist.policy_design.objectives import PolicyEvaluationVector
        from polisyos.scientist.policy_design.schema import PolicyCandidateSchema

        candidate_payload = load_core_json_artifact(store, packet.candidate_ref)
        candidate = PolicyCandidateSchema.model_validate(candidate_payload)
        # The source-vector candidate_id and orchestrator candidate_hash are
        # separate identity namespaces. Their persisted joins are checked via
        # the packet claim above and the candidate-to-vector source chain below.
        if not _policy_evaluation_vector_source_chain_matches_store(
            store,
            packet.source_result_ref,
            packet.candidate_ref,
            candidate.candidate_id,
        ):
            return False
        result_vector = PolicyEvaluationVector.model_validate(
            load_core_json_artifact(store, packet.source_result_ref)
        )
        result_payload = result_vector.model_dump(mode="json")

        candidate_input = input_ref_from_artifact_ref(packet.candidate_ref, role="candidate")
        source_input = input_ref_from_artifact_ref(packet.source_result_ref, role="source_result")
        packet_input_keys = sorted(
            (
                item.role,
                str(item.artifact_id),
                item.manifest_profile_sha256 is None,
                item.manifest_profile_sha256 or "",
            )
            for item in packet_manifest.inputs
        )
        if packet_input_keys != sorted(
            (
                item.role,
                str(item.artifact_id),
                item.manifest_profile_sha256 is None,
                item.manifest_profile_sha256 or "",
            )
            for item in (candidate_input, source_input)
        ):
            return False

        metadata = result_vector.metadata
        invocation = metadata.get("policy_runtime_invocation")
        if not isinstance(invocation, Mapping):
            return False
        bootstrap = (
            result_payload.get("score_source", {}).get("bootstrap")
            if isinstance(result_payload.get("score_source"), Mapping)
            else None
        )
        if not isinstance(bootstrap, Mapping):
            return False
        packet_invocation = {
            name: getattr(packet, name) for name in _POLICY_RUNTIME_INVOCATION_FIELDS
        }
        if (
            _policy_runtime_invocation_bindings_status(invocation, bootstrap)
            is not ObjectiveScoreStatus.AVAILABLE
            or _policy_runtime_invocation_bindings_status(invocation, packet_invocation)
            is not ObjectiveScoreStatus.AVAILABLE
        ):
            return False

        source_measurement_payload = metadata.get("policy_runtime_source_measurement")
        expected_result_inputs = [candidate_input]
        if source_measurement_payload is not None:
            source_measurement = SourceMetricObservation.model_validate(source_measurement_payload)
            expected_result_inputs.extend(
                input_ref_from_artifact_ref(ref, role=role)
                for role, ref in source_observation_input_refs(source_measurement)
            )
        actual_result_input_keys = sorted(
            (
                item.role,
                str(item.artifact_id),
                item.manifest_profile_sha256 is None,
                item.manifest_profile_sha256 or "",
            )
            for item in result_manifest.inputs
        )
        expected_result_input_keys = sorted(
            (
                item.role,
                str(item.artifact_id),
                item.manifest_profile_sha256 is None,
                item.manifest_profile_sha256 or "",
            )
            for item in expected_result_inputs
        )
        candidate_inputs = [item for item in result_manifest.inputs if item.role == "candidate"]
        if actual_result_input_keys != expected_result_input_keys or candidate_inputs != [
            candidate_input
        ]:
            return False

        source_concordance = _policy_runtime_source_concordance(result_vector)
        if source_concordance is None:
            return False
        if (
            not score_assessment_matches_source(assessment, source_concordance)
            or _project_score_assessment_source(assessment, source_concordance)
            != observation.objective_source
        ):
            return False
        return True
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return False


class SimpleVOIScheduler:
    """Rank funnel tickets with a deterministic expected-improvement-per-cost heuristic.

    This scheduler does not train predictive models; it reads the latest
    cheap-stage signals, current Pareto position, and `BudgetState`, then emits
    `SchedulingDecision` records that distinguish candidate advancement, budget
    deferral, ROI rejection, and cheaper retry under timeout risk.
    """

    def __init__(
        self,
        *,
        stage_costs: Mapping[int, Decimal] | None = None,
        budget_key: str = "run",
        min_roi_threshold: float = 1.0,
        timeout_risk_threshold: float = 0.7,
        reserved_calibration_budget_fraction: float = 0.15,
    ) -> None:
        self._stage_costs = dict(stage_costs or {})
        self._budget_key = budget_key
        self._min_roi_threshold = float(min_roi_threshold)
        self._timeout_risk_threshold = float(timeout_risk_threshold)
        self._reserved_calibration_budget_fraction = max(
            0.0,
            min(0.95, float(reserved_calibration_budget_fraction)),
        )

    def prioritize(
        self,
        candidates: Sequence[Any],
        budget_remaining: BudgetState,
        frontier: ParetoSnapshot | None = None,
    ) -> list[SchedulingDecision]:
        snapshot = frontier or ParetoSnapshot()
        decisions = [
            self._prioritize_single(
                ticket,
                budget_remaining=budget_remaining,
                frontier=snapshot,
                exploration_weight=self._exploration_weight(budget_remaining),
            )
            for ticket in candidates
        ]
        return sorted(decisions, key=lambda item: item.priority, reverse=True)

    def report_for_decisions(
        self,
        *,
        run_id: str,
        decisions: Sequence[SchedulingDecision],
        calibration_status: str = "shadow_unvalidated",
        shadow_baseline_ref: ArtifactRef | None = None,
        input_refs_by_candidate_id: Mapping[str, Sequence[ArtifactRef]] | None = None,
        extra_decisions: Sequence[VOIDecisionRecord] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> VOIRunReport:
        """Project scheduler decisions into a persisted VOI report contract."""

        return build_voi_run_report(
            run_id=run_id,
            scheduling_decisions=decisions,
            calibration_status=calibration_status,
            shadow_baseline_ref=shadow_baseline_ref,
            input_refs_by_candidate_id=input_refs_by_candidate_id,
            extra_decisions=extra_decisions,
            metadata=metadata,
        )

    def report_for_candidates(
        self,
        *,
        run_id: str,
        candidates: Sequence[Any],
        budget_remaining: BudgetState,
        frontier: ParetoSnapshot | None = None,
        calibration_status: str = "shadow_unvalidated",
        shadow_baseline_ref: ArtifactRef | None = None,
    ) -> VOIRunReport:
        """Prioritize candidates and return the corresponding VOI run report."""

        return self.report_for_decisions(
            run_id=run_id,
            decisions=self.prioritize(candidates, budget_remaining, frontier),
            calibration_status=calibration_status,
            shadow_baseline_ref=shadow_baseline_ref,
        )

    def _prioritize_single(
        self,
        ticket: Any,
        *,
        budget_remaining: BudgetState,
        frontier: ParetoSnapshot,
        exploration_weight: float,
    ) -> SchedulingDecision:
        inputs = self._heuristic_inputs(ticket, frontier)
        estimated_cost = self._estimated_cost_decimal(inputs["next_level"])
        estimated_cost_float = max(float(estimated_cost), 0.0)
        value_proxy_available = inputs["value_proxy_available"]
        gate_ratio = (
            inputs["expected_value_proxy"] / estimated_cost_float
            if estimated_cost_float > 0.0
            else 0.0
        )
        exploration_bonus = exploration_weight * inputs["expected_information_gain"]
        reserved_calibration_budget_usd = self._reserved_calibration_budget_usd(budget_remaining)
        priority = ((1.0 - exploration_weight) * gate_ratio) + exploration_bonus
        economics = ComputeEconomicsDecision(
            candidate_id=inputs["candidate_id"],
            recommended_action="advance",
            expected_improvement_per_usd=gate_ratio if value_proxy_available else None,
            value_proxy_basis=(
                "supplied_numeric_proxy" if value_proxy_available else "not_established"
            ),
            expected_falsification_value=inputs["expected_information_gain"],
            expected_governance_value=inputs["governance_value"],
            timeout_risk=inputs["timeout_risk"],
            replay_cost_usd=float(estimated_cost),
            calibration_debt=0.0,
            current_pareto_position=inputs["pareto_position"],
            predicted_metric_vector=(
                {"objective_value": inputs["expected_value_proxy"]} if value_proxy_available else {}
            ),
            promotion_likelihood=inputs["governance_value"],
            estimated_wall_seconds=0.0,
            estimated_cost_usd=float(estimated_cost),
            predicted_disagreement=inputs["expected_information_gain"],
            exploration_bonus=exploration_bonus,
            reserved_calibration_budget_usd=reserved_calibration_budget_usd,
            scheduler_mode="simple",
        )
        action, reason = self._recommended_action(
            next_level=inputs["next_level"],
            pareto_position=inputs["pareto_position"],
            budget_remaining=budget_remaining,
            estimated_cost=estimated_cost,
            timeout_risk=inputs["timeout_risk"],
            expected_improvement_per_usd=gate_ratio,
            expected_information_gain=inputs["expected_information_gain"],
            is_sentinel=inputs["is_sentinel"],
            reserved_calibration_budget_usd=reserved_calibration_budget_usd,
            scheduler_mode="simple",
        )
        economics = economics.model_copy(update={"recommended_action": action})
        return SchedulingDecision(
            candidate_id=inputs["candidate_id"],
            priority=priority,
            next_level=inputs["next_level"],
            recommended_action=action,
            reason=reason,
            economics=economics,
        )

    def _heuristic_inputs(
        self,
        ticket: Any,
        frontier: ParetoSnapshot,
    ) -> dict[str, Any]:
        candidate_id = str(
            getattr(ticket, "candidate_hash", getattr(ticket, "ticket_id", "unknown"))
        )
        next_level = getattr(ticket, "next_level", None)
        last_result = self._last_result(ticket)
        cheap_signal = getattr(last_result, "cheap_signal", None)
        supplied_value_proxy = getattr(cheap_signal, "expected_value_proxy", None)
        expected_information_gain = float(getattr(cheap_signal, "expected_information_gain", 0.0))
        pareto_position = frontier.position_for(candidate_id)
        governance_value = {
            "frontier": 1.0,
            "near_frontier": 0.7,
            "unknown": 0.4,
            "unassessed": 0.4,
            "dominated": 0.0,
        }.get(pareto_position, 0.4)
        return {
            "candidate_id": candidate_id,
            "next_level": next_level,
            "expected_value_proxy": (
                0.0 if supplied_value_proxy is None else float(supplied_value_proxy)
            ),
            "value_proxy_available": supplied_value_proxy is not None,
            "expected_information_gain": expected_information_gain,
            "timeout_risk": self._timeout_risk(last_result),
            "pareto_position": pareto_position,
            "governance_value": governance_value,
            "is_sentinel": bool(
                getattr(ticket, "context", {}) and getattr(ticket, "context", {}).get("is_sentinel")
            ),
        }

    def _recommended_action(
        self,
        *,
        next_level: int | None,
        pareto_position: str,
        budget_remaining: BudgetState,
        estimated_cost: Decimal,
        timeout_risk: float,
        expected_improvement_per_usd: float,
        expected_information_gain: float,
        is_sentinel: bool,
        reserved_calibration_budget_usd: float,
        scheduler_mode: str,
    ) -> tuple[Literal["advance", "defer", "reject", "retry_cheaper"], str]:
        del scheduler_mode
        recommended_action: Literal["advance", "defer", "reject", "retry_cheaper"] = "advance"
        reason = "advance_by_voi"
        if pareto_position == "dominated" and not is_sentinel:
            recommended_action = "reject"
            reason = "dominated_candidate"
        elif next_level is not None and budget_remaining.would_exceed(
            self._budget_key,
            estimated_cost,
        ):
            recommended_action = "defer"
            reason = "budget_exhausted_for_next_level"
        elif (
            not is_sentinel
            and next_level is not None
            and next_level >= 4
            and self._violates_calibration_reserve(
                budget_remaining=budget_remaining,
                estimated_cost=estimated_cost,
                reserved_calibration_budget_usd=reserved_calibration_budget_usd,
            )
        ):
            recommended_action = "defer"
            reason = "reserved_calibration_budget"
        elif (
            next_level is not None
            and next_level >= 4
            and timeout_risk >= self._timeout_risk_threshold
        ):
            recommended_action = "retry_cheaper"
            reason = "high_timeout_risk"
        elif expected_improvement_per_usd < self._min_roi_threshold:
            if expected_information_gain > 0.0:
                reason = "advance_by_information_value"
            else:
                recommended_action = "reject"
                reason = "roi_below_threshold"
        return recommended_action, reason

    def _exploration_weight(self, budget_remaining: BudgetState) -> float:
        utilization = budget_remaining.utilization(self._budget_key)
        if utilization is None:
            return 0.15
        if utilization < 0.3:
            return 0.4
        if utilization < 0.7:
            return 0.15
        return 0.05

    def _estimated_cost_decimal(self, next_level: int | None) -> Decimal:
        return self._stage_costs.get(next_level or -1, Decimal("0"))

    def _reserved_calibration_budget_usd(self, budget_remaining: BudgetState) -> float:
        limit = budget_remaining.limits.get(self._budget_key)
        if limit is None:
            return 0.0
        return float(limit.max_usd) * self._reserved_calibration_budget_fraction

    def _violates_calibration_reserve(
        self,
        *,
        budget_remaining: BudgetState,
        estimated_cost: Decimal,
        reserved_calibration_budget_usd: float,
    ) -> bool:
        remaining = budget_remaining.remaining(self._budget_key)
        if remaining is None:
            return False
        post_spend_remaining = float(remaining - estimated_cost)
        return post_spend_remaining < reserved_calibration_budget_usd

    @staticmethod
    def _last_result(ticket: Any) -> Any | None:
        last_result = getattr(ticket, "last_result", None)
        if last_result is not None:
            return last_result
        stage_results = getattr(ticket, "stage_results", None)
        if not stage_results:
            return None
        return stage_results[max(stage_results)]

    @staticmethod
    def _timeout_risk(last_result: Any | None) -> float:
        if last_result is None:
            return 0.0
        feedback = getattr(last_result, "feedback", {}) or {}
        timeout_risk = feedback.get("timeout_risk", 0.0)
        try:
            timeout_risk_float = float(timeout_risk)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, min(1.0, timeout_risk_float))


class PredictiveVOIScheduler(SimpleVOIScheduler):
    """History-backed VOI scheduler with predictive models and hard fallbacks."""

    def __init__(
        self,
        *,
        stage_costs: Mapping[int, Decimal] | None = None,
        budget_key: str = "run",
        min_roi_threshold: float = 1.0,
        timeout_risk_threshold: float = 0.7,
        training_config: VOITrainingConfig | None = None,
    ) -> None:
        super().__init__(
            stage_costs=stage_costs,
            budget_key=budget_key,
            min_roi_threshold=min_roi_threshold,
            timeout_risk_threshold=timeout_risk_threshold,
            reserved_calibration_budget_fraction=(
                training_config.reserved_calibration_budget_fraction
                if training_config is not None
                else 0.15
            ),
        )
        self._training_config = training_config or VOITrainingConfig()
        self._observations: list[VOIObservation] = []
        self._promotion_observations: list[PromotionObservation] = []
        self._calibration_state: dict[str, Any] = {}
        self._runtime_history = SelectionHistoryStore()
        self._runtime_predictor = RuntimePredictor()
        self._runtime_predictor_record_count = 0

    @property
    def training_config(self) -> VOITrainingConfig:
        return self._training_config

    def observe_stage_result(
        self,
        *,
        candidate_id: str,
        run_id: str | None = None,
        ticket_id: str | None = None,
        work_packet_claim: _VOIWorkPacketClaim | None = None,
        task_family: str = "policy",
        domain: str = "",
        tenant_hash: str = "",
        stage_level: int,
        frontier_position: str = "unknown",
        cheap_signal: Any | None = None,
        actual_objective_value: float | None,
        score_assessment: ObjectiveScoreAssessment | None = None,
        objective_source: Mapping[str, Any] | None = None,
        actual_promising: bool,
        duration_seconds: float,
        compute_cost_usd: float | None,
        compute_cost_origin: VOICostOrigin,
        timeout_occurred: bool = False,
        disagreement: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Record stage evidence for the next prediction, report, or snapshot."""
        features = _feature_vector(
            cheap_signal=cheap_signal,
            frontier_position=frontier_position,
            stage_level=stage_level,
        )
        if compute_cost_usd is not None and (
            not math.isfinite(float(compute_cost_usd)) or float(compute_cost_usd) < 0.0
        ):
            raise ValueError("VOI compute cost must be finite and non-negative")
        if (compute_cost_origin == "unknown") != (compute_cost_usd is None):
            raise ValueError("VOI cost amount and origin do not agree")
        if (
            score_assessment is None
            or score_assessment.value != actual_objective_value
            or not score_assessment_matches_source(score_assessment, objective_source)
        ):
            score_assessment = None
            score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
            actual_objective_value = None
        else:
            score_status = score_assessment.status
            if score_status is not ObjectiveScoreStatus.AVAILABLE:
                actual_objective_value = None
        objective_source_basis = None
        if score_assessment is not None and isinstance(objective_source, Mapping):
            objective_source_basis = _project_score_assessment_source(
                score_assessment, objective_source
            )
            if objective_source_basis is None or not score_assessment_matches_source(
                score_assessment, objective_source_basis
            ):
                score_assessment = None
                score_status = ObjectiveScoreStatus.NOT_ESTABLISHED
                actual_objective_value = None
                objective_source_basis = None
        observation = VOIObservation(
            candidate_id=candidate_id,
            run_id=run_id,
            ticket_id=ticket_id,
            work_packet_claim=work_packet_claim,
            task_family=str(task_family or "policy"),
            domain=_normalized_scope_domain(domain, fallback_id=candidate_id),
            tenant_hash=str(tenant_hash or ""),
            stage_level=stage_level,
            frontier_position=frontier_position,
            features=features,
            actual_objective_value=(
                None if actual_objective_value is None else float(actual_objective_value)
            ),
            objective_source=objective_source_basis,
            score_status=score_status,
            score_assessment=score_assessment,
            actual_promising=bool(actual_promising),
            duration_seconds=max(float(duration_seconds), 0.0),
            compute_cost_usd=(None if compute_cost_usd is None else float(compute_cost_usd)),
            compute_cost_origin=compute_cost_origin,
            timeout_occurred=bool(timeout_occurred),
            disagreement=(
                None
                if actual_objective_value is None
                else max(
                    0.0,
                    float(
                        disagreement
                        if disagreement is not None
                        else abs(features["expected_value_proxy"] - float(actual_objective_value))
                    ),
                )
            ),
            metadata=dict(metadata or {}),
        )
        self._observations.append(observation)
        self._record_runtime_history(observation)

    def observe_promotion_outcome(
        self,
        *,
        candidate_id: str,
        promoted: bool,
        task_family: str = "policy",
        domain: str = "",
        tenant_hash: str = "",
        frontier_position: str = "unknown",
        cheap_signal: Any | None = None,
        stage_level: int = 4,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._promotion_observations.append(
            PromotionObservation(
                candidate_id=candidate_id,
                task_family=str(task_family or "policy"),
                domain=_normalized_scope_domain(domain, fallback_id=candidate_id),
                tenant_hash=str(tenant_hash or ""),
                frontier_position=frontier_position,
                features=_feature_vector(
                    cheap_signal=cheap_signal,
                    frontier_position=frontier_position,
                    stage_level=stage_level,
                ),
                promoted=bool(promoted),
                metadata=dict(metadata or {}),
            )
        )

    def update_calibration_state(
        self,
        metrics: Mapping[str, Any],
    ) -> None:
        self._calibration_state = dict(metrics)

    def snapshot(self) -> VOIModelSnapshot:
        self._refresh_runtime_predictor()
        return VOIModelSnapshot(
            training_config=self._training_config,
            stage_costs={level: float(cost) for level, cost in self._stage_costs.items()},
            observations=list(self._observations),
            promotion_observations=list(self._promotion_observations),
            calibration_state=dict(self._calibration_state),
        )

    @classmethod
    def from_snapshot(
        cls,
        snapshot: VOIModelSnapshot,
        *,
        budget_key: str = "run",
        min_roi_threshold: float = 1.0,
        timeout_risk_threshold: float = 0.7,
        artifact_store: Any | None = None,
    ) -> PredictiveVOIScheduler:
        scheduler = cls(
            stage_costs={level: Decimal(str(cost)) for level, cost in snapshot.stage_costs.items()},
            budget_key=budget_key,
            min_roi_threshold=min_roi_threshold,
            timeout_risk_threshold=timeout_risk_threshold,
            training_config=snapshot.training_config,
        )
        scheduler._observations = [
            observation
            if observation.work_packet_claim is None
            or (
                artifact_store is not None
                and _work_packet_claim_matches_store(artifact_store, observation)
            )
            else observation.model_copy(update={"work_packet_claim": None})
            for observation in snapshot.observations
        ]
        scheduler._promotion_observations = list(snapshot.promotion_observations)
        scheduler._calibration_state = dict(snapshot.calibration_state)
        for observation in scheduler._observations:
            scheduler._record_runtime_history(observation)
        scheduler._refresh_runtime_predictor()
        return scheduler

    def model_status(self) -> list[VOIModelStatus]:
        self._refresh_runtime_predictor()
        stage_count = len(self._observations)
        promotion_count = len(self._promotion_observations)
        calibration_mode = str(self._calibration_state.get("routing_mode", "normal"))
        base_status = "ready"
        notes: list[str] = []
        if calibration_mode != "normal":
            base_status = "conservative"
            notes.append(f"routing_mode={calibration_mode}")
        return [
            VOIModelStatus(
                model_name="cheap_causal_surrogate",
                status="ready"
                if stage_count >= self._training_config.min_stage_observations
                else "fallback",
                sample_count=stage_count,
                notes=notes,
            ),
            VOIModelStatus(
                model_name="runtime_timeout",
                status="ready"
                if stage_count >= self._training_config.min_stage_observations
                else "fallback",
                sample_count=stage_count,
                notes=[
                    "runtime_predictor_fitted"
                    if self._runtime_predictor.is_fitted
                    else "runtime_default"
                ],
            ),
            VOIModelStatus(
                model_name="uncertainty_proxy",
                status="ready"
                if stage_count >= self._training_config.min_stage_observations
                else "fallback",
                sample_count=stage_count,
                notes=notes,
            ),
            VOIModelStatus(
                model_name="promotion_likelihood",
                status=(
                    base_status
                    if promotion_count >= self._training_config.min_promotion_observations
                    else "fallback"
                ),
                sample_count=promotion_count,
                notes=notes,
            ),
        ]

    def prioritize(
        self,
        candidates: Sequence[Any],
        budget_remaining: BudgetState,
        frontier: ParetoSnapshot | None = None,
    ) -> list[SchedulingDecision]:
        if self._predictive_disabled():
            return super().prioritize(candidates, budget_remaining, frontier)
        if len(candidates) > 0:
            self._refresh_runtime_predictor()

        snapshot = frontier or ParetoSnapshot()
        decisions: list[SchedulingDecision] = []
        exploration_fraction = self._exploration_fraction(budget_remaining)
        for ticket in candidates:
            heuristic = self._heuristic_inputs(ticket, snapshot)
            context = _resolve_context(ticket)
            stage_slice = self._slice_stage_observations(context)
            promotion_slice = self._slice_promotion_observations(context)
            features = _feature_vector(
                cheap_signal=getattr(self._last_result(ticket), "cheap_signal", None),
                frontier_position=heuristic["pareto_position"],
                stage_level=heuristic["next_level"] or 0,
            )

            predicted_objective = _predict_continuous(
                stage_slice,
                features,
                target_getter=lambda obs: obs.actual_objective_value,
                alpha=self._training_config.ridge_alpha,
                minimum=self._training_config.min_stage_observations,
                fallback=heuristic["expected_value_proxy"],
            )
            predicted_disagreement = _predict_continuous(
                stage_slice,
                features,
                target_getter=lambda obs: obs.disagreement,
                alpha=self._training_config.ridge_alpha,
                minimum=self._training_config.min_stage_observations,
                fallback=heuristic["expected_information_gain"],
            )
            estimated_wall_seconds = self._predict_duration_seconds(
                features,
                heuristic["next_level"] or 0,
                stage_slice,
                fallback=0.0,
            )
            estimated_cost_usd, estimated_cost_basis = self._predict_cost_usd(
                stage_slice,
                features,
                heuristic["next_level"] or 0,
            )
            timeout_risk = _predict_probability(
                stage_slice,
                features,
                target_getter=lambda obs: 1.0 if obs.timeout_occurred else 0.0,
                alpha=self._training_config.ridge_alpha,
                minimum=self._training_config.min_stage_observations,
                fallback=heuristic["timeout_risk"],
            )
            promotion_likelihood = _predict_probability(
                promotion_slice,
                features,
                target_getter=lambda obs: 1.0 if obs.promoted else 0.0,
                alpha=self._training_config.ridge_alpha,
                minimum=self._training_config.min_promotion_observations,
                fallback=heuristic["governance_value"],
            )
            expected_improvement_per_usd = (
                predicted_objective / estimated_cost_usd if estimated_cost_usd > 0.0 else 0.0
            )
            calibration_debt = self._calibration_debt()
            governance_bonus = heuristic["governance_value"] * max(promotion_likelihood, 0.1)
            exploration_bonus = exploration_fraction * max(predicted_disagreement, 0.0)
            timeout_penalty = timeout_risk * 0.5
            replay_cost_penalty = min(estimated_cost_usd, 10.0) * 0.05
            calibration_penalty = calibration_debt * 0.3
            reserved_calibration_budget_usd = self._reserved_calibration_budget_usd(
                budget_remaining
            )
            priority = (
                expected_improvement_per_usd
                + exploration_bonus
                + governance_bonus
                - timeout_penalty
                - replay_cost_penalty
                - calibration_penalty
            )
            economics = ComputeEconomicsDecision(
                candidate_id=heuristic["candidate_id"],
                recommended_action="advance",
                expected_improvement_per_usd=expected_improvement_per_usd,
                expected_falsification_value=predicted_disagreement,
                expected_governance_value=governance_bonus,
                timeout_risk=max(0.0, min(1.0, timeout_risk)),
                replay_cost_usd=estimated_cost_usd,
                calibration_debt=calibration_debt,
                current_pareto_position=heuristic["pareto_position"],
                predicted_metric_vector={
                    "objective_value": predicted_objective,
                    "promising_probability": float(
                        prediction_bool_to_probability(predicted_objective)
                    ),
                },
                promotion_likelihood=max(0.0, min(1.0, promotion_likelihood)),
                estimated_wall_seconds=max(0.0, estimated_wall_seconds),
                estimated_cost_usd=max(0.0, estimated_cost_usd),
                estimated_cost_basis=estimated_cost_basis,
                predicted_disagreement=max(0.0, predicted_disagreement),
                exploration_bonus=exploration_bonus,
                reserved_calibration_budget_usd=reserved_calibration_budget_usd,
                scheduler_mode="predictive",
            )
            action, reason = self._recommended_action(
                next_level=heuristic["next_level"],
                pareto_position=heuristic["pareto_position"],
                budget_remaining=budget_remaining,
                estimated_cost=Decimal(str(estimated_cost_usd)),
                timeout_risk=max(timeout_risk, 0.0),
                expected_improvement_per_usd=expected_improvement_per_usd,
                expected_information_gain=heuristic["expected_information_gain"],
                is_sentinel=heuristic["is_sentinel"],
                reserved_calibration_budget_usd=reserved_calibration_budget_usd,
                scheduler_mode="predictive",
            )
            if (
                heuristic["next_level"] is not None
                and heuristic["next_level"] >= 4
                and self._model_confidence_low(stage_slice)
            ):
                action = "retry_cheaper"
                reason = "predictive_confidence_low"
            economics = economics.model_copy(update={"recommended_action": action})
            decisions.append(
                SchedulingDecision(
                    candidate_id=heuristic["candidate_id"],
                    priority=priority,
                    next_level=heuristic["next_level"],
                    recommended_action=action,
                    reason=reason,
                    economics=economics,
                )
            )
        return sorted(decisions, key=lambda item: item.priority, reverse=True)

    def _predictive_disabled(self) -> bool:
        routing_mode = str(self._calibration_state.get("routing_mode", "normal"))
        if routing_mode in {"conservative_routing", "no_promotion"}:
            return True
        return False

    def _slice_stage_observations(
        self, context: dict[str, str]
    ) -> list[tuple[VOIObservation, float]]:
        return _weighted_slice(
            self._observations,
            task_family=context["task_family"],
            domain=context["domain"],
            tenant_hash=context["tenant_hash"],
            cross_domain_weight=self._training_config.cross_domain_weight,
        )

    def _slice_promotion_observations(
        self,
        context: dict[str, str],
    ) -> list[tuple[PromotionObservation, float]]:
        return _weighted_slice(
            self._promotion_observations,
            task_family=context["task_family"],
            domain=context["domain"],
            tenant_hash=context["tenant_hash"],
            cross_domain_weight=self._training_config.cross_domain_weight,
        )

    def _record_runtime_history(self, observation: VOIObservation) -> None:
        """Append an admitted observation to the scheduler's runtime history."""
        if observation.actual_objective_value is None:
            return
        complexity = (
            1.0
            + observation.features.get("stage_level", 0.0)
            + observation.features.get("uncertainty_prior", 0.0)
        )
        self._runtime_history.record(
            MethodExecutionRecord(
                method_fqn=f"scientist.funnel.L{observation.stage_level}",
                timestamp=float(observation.metadata.get("timestamp", len(self._observations) + 1)),
                latency_ms=max(observation.duration_seconds, 0.0) * 1000.0,
                success=not observation.timeout_occurred,
                output_quality=max(0.0, min(1.0, observation.actual_objective_value)),
                data_characteristics={
                    "n_obs": max(1, int(100 * complexity)),
                    "n_features": max(1, len(observation.features)),
                },
                failure_type="timeout" if observation.timeout_occurred else None,
            )
        )

    def _refresh_runtime_predictor(self) -> None:
        """Fit the current append-only history once before reading or persisting it."""
        record_count = len(self._runtime_history)
        if record_count == self._runtime_predictor_record_count:
            return
        self._runtime_predictor.fit(self._runtime_history)
        self._runtime_predictor_record_count = record_count

    def _predict_duration_seconds(
        self,
        features: dict[str, float],
        stage_level: int,
        observations: list[tuple[VOIObservation, float]],
        *,
        fallback: float,
    ) -> float:
        if self._runtime_predictor.is_fitted:
            complexity = (
                1.0 + features.get("stage_level", 0.0) + features.get("uncertainty_prior", 0.0)
            )
            return (
                self._runtime_predictor.predict_ms(
                    f"scientist.funnel.L{stage_level}",
                    n_obs=max(1, int(100 * complexity)),
                    n_features=max(1, len(features)),
                )
                / 1000.0
            )
        return _predict_continuous(
            observations,
            features,
            target_getter=lambda obs: obs.duration_seconds,
            alpha=self._training_config.ridge_alpha,
            minimum=self._training_config.min_stage_observations,
            fallback=fallback,
        )

    def _predict_cost_usd(
        self,
        observations: list[tuple[VOIObservation, float]],
        features: dict[str, float],
        stage_level: int,
    ) -> tuple[float, VOICostPredictionBasis]:
        baseline = float(self._estimated_cost_decimal(stage_level))
        minimum = self._training_config.min_stage_observations
        for origin, basis in (
            ("reported", "reported_history"),
            ("estimated", "estimated_history_heuristic"),
        ):
            cost_rows = [
                (observation, weight)
                for observation, weight in observations
                if observation.compute_cost_origin == origin
                and observation.compute_cost_usd is not None
            ]
            if len(cost_rows) < minimum:
                continue
            predicted = _predict_continuous(
                cost_rows,
                features,
                target_getter=lambda obs: obs.compute_cost_usd,
                alpha=self._training_config.ridge_alpha,
                minimum=minimum,
                fallback=baseline,
            )
            if math.isfinite(predicted):
                return max(0.0, predicted), basis
        return max(0.0, baseline), "stage_cost_configuration"

    def _exploration_fraction(self, budget_remaining: BudgetState) -> float:
        utilization = budget_remaining.utilization(self._budget_key)
        if utilization is None or utilization < self._training_config.budget_utilization_switch:
            return self._training_config.exploration_fraction_low_utilization
        return self._training_config.exploration_fraction_high_utilization

    def _calibration_debt(self) -> float:
        sample_count = int(self._calibration_state.get("rolling_sample_count", 0) or 0)
        shortfall = max(0, self._training_config.min_stage_observations - sample_count)
        debt = shortfall / max(self._training_config.min_stage_observations, 1)
        if bool(self._calibration_state.get("promotion_ban_active")):
            debt += 0.5
        sentinel_rate = self._calibration_state.get("sentinel_pass_rate")
        if sentinel_rate is not None and float(sentinel_rate) < 0.95:
            debt += 0.25
        return max(0.0, min(1.0, debt))

    def _model_confidence_low(self, observations: list[tuple[VOIObservation, float]]) -> bool:
        return len(observations) < self._training_config.min_stage_observations


def _resolve_context(ticket: Any) -> dict[str, str]:
    context = getattr(ticket, "context", {}) or {}
    transfer = context.get("transfer_context")
    task_family = getattr(transfer, "task_family", None) or str(
        context.get("task_family", "policy")
    )
    domain = getattr(transfer, "domain", None) or _normalized_scope_domain(
        context.get("domain"),
        fallback_id=str(getattr(ticket, "candidate_hash", getattr(ticket, "ticket_id", "unknown"))),
    )
    tenant_hash = getattr(transfer, "tenant_hash", None) or str(context.get("tenant_hash", ""))
    return {
        "task_family": task_family or "policy",
        "domain": domain,
        "tenant_hash": tenant_hash,
    }


def _feature_vector(
    *,
    cheap_signal: Any | None,
    frontier_position: str,
    stage_level: int,
) -> dict[str, float]:
    supplied_value_proxy = getattr(cheap_signal, "expected_value_proxy", None)
    return {
        "expected_value_proxy": (
            0.0 if supplied_value_proxy is None else float(supplied_value_proxy)
        ),
        "expected_information_gain": float(getattr(cheap_signal, "expected_information_gain", 0.0)),
        "structural_validity": float(getattr(cheap_signal, "structural_validity", 0.5)),
        "causal_identifiability": float(getattr(cheap_signal, "causal_identifiability", 0.5)),
        "feasibility": float(getattr(cheap_signal, "feasibility", 0.5)),
        "uncertainty_prior": float(getattr(cheap_signal, "uncertainty_prior", 0.5)),
        "expected_harm_proxy": float(getattr(cheap_signal, "expected_harm_proxy", 0.5)),
        "frontier_score": {
            "frontier": 1.0,
            "near_frontier": 0.7,
            "unknown": 0.4,
            "dominated": 0.0,
        }.get(frontier_position, 0.4),
        "stage_level": float(stage_level),
    }


def _weighted_slice(
    items: Sequence[Any],
    *,
    task_family: str,
    domain: str,
    tenant_hash: str,
    cross_domain_weight: float,
) -> list[tuple[Any, float]]:
    sliced: list[tuple[Any, float]] = []
    for item in items:
        if tenant_hash and str(getattr(item, "tenant_hash", "")) != tenant_hash:
            continue
        if str(getattr(item, "task_family", "")) != task_family:
            continue
        item_domain = str(getattr(item, "domain", ""))
        if item_domain == domain:
            weight = 1.0
        elif cross_domain_weight > 0.0:
            weight = cross_domain_weight
        else:
            continue
        sliced.append((item, weight))
    return sliced


def _normalized_scope_domain(domain: Any, *, fallback_id: str) -> str:
    value = str(domain or "").strip()
    if value:
        return value
    normalized = str(fallback_id or "unknown").strip() or "unknown"
    return f"isolated::{normalized}"


def _predict_continuous(
    rows: list[tuple[Any, float]],
    features: dict[str, float],
    *,
    target_getter,
    alpha: float,
    minimum: int,
    fallback: float,
) -> float:
    usable_rows = [
        (item, weight, target_getter(item))
        for item, weight in rows
        if target_getter(item) is not None and math.isfinite(float(target_getter(item)))
    ]
    if len(usable_rows) < minimum:
        return float(fallback)
    if len(rows) < minimum:
        return float(fallback)
    keys = sorted(features)
    X = np.array(
        [
            [1.0, *[float(item.features.get(key, 0.0)) for key in keys]]
            for item, _weight, _target in usable_rows
        ],
        dtype=float,
    )
    y = np.array([float(target) for _item, _weight, target in usable_rows], dtype=float)
    w = np.sqrt(np.array([weight for _item, weight, _target in usable_rows], dtype=float))
    Xw = X * w[:, None]
    yw = y * w
    ridge = alpha * np.eye(X.shape[1], dtype=float)
    ridge[0, 0] = 0.0
    try:
        coeffs = np.linalg.solve(Xw.T @ Xw + ridge, Xw.T @ yw)
    except np.linalg.LinAlgError:
        return float(fallback)
    x = np.array([1.0, *[float(features.get(key, 0.0)) for key in keys]], dtype=float)
    prediction = float(x @ coeffs)
    if not math.isfinite(prediction):
        return float(fallback)
    return prediction


def _predict_probability(
    rows: list[tuple[Any, float]],
    features: dict[str, float],
    *,
    target_getter,
    alpha: float,
    minimum: int,
    fallback: float,
) -> float:
    latent = _predict_continuous(
        rows,
        features,
        target_getter=target_getter,
        alpha=alpha,
        minimum=minimum,
        fallback=fallback,
    )
    if len(rows) < minimum:
        return max(0.0, min(1.0, float(fallback)))
    clipped = max(-20.0, min(20.0, latent))
    return max(0.0, min(1.0, 1.0 / (1.0 + math.exp(-clipped))))


def prediction_bool_to_probability(value: float) -> float:
    """Prediction bool to probability helper."""
    return max(0.0, min(1.0, value))


def scheduling_decision_to_voi_record(
    decision: SchedulingDecision,
    *,
    run_id: str,
    sequence: int = 0,
    input_refs: Sequence[ArtifactRef] = (),
) -> VOIDecisionRecord:
    """Project an existing candidate scheduling decision into the Wave 2.3 VOI contract."""

    economics = decision.economics
    expected_cost = max(economics.estimated_cost_usd, economics.replay_cost_usd, 0.0)
    improvement_ratio = economics.expected_improvement_per_usd
    proxy_contribution = (
        improvement_ratio * max(expected_cost, 1e-9) if improvement_ratio is not None else 0.0
    )
    expected_value = (
        proxy_contribution
        + economics.expected_falsification_value
        + economics.expected_governance_value
        + economics.exploration_bonus
        - expected_cost
        - economics.calibration_debt
    )
    if decision.recommended_action in {"reject", "defer"}:
        expected_value = min(expected_value, 0.0)
    explanation = (
        f"{decision.reason}: {decision.recommended_action} candidate "
        f"{decision.candidate_id} with priority {decision.priority:.6f}."
    )
    metadata = {
        "candidate_id": decision.candidate_id,
        "priority": decision.priority,
        "next_level": decision.next_level,
        "current_pareto_position": economics.current_pareto_position,
        "promotion_likelihood": economics.promotion_likelihood,
        "scheduler_mode": economics.scheduler_mode,
        "timeout_risk": economics.timeout_risk,
        "estimated_wall_seconds": economics.estimated_wall_seconds,
    }
    if economics.value_proxy_basis is not None:
        metadata["value_proxy_basis"] = economics.value_proxy_basis
    if economics.value_proxy_basis == "not_established":
        metadata["expected_value_basis"] = "heuristic_available_signals"
        explanation += (
            " Expected value is a heuristic over available scheduling signals. "
            "The objective proxy is unavailable."
        )
    return VOIDecisionRecord(
        decision_id=stable_voi_decision_id(
            run_id=run_id,
            decision_type=VOIDecisionType.CANDIDATE_EVALUATION,
            subject_id=decision.candidate_id,
            sequence=sequence,
        ),
        run_id=run_id,
        decision_type=VOIDecisionType.CANDIDATE_EVALUATION,
        recommended_action=decision.recommended_action,
        expected_value=expected_value,
        expected_cost=expected_cost,
        expected_risk_reduction=max(
            economics.expected_falsification_value + economics.expected_governance_value,
            0.0,
        ),
        explanation=explanation,
        input_refs=list(input_refs),
        metadata=metadata,
    )


def build_voi_run_report(
    *,
    run_id: str,
    scheduling_decisions: Sequence[SchedulingDecision] = (),
    calibration_status: str = "shadow_unvalidated",
    shadow_baseline_ref: ArtifactRef | None = None,
    input_refs_by_candidate_id: Mapping[str, Sequence[ArtifactRef]] | None = None,
    extra_decisions: Sequence[VOIDecisionRecord] = (),
    metadata: Mapping[str, Any] | None = None,
) -> VOIRunReport:
    """Build a run-level VOI report from scheduler and advisory decisions."""

    refs_by_candidate = input_refs_by_candidate_id or {}
    decision_records = [
        scheduling_decision_to_voi_record(
            decision,
            run_id=run_id,
            sequence=index,
            input_refs=refs_by_candidate.get(decision.candidate_id, ()),
        )
        for index, decision in enumerate(scheduling_decisions)
    ]
    decision_records.extend(extra_decisions)
    total_expected_cost = sum(record.expected_cost for record in decision_records)
    return VOIRunReport(
        run_id=run_id,
        decisions=decision_records,
        total_expected_cost=total_expected_cost,
        calibration_status=calibration_status,
        shadow_baseline_ref=shadow_baseline_ref,
        metadata={
            "scheduler_decision_count": len(scheduling_decisions),
            "extra_decision_count": len(extra_decisions),
            **dict(metadata or {}),
        },
    )


def build_stop_search_voi_decision(
    *,
    run_id: str,
    marginal_expected_improvement: float,
    expected_cost_to_continue: float,
    safety_regression_risk: float = 0.0,
    input_refs: Sequence[ArtifactRef] = (),
    sequence: int = 0,
) -> VOIDecisionRecord:
    """Explain whether the next search step has enough VOI to continue."""

    expected_cost = max(float(expected_cost_to_continue), 0.0)
    expected_risk = max(float(safety_regression_risk), 0.0)
    expected_value = float(marginal_expected_improvement) - expected_cost - expected_risk
    action = "continue_search" if expected_value >= 0.0 else "stop_search"
    return VOIDecisionRecord(
        decision_id=stable_voi_decision_id(
            run_id=run_id,
            decision_type=VOIDecisionType.STOP_SEARCH,
            subject_id=f"continue_cost:{expected_cost:.6f}",
            sequence=sequence,
        ),
        run_id=run_id,
        decision_type=VOIDecisionType.STOP_SEARCH,
        recommended_action=action,
        expected_value=expected_value,
        expected_cost=expected_cost,
        expected_risk_reduction=max(expected_risk, 0.0),
        explanation=(
            f"{action}: marginal_expected_improvement="
            f"{float(marginal_expected_improvement):.6f}, "
            f"expected_cost_to_continue={expected_cost:.6f}, "
            f"safety_regression_risk={expected_risk:.6f}."
        ),
        input_refs=list(input_refs),
        metadata={
            "marginal_expected_improvement": float(marginal_expected_improvement),
            "safety_regression_risk": expected_risk,
        },
    )


def build_adversarial_challenge_voi_decision(
    *,
    run_id: str,
    candidate_id: str,
    promotion_likelihood: float,
    impact_score: float,
    expected_challenge_cost: float,
    expected_failure_discovery_value: float | None = None,
    input_refs: Sequence[ArtifactRef] = (),
    sequence: int = 0,
) -> VOIDecisionRecord:
    """Recommend adversarial challenge when a candidate is near promotion or high impact."""

    bounded_promotion = max(0.0, min(1.0, float(promotion_likelihood)))
    bounded_impact = max(0.0, min(1.0, float(impact_score)))
    expected_cost = max(float(expected_challenge_cost), 0.0)
    discovery_value = (
        max(float(expected_failure_discovery_value), 0.0)
        if expected_failure_discovery_value is not None
        else max(bounded_promotion, bounded_impact) * (0.5 + (0.5 * bounded_impact))
    )
    expected_risk_reduction = max(0.0, min(1.0, discovery_value))
    expected_value = expected_risk_reduction - expected_cost
    near_promotion_or_high_impact = bounded_promotion >= 0.7 or bounded_impact >= 0.7
    action = (
        "run_adversarial_challenge"
        if expected_value >= 0.0 and near_promotion_or_high_impact
        else "defer"
    )
    if expected_value < 0.0:
        action = "defer"
    return VOIDecisionRecord(
        decision_id=stable_voi_decision_id(
            run_id=run_id,
            decision_type=VOIDecisionType.ADVERSARIAL_CHALLENGE,
            subject_id=candidate_id,
            sequence=sequence,
        ),
        run_id=run_id,
        decision_type=VOIDecisionType.ADVERSARIAL_CHALLENGE,
        recommended_action=action,
        expected_value=expected_value,
        expected_cost=expected_cost,
        expected_risk_reduction=expected_risk_reduction,
        explanation=(
            f"{action}: candidate={candidate_id}, "
            f"promotion_likelihood={bounded_promotion:.6f}, "
            f"impact_score={bounded_impact:.6f}, "
            f"expected_challenge_cost={expected_cost:.6f}."
        ),
        input_refs=list(input_refs),
        metadata={
            "candidate_id": candidate_id,
            "promotion_likelihood": bounded_promotion,
            "impact_score": bounded_impact,
            "near_promotion_or_high_impact": near_promotion_or_high_impact,
        },
    )


def voi_run_report_inputs(
    report: VOIRunReport,
) -> list[InputRef]:
    """Build manifest lineage inputs for a persisted VOI run report."""

    inputs: list[InputRef] = []
    seen: set[tuple[str, str]] = set()

    def add(ref: ArtifactRef, role: str, *, selected: bool = False) -> None:
        key = (str(ref.artifact_id), role)
        if key in seen:
            return
        seen.add(key)
        inputs.append(
            input_ref_from_artifact_ref(ref, role=role)
            if selected
            else InputRef(artifact_id=ref.artifact_id, role=role)
        )

    if report.shadow_baseline_ref is not None:
        add(report.shadow_baseline_ref, "shadow_baseline")
    for decision_index, decision in enumerate(report.decisions):
        for ref_index, ref in enumerate(decision.input_refs):
            add(
                ref,
                f"voi_decision[{decision_index}].input[{ref_index}]",
                selected=decision.decision_type is VOIDecisionType.MEASUREMENT,
            )
    return inputs


def persist_voi_run_report(
    store: Any,
    report: VOIRunReport,
    *,
    inputs: list[InputRef] | None = None,
) -> ArtifactRef:
    """Persist a VOIRunReport as a first-class Scientist CAS artifact."""

    selected_write = (
        {"return_selected_profile": True}
        if any(row.decision_type is VOIDecisionType.MEASUREMENT for row in report.decisions)
        else {}
    )
    return store.put_json(
        report,
        PutOptions(
            kind=VOI_RUN_REPORT_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name=VOI_RUN_REPORT_SCHEMA_NAME,
                version=VOI_RUN_REPORT_SCHEMA_VERSION,
            ),
            inputs=list(inputs) if inputs is not None else voi_run_report_inputs(report),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        **selected_write,
    )


def load_voi_run_report(store: Any, ref: ArtifactRef) -> VOIRunReport:
    """Load a persisted VOI run report from CAS."""
    from polisyos.core.artifacts import load_core_json_artifact

    payload = load_core_json_artifact(store, ref)
    return VOIRunReport.model_validate(payload)


__all__ = [
    "ComputeEconomicsDecision",
    "ParetoSnapshot",
    "PredictiveVOIScheduler",
    "PromotionObservation",
    "SchedulingDecision",
    "SimpleVOIScheduler",
    "VOI_RUN_REPORT_KIND",
    "VOI_RUN_REPORT_SCHEMA_NAME",
    "VOI_RUN_REPORT_SCHEMA_VERSION",
    "VOIDecisionRecord",
    "VOIDecisionType",
    "VOIModelSnapshot",
    "VOIModelStatus",
    "VOIObservation",
    "VOIRunReport",
    "VOITrainingConfig",
    "build_adversarial_challenge_voi_decision",
    "build_stop_search_voi_decision",
    "build_voi_run_report",
    "load_voi_run_report",
    "persist_voi_run_report",
    "scheduling_decision_to_voi_record",
    "voi_run_report_inputs",
]
