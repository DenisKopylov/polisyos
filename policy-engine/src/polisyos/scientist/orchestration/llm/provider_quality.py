"""Provider/model quality ledger for deterministic and quarantined LLM lanes."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from polisyos.core.llm import LLMProducerEvent, LLMProducerOperationBinding

    from .dispatch_budget import GatewayRouteBudget


PROFILE_QUALITY_PACK_VERSION = "policyos.provider_profile_quality_pack.v1"
PROFILE_QUALITY_RUBRIC_VERSION = "policyos.provider_profile_quality_rubric.v1"
PROFILE_QUALITY_TRIAL_VERSION = "policyos.provider_profile_quality_trial.v2"
PROFILE_QUALITY_REPORT_VERSION = "policyos.provider_profile_quality_report.v2"
PROFILE_SELECTION_RULE_VERSION = "policyos.provider_profile_selection_rule.v1"
PROFILE_SELECTION_DECISION_VERSION = "policyos.provider_profile_selection_decision.v1"
_CHECK = Literal["pass", "fail", "not_established"]
_PRODUCER_COST_ORIGIN = Literal["reported", "estimated", "reuse", "unknown"]
_SELECTION_CAPABILITY = Literal["chat", "json", "json_schema", "tool_calling", "response_healing"]
_PREDICATE_PROVENANCE = Literal[
    "recomputed",
    "independently_reconciled",
    "consumer_asserted",
    "institutionally_supplied",
    "not_established",
]

SCHEMA_VERSION = "policyos.provider_model_quality_ledger.v1"
CONTROLLED_GROUNDING_TASK_SCHEMA_VERSION = "policyos.provider_controlled_grounding_task.v1"
CONTROLLED_GROUNDING_COMPARISON_SCHEMA_VERSION = (
    "policyos.provider_controlled_grounding_comparison.v1"
)
CONTROLLED_GROUNDING_TASK_ID = "provider_controlled_grounding_task_v1"
DEFAULT_CONTROLLED_GROUNDING_SCENARIO_PACK_ID = "provider_controlled_grounding_pack_v1"
DEFAULT_CONTROLLED_GROUNDING_DATA_REF = "sha256:" + "d" * 64
DEFAULT_CONTROLLED_GROUNDING_NORM_REF = "sha256:" + "e" * 64
DEFAULT_CONTROLLED_GROUNDING_METHOD_REF = "sha256:" + "f" * 64
DEFAULT_CONTROLLED_GROUNDING_CLAIM_REF = "sha256:" + "c" * 64
MIN_CONTROLLED_GROUNDING_SAMPLES_PER_MODEL = 3
MAX_RETAINED_EVIDENCE_SAMPLES = 3
SECRET_KEY_RE = re.compile(
    r"(authorization|api[_-]?key|token|secret|password|credential)",
    re.IGNORECASE,
)
HIDDEN_ANSWER_KEYS = {
    "answer_key",
    "hidden_answer",
    "rubric_secret",
    "sentinel_string",
    "sentinel_strings",
}
_CONTROLLED_GROUNDING_REF_KEYS = ("data_ref", "norm_ref", "method_ref", "claim_ref")
_LANE_KIND_ORDER = {
    "simulated": 0,
    "quarantined_live": 1,
}


class ProviderModelQualityThresholds(BaseModel):
    """Review thresholds for per-provider/model quality drift."""

    model_config = ConfigDict(extra="forbid")

    review_schema_failure_rate: float = Field(default=0.05, ge=0.0, le=1.0)
    demote_schema_failure_rate: float = Field(default=0.15, ge=0.0, le=1.0)
    review_grounding_failure_rate: float = Field(default=0.05, ge=0.0, le=1.0)
    demote_grounding_failure_rate: float = Field(default=0.15, ge=0.0, le=1.0)
    review_citation_faithfulness_failure_rate: float = Field(default=0.05, ge=0.0, le=1.0)
    demote_citation_faithfulness_failure_rate: float = Field(default=0.15, ge=0.0, le=1.0)
    review_disagreement_rate: float = Field(default=0.20, ge=0.0, le=1.0)
    demote_disagreement_rate: float = Field(default=0.40, ge=0.0, le=1.0)
    review_provider_error_rate: float = Field(default=0.01, ge=0.0, le=1.0)
    block_provider_error_rate: float = Field(default=0.20, ge=0.0, le=1.0)
    review_context_pressure: float = Field(default=0.90, ge=0.0, le=1.0)
    block_context_pressure: float = Field(default=0.98, ge=0.0, le=1.0)
    review_selected_variant_quality: float = Field(default=0.75, ge=0.0, le=1.0)
    demote_selected_variant_quality: float = Field(default=0.60, ge=0.0, le=1.0)


class ProviderModelQualityObservation(BaseModel):
    """One lane-level provider/model quality observation."""

    model_config = ConfigDict(extra="forbid")

    observation_id: str | None = None
    lane_id: str
    lane_kind: str = "simulated"
    provider: str
    model_id: str
    model_fingerprint: str
    scenario_pack_id: str
    scenario_id: str | None = None
    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    schema_valid: bool = True
    healing_count: int = Field(default=0, ge=0)
    json_valid: bool = True
    tool_call_valid: bool = True
    grounding_valid: bool = True
    citation_faithfulness_valid: bool = True
    disagreement_detected: bool = False
    latency_ms: float | None = Field(default=None, ge=0.0)
    cost_usd: float | None = Field(default=None, ge=0.0)
    context_pressure: float | None = Field(default=None, ge=0.0, le=1.0)
    provider_error_code: str | None = None
    refusal_detected: bool = False
    degradation_behavior: str | None = None
    request_fingerprint: str | None = None
    selected_variant_quality: float | None = Field(default=None, ge=0.0, le=1.0)
    quarantined: bool = False
    system_confounded: bool = False
    confounding_signal: str | None = None
    upstream_spine_blocker_refs: list[str] = Field(default_factory=list)
    raw_evidence: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_text_fields(self) -> ProviderModelQualityObservation:
        self.lane_kind = _clean_text(self.lane_kind, fallback="simulated")
        self.provider = _clean_text(self.provider, fallback="unknown_provider")
        self.model_id = _clean_text(self.model_id, fallback="unknown_model")
        self.model_fingerprint = _clean_text(
            self.model_fingerprint,
            fallback="unknown_fingerprint",
        )
        self.scenario_pack_id = _clean_text(
            self.scenario_pack_id,
            fallback="unknown_scenario_pack",
        )
        if self.provider_error_code is not None:
            self.provider_error_code = _clean_text(
                self.provider_error_code,
                fallback="provider_error",
            )
        if self.degradation_behavior is not None:
            self.degradation_behavior = _clean_text(
                self.degradation_behavior,
                fallback="degraded",
            )
        if self.request_fingerprint is not None:
            self.request_fingerprint = _clean_text(
                self.request_fingerprint,
                fallback="unknown_request_fingerprint",
            )
        if self.confounding_signal is not None:
            self.confounding_signal = _clean_text(
                self.confounding_signal,
                fallback="system_confounded",
            )
        self.upstream_spine_blocker_refs = [
            ref
            for ref in (_clean_text(item, fallback="") for item in self.upstream_spine_blocker_refs)
            if ref
        ]
        return self


class ProviderModelQualityMetrics(BaseModel):
    """Aggregated metrics for one provider/model/fingerprint key."""

    model_config = ConfigDict(extra="forbid")

    sample_count: int = 0
    decision_sample_count: int = 0
    simulated_sample_count: int = 0
    quarantined_live_sample_count: int = 0
    system_confounded_sample_count: int = 0
    schema_failure_rate: float = 0.0
    healing_count: int = 0
    healing_count_avg: float = 0.0
    json_validity_rate: float = 1.0
    tool_call_validity_rate: float = 1.0
    grounding_failure_rate: float = 0.0
    citation_faithfulness_failure_rate: float = 0.0
    disagreement_rate: float = 0.0
    latency_ms_avg: float | None = None
    latency_ms_p50: float | None = None
    latency_ms_p95: float | None = None
    cost_usd_total: float = 0.0
    cost_usd_avg: float | None = None
    context_pressure_avg: float | None = None
    context_pressure_max: float | None = None
    provider_error_rate: float = 0.0
    refusal_rate: float = 0.0
    degradation_rate: float = 0.0
    selected_variant_quality_avg: float | None = None
    selected_variant_quality_min: float | None = None


class ProviderModelQualityEntry(BaseModel):
    """A sanitized ledger row keyed by provider/model/fingerprint."""

    model_config = ConfigDict(extra="forbid")

    evidence_key: str
    provider: str
    model_id: str
    model_fingerprint: str
    scenario_pack_ids: list[str]
    evidence_lane_kinds: list[str]
    first_observed_at: datetime
    last_observed_at: datetime
    metrics: ProviderModelQualityMetrics
    drift_action: str = "approve"
    drift_reasons: list[str] = Field(default_factory=list)
    request_fingerprints: list[str] = Field(default_factory=list)
    sanitized_evidence_samples: list[dict[str, Any]] = Field(default_factory=list)


class DefaultProductionModelChoice(BaseModel):
    """One default production model choice that must have fresh evidence."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model_id: str
    model_fingerprint: str
    usage: str


class DefaultModelQualityReview(BaseModel):
    """Review outcome for one default production model choice."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model_id: str
    model_fingerprint: str
    usage: str
    evidence_key: str
    action: str
    reasons: list[str] = Field(default_factory=list)
    last_observed_at: datetime | None = None


class ProviderModelQualityLedger(BaseModel):
    """Provider/model quality drift ledger suitable for canary evidence bundles."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = SCHEMA_VERSION
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    provider_model_quality_ledger_ref: str | None = None
    entries: list[ProviderModelQualityEntry] = Field(default_factory=list)
    default_model_reviews: list[DefaultModelQualityReview] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)

    @property
    def entries_by_key(self) -> dict[str, ProviderModelQualityEntry]:
        return {entry.evidence_key: entry for entry in self.entries}


class ProviderModelComparisonRow(BaseModel):
    """A sanitized model-comparison row for one scenario pack."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model_id: str
    model_fingerprint: str
    evidence_key: str
    sample_count: int
    selected_variant_quality_avg: float | None
    schema_failure_rate: float
    grounding_failure_rate: float
    citation_faithfulness_failure_rate: float
    disagreement_rate: float
    refusal_rate: float = 0.0
    degradation_rate: float = 0.0
    latency_ms_avg: float | None
    cost_usd_avg: float | None
    request_fingerprints: list[str] = Field(default_factory=list)
    drift_action: str


class ProviderModelComparison(BaseModel):
    """Scenario-pack scoped comparison that excludes hidden answers."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "policyos.provider_model_quality_comparison.v1"
    scenario_pack_id: str
    generated_at: datetime
    rankings: list[ProviderModelComparisonRow]


class ControlledGroundingTask(BaseModel):
    """Frozen tiny evidence-bound task for provider/model quality decisions."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = CONTROLLED_GROUNDING_TASK_SCHEMA_VERSION
    task_id: str = CONTROLLED_GROUNDING_TASK_ID
    scenario_pack_id: str = DEFAULT_CONTROLLED_GROUNDING_SCENARIO_PACK_ID
    data_ref: str = DEFAULT_CONTROLLED_GROUNDING_DATA_REF
    norm_ref: str = DEFAULT_CONTROLLED_GROUNDING_NORM_REF
    method_ref: str = DEFAULT_CONTROLLED_GROUNDING_METHOD_REF
    claim_ref: str = DEFAULT_CONTROLLED_GROUNDING_CLAIM_REF
    expected_response_schema: dict[str, str] = Field(
        default_factory=lambda: dict.fromkeys(_CONTROLLED_GROUNDING_REF_KEYS, "sha256")
    )

    @property
    def required_evidence_refs(self) -> dict[str, str]:
        return {
            "data_ref": self.data_ref,
            "norm_ref": self.norm_ref,
            "method_ref": self.method_ref,
            "claim_ref": self.claim_ref,
        }


class ControlledProviderModelComparisonRow(BaseModel):
    """Controlled grounding metrics for one candidate provider/model."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model_id: str
    model_fingerprint: str
    evidence_key: str
    sample_count: int
    schema_failure_rate: float
    grounding_failure_rate: float
    refusal_rate: float
    degradation_rate: float
    latency_ms_avg: float | None
    latency_ms_p95: float | None
    cost_usd_total: float
    cost_usd_avg: float | None
    selected_variant_quality_avg: float | None
    request_fingerprints: list[str] = Field(default_factory=list)
    drift_action: str
    drift_reasons: list[str] = Field(default_factory=list)


class ControlledProviderModelComparison(BaseModel):
    """Controlled provider/model comparison over frozen evidence refs."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = CONTROLLED_GROUNDING_COMPARISON_SCHEMA_VERSION
    generated_at: datetime
    controlled_task: ControlledGroundingTask
    min_samples_per_model: int
    rows: list[ControlledProviderModelComparisonRow]
    default_model_gate: dict[str, Any]
    summary: dict[str, Any]


class ProviderQualityProbeCase(BaseModel):
    """Public synthetic input and exact source scope for one blinded probe."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    case_id: Literal["positive", "neutral", "negative"]
    input_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_refs: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _refs_are_unique(self) -> ProviderQualityProbeCase:
        if len(set(self.source_refs)) != len(self.source_refs) or any(
            re.fullmatch(r"sha256:[0-9a-f]{64}", item) is None for item in self.source_refs
        ):
            raise ValueError("provider_quality_probe_source_refs_invalid")
        return self


class ProviderQualityProbePack(BaseModel):
    """Versioned denominator for a three-case profile quality replay."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.provider_profile_quality_pack.v1"] = (
        PROFILE_QUALITY_PACK_VERSION
    )
    pack_id: str = Field(min_length=1)
    cases: tuple[ProviderQualityProbeCase, ...] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def _has_complete_denominator(self) -> ProviderQualityProbePack:
        if {case.case_id for case in self.cases} != {"positive", "neutral", "negative"}:
            raise ValueError("provider_quality_probe_pack_incomplete")
        if len({case.case_id for case in self.cases}) != 3:
            raise ValueError("provider_quality_probe_pack_duplicate_case")
        return self


class ProviderQualityRubric(BaseModel):
    """Versioned answer key, held apart from requests sent to candidate profiles."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.provider_profile_quality_rubric.v1"] = (
        PROFILE_QUALITY_RUBRIC_VERSION
    )
    rubric_id: str = Field(min_length=1)
    expected_assessments: dict[
        Literal["positive", "neutral", "negative"], Literal["supported", "limited", "blocked"]
    ]
    max_cost_usd: Decimal = Field(gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _has_case_for_each_assessment(self) -> ProviderQualityRubric:
        if set(self.expected_assessments) != {"positive", "neutral", "negative"} or set(
            self.expected_assessments.values()
        ) != {"supported", "limited", "blocked"}:
            raise ValueError("provider_quality_rubric_incomplete")
        return self


class ProviderQualityProbeTrial(BaseModel):
    """Minimized result with the operation and physical response bound to its profile."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.provider_profile_quality_trial.v2"] = (
        PROFILE_QUALITY_TRIAL_VERSION
    )
    trial_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    blind_profile_code: str = Field(pattern=r"^blind-[a-f0-9]{20}$")
    pack_id: str = Field(min_length=1)
    pack_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    rubric_id: str = Field(min_length=1)
    rubric_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    case_id: Literal["positive", "neutral", "negative"]
    profile_id: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    profile_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    endpoint_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    operation_id: str = Field(min_length=1)
    operation_binding_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    input_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    operation_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    input_refs: tuple[str, ...] = Field(min_length=1)
    result_schema_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    consumer_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    permission_ref: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    producer_event_id: str | None = None
    producer_event_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    producer_response_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    producer_cost_origin: _PRODUCER_COST_ORIGIN | None = None
    producer_cost_usd: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    response_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    physical_attempt_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    physical_payload_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    transport: _CHECK
    response_binding: _CHECK
    structure: _CHECK
    operation_binding: _CHECK
    source_binding: _CHECK
    semantic: _CHECK
    price: _CHECK
    price_evidence_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    cost_usd: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    latency_ms: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def _require_deciding_provenance(self) -> ProviderQualityProbeTrial:
        physical = (
            self.producer_event_id,
            self.producer_event_sha256,
            self.producer_response_sha256,
            self.physical_attempt_id,
            self.physical_payload_sha256,
        )
        if self.transport == "pass" and any(value is None for value in physical):
            raise ValueError("provider_quality_transport_without_producer_event")
        if (self.physical_attempt_id is None) != (self.physical_payload_sha256 is None):
            raise ValueError("provider_quality_partial_physical_identity")
        if self.producer_cost_origin is None and self.producer_cost_usd is not None:
            raise ValueError("provider_quality_cost_without_origin")
        if self.producer_cost_origin == "unknown" and self.producer_cost_usd is not None:
            raise ValueError("provider_quality_unknown_cost_has_amount")
        if any(re.fullmatch(r"sha256:[0-9a-f]{64}", ref) is None for ref in self.input_refs):
            raise ValueError("provider_quality_input_refs_invalid")
        if self.operation_binding == "pass" and self.transport != "pass":
            raise ValueError("provider_quality_binding_without_transport")
        if self.structure == "pass" and self.transport != "pass":
            raise ValueError("provider_quality_schema_without_transport")
        if self.source_binding == "pass" and self.operation_binding != "pass":
            raise ValueError("provider_quality_source_without_operation")
        if self.source_binding == "pass" and self.response_binding != "pass":
            raise ValueError("provider_quality_source_without_response_binding")
        if self.semantic == "pass" and (
            self.structure != "pass"
            or self.response_binding != "pass"
            or self.source_binding != "pass"
        ):
            raise ValueError("provider_quality_semantics_without_structure_and_source")
        if self.response_binding == "pass" and (
            self.response_sha256 is None
            or self.producer_response_sha256 is None
            or self.response_sha256 != self.producer_response_sha256
        ):
            raise ValueError("provider_quality_response_binding_without_matching_digest")
        if self.price == "pass" and (self.cost_usd is None or self.price_evidence_ref is None):
            raise ValueError("provider_quality_price_without_receipt")
        if self.price == "not_established" and (
            self.cost_usd is not None or self.price_evidence_ref is not None
        ):
            raise ValueError("provider_quality_unestablished_price_has_value")
        return self


class BlindedProviderQualityAssignment(BaseModel):
    """One counterbalanced profile/case slot without revealing the profile ID."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    sequence: int = Field(ge=0, strict=True)
    run_id: str = Field(min_length=1)
    operation_id: str = Field(min_length=1)
    blind_profile_code: str = Field(pattern=r"^blind-[a-f0-9]{20}$")
    case_id: Literal["positive", "neutral", "negative"]
    pack_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class ProviderQualityComparisonRow(BaseModel):
    """One blinded slot, including absent trials as explicit unknowns."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    sequence: int
    operation_id: str
    input_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    pack_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    blind_profile_code: str
    case_id: Literal["positive", "neutral", "negative"]
    run_id: str | None = None
    trial_id: str | None = None
    operation_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    input_refs: tuple[str, ...] = ()
    result_schema_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    consumer_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    permission_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    operation_binding_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    producer_event_id: str | None = None
    producer_event_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    producer_response_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    producer_cost_origin: _PRODUCER_COST_ORIGIN | None = None
    producer_cost_usd: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    physical_attempt_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    physical_payload_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    response_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    transport: _CHECK = "not_established"
    response_binding: _CHECK = "not_established"
    structure: _CHECK = "not_established"
    operation_binding: _CHECK = "not_established"
    source_binding: _CHECK = "not_established"
    semantic: _CHECK = "not_established"
    price: _CHECK = "not_established"
    price_evidence_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    cost_usd: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    latency_ms: int | None = None


class ProviderQualityComparisonReport(BaseModel):
    """Blinded comparison rows; this report cannot promote a profile."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.provider_profile_quality_report.v2"] = (
        PROFILE_QUALITY_REPORT_VERSION
    )
    run_id: str
    pack_id: str
    pack_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    rubric_id: str
    rubric_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    status: Literal["complete", "not_established"]
    rows: tuple[ProviderQualityComparisonRow, ...]
    authority_effect: Literal["none"] = "none"


class ProviderProfileSelectionRule(BaseModel):
    """Frozen, bounded values for a non-authoritative profile recommendation."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.provider_profile_selection_rule.v1"] = (
        PROFILE_SELECTION_RULE_VERSION
    )
    rule_version: str = Field(min_length=1)
    purpose: str = Field(min_length=1)
    required_capabilities: tuple[_SELECTION_CAPABILITY, ...] = ()
    scenario_pack_id: str = Field(min_length=1)
    scenario_pack_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    rubric_id: str = Field(min_length=1)
    rubric_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    minimum_sample_count: int = Field(ge=1, strict=True)
    minimum_quality_score: Decimal = Field(gt=0, le=1, allow_inf_nan=False)
    max_cost_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    value_priority: Literal["quality_first", "cost_first"] | None = None
    value_choice_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    value_choice_provenance: _PREDICATE_PROVENANCE | None = None

    @model_validator(mode="after")
    def _value_choice_is_bound(self) -> ProviderProfileSelectionRule:
        if (self.value_priority is None) != (self.value_choice_ref is None):
            raise ValueError("provider_profile_value_choice_requires_reference")
        if self.value_priority is None and self.value_choice_provenance is not None:
            raise ValueError("provider_profile_value_provenance_without_choice")
        if self.value_priority is not None and self.value_choice_provenance not in {
            "recomputed",
            "independently_reconciled",
        }:
            raise ValueError("provider_profile_value_choice_not_reconciled")
        if len(set(self.required_capabilities)) != len(self.required_capabilities):
            raise ValueError("provider_profile_required_capabilities_duplicate")
        return self


class ProviderProfileSelectionGateEvidence(BaseModel):
    """Resolved upstream admission facts pinned to one exact profile endpoint."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    profile_id: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    profile_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    endpoint_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    purpose: str = Field(min_length=1)
    verified_capabilities: tuple[_SELECTION_CAPABILITY, ...] = ()
    capability_status: _CHECK = "not_established"
    capability_provenance: _PREDICATE_PROVENANCE = "not_established"
    capability_evidence_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    grant_status: _CHECK = "not_established"
    grant_provenance: _PREDICATE_PROVENANCE = "not_established"
    grant_purpose: str | None = None
    grant_evidence_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    budget_status: _CHECK = "not_established"
    budget_provenance: _PREDICATE_PROVENANCE = "not_established"
    available_budget_usd: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    budget_evidence_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _successful_gate_has_evidence(self) -> ProviderProfileSelectionGateEvidence:
        if self.capability_status == "pass" and self.capability_evidence_ref is None:
            raise ValueError("provider_profile_capability_without_evidence")
        if self.grant_status == "pass" and (
            self.grant_evidence_ref is None or not self.grant_purpose
        ):
            raise ValueError("provider_profile_grant_without_evidence")
        if self.budget_status == "pass" and (
            self.budget_evidence_ref is None or self.available_budget_usd is None
        ):
            raise ValueError("provider_profile_budget_without_evidence")
        if len(set(self.verified_capabilities)) != len(self.verified_capabilities):
            raise ValueError("provider_profile_capability_duplicate")
        return self


class ProviderProfileSelectionRow(BaseModel):
    """One pinned profile's gates and comparable evidence, including unknowns."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    profile_id: str
    provider: str
    model_id: str
    profile_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    endpoint_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    purpose: str
    capability_evidence_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    grant_evidence_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    budget_evidence_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    input_sha256s: tuple[str, ...] = ()
    input_refs: tuple[str, ...] = ()
    purpose_status: _CHECK
    capability_status: _CHECK
    capability_provenance: _PREDICATE_PROVENANCE
    grant_status: _CHECK
    grant_provenance: _PREDICATE_PROVENANCE
    budget_status: _CHECK
    budget_provenance: _PREDICATE_PROVENANCE
    gate_status: _CHECK
    quality_status: _CHECK
    price_status: _CHECK
    complete_sample_count: int = Field(ge=0, strict=True)
    incomplete_run_count: int = Field(ge=0, strict=True)
    quality_score: Decimal | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    latency_ms_avg: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    receipt_verified_cost_usd_per_run: Decimal | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )
    receipt_verified_max_cost_usd_per_run: Decimal | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )
    reported_cost_usd_per_run: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    estimated_cost_usd_per_run: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    reuse_sample_count: int = Field(default=0, ge=0, strict=True)
    unknown_cost_sample_count: int = Field(default=0, ge=0, strict=True)
    price_evidence_refs: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()


class ProviderProfileSelectionDecision(BaseModel):
    """Advisory candidate output that cannot authorize routing or spending."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.provider_profile_selection_decision.v1"] = (
        PROFILE_SELECTION_DECISION_VERSION
    )
    rule_version: str
    purpose: str
    scenario_pack_id: str
    scenario_pack_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    rubric_id: str
    rubric_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    status: Literal["candidate", "limited", "not_established"]
    composition_status: Literal["complete", "partial", "contested"]
    minimum_sample_count: int = Field(ge=1, strict=True)
    minimum_quality_score: Decimal = Field(gt=0, le=1, allow_inf_nan=False)
    max_cost_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    value_priority: Literal["quality_first", "cost_first"] | None = None
    value_choice_ref: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    value_choice_provenance: _PREDICATE_PROVENANCE | None = None
    recommended_candidate_profile_id: str | None = None
    rows: tuple[ProviderProfileSelectionRow, ...]
    next_action: str
    authority_effect: Literal["none"] = "none"

    @model_validator(mode="after")
    def _candidate_is_not_authority(self) -> ProviderProfileSelectionDecision:
        if (self.status == "candidate") != (self.recommended_candidate_profile_id is not None):
            raise ValueError("provider_profile_candidate_status_mismatch")
        if self.composition_status == "partial" and self.status == "candidate":
            raise ValueError("provider_profile_partial_result_cannot_recommend")
        if self.composition_status == "contested" and self.status != "limited":
            raise ValueError("provider_profile_contested_result_must_be_limited")
        return self


def plan_blinded_provider_quality_trials(
    *,
    pack: ProviderQualityProbePack,
    profiles: Iterable[tuple[str, str]],
    run_id: str,
    blinding_salt: str,
) -> tuple[tuple[BlindedProviderQualityAssignment, ...], dict[str, tuple[str, str]]]:
    """Create a counterbalanced schedule and a separate unblinding key.

    The caller stores the schedule with assessment results and retains the
    returned map separately until the results have been scored. Profiles
    contains only enabled profiles that the caller has already authorized.
    """
    if not run_id.strip() or len(blinding_salt) < 32:
        raise ValueError("provider_quality_blinding_context_invalid")
    profile_rows = list(profiles)
    if not profile_rows:
        raise ValueError("provider_quality_profiles_missing")
    if len({profile_id for profile_id, _ in profile_rows}) != len(profile_rows):
        raise ValueError("provider_quality_duplicate_profile")
    if any(
        not profile_id.strip() or re.fullmatch(r"sha256:[0-9a-f]{64}", fingerprint) is None
        for profile_id, fingerprint in profile_rows
    ):
        raise ValueError("provider_quality_profile_identity_invalid")
    profile_rows.sort(
        key=lambda row: hashlib.sha256(
            f"{blinding_salt}\x00order\x00{row[0]}\x00{row[1]}".encode()
        ).digest()
    )
    profile_map = {
        "blind-"
        + hashlib.sha256(
            f"{run_id}\x00{blinding_salt}\x00label\x00{profile_id}\x00{fingerprint}".encode()
        ).hexdigest()[:20]: (profile_id, fingerprint)
        for profile_id, fingerprint in profile_rows
    }
    if len(profile_map) != len(profile_rows):
        raise ValueError("provider_quality_blind_code_collision")
    codes = list(profile_map)
    pack_sha256 = _provider_quality_pack_sha256(pack)
    assignments: list[BlindedProviderQualityAssignment] = []
    sequence = 0
    for case_index, case in enumerate(pack.cases):
        case_codes = (
            codes[case_index % len(codes) :] + codes[: case_index % len(codes)] if codes else []
        )
        for blind_code in case_codes:
            assignments.append(
                BlindedProviderQualityAssignment(
                    sequence=sequence,
                    run_id=run_id,
                    operation_id=f"{run_id}:quality:{blind_code}:{case.case_id}",
                    blind_profile_code=blind_code,
                    case_id=case.case_id,
                    pack_sha256=pack_sha256,
                )
            )
            sequence += 1
    return tuple(assignments), profile_map


def evaluate_provider_quality_probe(
    *,
    pack: ProviderQualityProbePack,
    rubric: ProviderQualityRubric,
    run_id: str,
    case_id: Literal["positive", "neutral", "negative"],
    blind_profile_code: str,
    binding: LLMProducerOperationBinding,
    producer_event: LLMProducerEvent | None,
    expected_profile: tuple[str, str],
    expected_endpoint_fingerprint: str,
    expected_operation_id: str,
    http_status: int | None,
    response_body: bytes | None,
    resolved_source_artifacts: Mapping[str, bytes],
    latency_ms: int | None,
    route_budget: GatewayRouteBudget | None = None,
) -> ProviderQualityProbeTrial:
    """Score a result along independent structure, grounding and cost axes.

    The scorer receives only a reduced response view. The answer key lives in
    the separate rubric and must not be included in a completion input. Cost
    is measured only when supplied by a caller after receipt readback.
    """
    from polisyos.core.llm import (
        LLMSettlementIntegrityError,
        producer_operation_binding_digest,
        verify_producer_operation_binding,
    )

    case_by_id = {case.case_id: case for case in pack.cases}
    case = case_by_id.get(case_id)
    if case is None:
        raise ValueError("provider_quality_case_missing")
    if not run_id.strip() or not blind_profile_code.strip():
        raise ValueError("provider_quality_run_identity_missing")
    if not binding.profile_id.strip() or not binding.operation_id.strip():
        raise ValueError("provider_quality_operation_identity_missing")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", expected_endpoint_fingerprint) is None:
        raise ValueError("provider_quality_endpoint_identity_invalid")
    if (
        not expected_operation_id.strip()
        or binding.operation_id != expected_operation_id
        or expected_operation_id != f"{run_id}:quality:{blind_profile_code}:{case_id}"
        or (binding.profile_id, binding.profile_fingerprint) != expected_profile
    ):
        raise ValueError("provider_quality_selected_operation_mismatch")

    binding_status: _CHECK = "not_established"
    event_id = None
    event_payload_digest = None
    producer_response_digest = None
    attempt_id = None
    physical_payload = None
    if producer_event is not None:
        event_id = producer_event.event_id
        event_payload_digest = producer_event.payload_digest
        producer_response_digest = producer_event.response_digest
        attempt_id = producer_event.physical_attempt_id
        physical_payload = producer_event.physical_payload_sha256
        try:
            verify_producer_operation_binding(producer_event, binding)
            binding_status = (
                "pass"
                if binding.input_sha256 == case.input_sha256
                and binding.endpoint_fingerprint == expected_endpoint_fingerprint
                and physical_payload is not None
                and binding.input_sha256 == f"sha256:{physical_payload}"
                else "fail"
            )
        except (LLMSettlementIntegrityError, TypeError, ValueError):
            binding_status = "fail"
    elif binding.input_sha256 != case.input_sha256:
        binding_status = "fail"

    transport: _CHECK = (
        "pass"
        if isinstance(http_status, int) and 200 <= http_status < 300 and producer_event is not None
        else (
            "fail"
            if isinstance(http_status, int) and not 200 <= http_status < 300
            else "not_established"
        )
    )
    scored_response_digest = (
        hashlib.sha256(response_body).hexdigest() if isinstance(response_body, bytes) else None
    )
    response_binding: _CHECK = "not_established"
    if producer_event is not None and scored_response_digest is not None:
        response_binding = "pass" if scored_response_digest == producer_response_digest else "fail"
    elif producer_event is None and response_body is not None:
        response_binding = "fail"
    decoded: object = None
    if response_body is not None:
        try:
            decoded = json.loads(response_body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            decoded = None
    expected_shape = {"assessment", "source_refs"}
    schema: _CHECK = "not_established"
    actual_assessment: str | None = None
    actual_refs: tuple[str, ...] = ()
    if transport == "pass":
        schema = "fail"
        if isinstance(decoded, dict) and set(decoded) == expected_shape:
            assessment = decoded.get("assessment")
            refs = decoded.get("source_refs")
            if (
                isinstance(assessment, str)
                and assessment in {"supported", "limited", "blocked"}
                and isinstance(refs, list)
                and all(isinstance(ref, str) for ref in refs)
            ):
                schema = "pass"
                actual_assessment = assessment
                actual_refs = tuple(refs)

    expected_refs = tuple(case.source_refs)
    operation_refs = tuple(str(ref.artifact_id) for ref in binding.input_refs)
    resolved_refs = tuple(resolved_source_artifacts)
    resolved_content_valid = all(
        isinstance(content, bytes) and reference == f"sha256:{hashlib.sha256(content).hexdigest()}"
        for reference, content in resolved_source_artifacts.items()
    )
    source_binding: _CHECK = "not_established"
    semantic: _CHECK = "not_established"
    if schema == "pass" and binding_status == "pass" and response_binding == "pass":
        source_binding = (
            "pass"
            if operation_refs == expected_refs
            and resolved_refs == expected_refs
            and resolved_content_valid
            and actual_refs == expected_refs
            else "fail"
        )
        if source_binding == "pass":
            semantic = (
                "pass" if actual_assessment == rubric.expected_assessments[case_id] else "fail"
            )
    elif binding_status == "fail" or response_binding == "fail":
        source_binding = "fail"

    price: _CHECK = "not_established"
    price_ref: str | None = None
    measured_cost: Decimal | None = None
    if route_budget is not None:
        if producer_event is None or attempt_id is None or physical_payload is None:
            price = "fail"
        else:
            try:
                admitted = route_budget.read_admitted(attempt_id, physical_payload)
                if admitted.status == "settled":
                    receipt = route_budget.read_settled(attempt_id)
                    stored = route_budget.ledger.resolve_compute(f"gateway:{attempt_id}")
                    if (
                        stored is None
                        or stored.selected_receipt_ref is None
                        or stored.actual_amount is None
                        or receipt.receipt.attempt_id != attempt_id
                        or receipt.receipt.payload_sha256 != physical_payload
                    ):
                        price = "fail"
                    else:
                        measured_cost = stored.actual_amount
                        price_ref = str(stored.selected_receipt_ref.artifact_id)
                        price = "pass" if measured_cost <= rubric.max_cost_usd else "fail"
            except (OSError, RuntimeError, ValueError):
                price = "fail"

    trial_seed = "|".join(
        (
            run_id,
            pack.pack_id,
            rubric.rubric_id,
            blind_profile_code,
            case_id,
            binding.operation_id,
            event_id or "unrun",
        )
    )
    return ProviderQualityProbeTrial(
        trial_id="provider-quality:" + hashlib.sha256(trial_seed.encode()).hexdigest(),
        run_id=run_id,
        blind_profile_code=blind_profile_code,
        pack_id=pack.pack_id,
        pack_sha256=_provider_quality_pack_sha256(pack),
        rubric_id=rubric.rubric_id,
        rubric_sha256=_provider_quality_rubric_sha256(rubric),
        case_id=case_id,
        profile_id=binding.profile_id,
        provider=producer_event.provider if producer_event is not None else "not_established",
        model_id=producer_event.model if producer_event is not None else "not_established",
        profile_fingerprint=binding.profile_fingerprint,
        endpoint_fingerprint=binding.endpoint_fingerprint,
        operation_id=binding.operation_id,
        operation_binding_sha256=producer_operation_binding_digest(binding),
        input_sha256=binding.input_sha256,
        operation_ref=str(binding.operation_ref.artifact_id),
        input_refs=tuple(str(ref.artifact_id) for ref in binding.input_refs),
        result_schema_ref=str(binding.result_schema_ref.artifact_id),
        consumer_ref=str(binding.consumer_ref.artifact_id),
        permission_ref=str(binding.permission_ref.artifact_id),
        producer_event_id=event_id,
        producer_event_sha256=event_payload_digest,
        producer_response_sha256=producer_response_digest,
        producer_cost_origin=(producer_event.cost_origin if producer_event is not None else None),
        producer_cost_usd=(producer_event.amount if producer_event is not None else None),
        response_sha256=scored_response_digest,
        physical_attempt_id=attempt_id,
        physical_payload_sha256=physical_payload,
        transport=transport,
        response_binding=response_binding,
        structure=schema,
        operation_binding=binding_status,
        source_binding=source_binding,
        semantic=semantic,
        price=price,
        price_evidence_ref=price_ref,
        cost_usd=measured_cost,
        latency_ms=latency_ms,
    )


def build_blinded_provider_quality_report(
    *,
    pack: ProviderQualityProbePack,
    rubric: ProviderQualityRubric,
    run_id: str,
    assignments: Iterable[BlindedProviderQualityAssignment],
    selected_profile_pins: Mapping[str, tuple[str, str]],
    trials: Iterable[ProviderQualityProbeTrial],
) -> ProviderQualityComparisonReport:
    """Project a pack-complete, pinned schedule while preserving absent trials."""
    schedule = tuple(assignments)
    parsed_trials = tuple(trials)
    physical_attempts_unique = _physical_attempt_ids_unique(parsed_trials)
    pack_sha256 = _provider_quality_pack_sha256(pack)
    rubric_sha256 = _provider_quality_rubric_sha256(rubric)
    profile_pins = dict(selected_profile_pins)
    if not profile_pins or any(
        re.fullmatch(r"blind-[a-f0-9]{20}", code) is None
        or not profile_id.strip()
        or re.fullmatch(r"sha256:[0-9a-f]{64}", fingerprint) is None
        for code, (profile_id, fingerprint) in profile_pins.items()
    ):
        raise ValueError("provider_quality_profile_pins_invalid")
    if len({profile_id for profile_id, _fingerprint in profile_pins.values()}) != len(profile_pins):
        raise ValueError("provider_quality_duplicate_profile_pin")
    expected_keys = {
        (blind_code, case.case_id) for blind_code in profile_pins for case in pack.cases
    }
    schedule_keys = {(slot.blind_profile_code, slot.case_id) for slot in schedule}
    sequences = [slot.sequence for slot in schedule]
    operation_ids = [slot.operation_id for slot in schedule]
    if len(schedule_keys) != len(schedule):
        raise ValueError("provider_quality_duplicate_assignment")
    if schedule_keys != expected_keys:
        raise ValueError("provider_quality_schedule_denominator_mismatch")
    if any(slot.run_id != run_id for slot in schedule):
        raise ValueError("provider_quality_report_run_mismatch")
    if sorted(sequences) != list(range(len(schedule))) or len(set(sequences)) != len(schedule):
        raise ValueError("provider_quality_schedule_sequence_invalid")
    if len(set(operation_ids)) != len(operation_ids):
        raise ValueError("provider_quality_duplicate_operation_id")
    if any(
        slot.pack_sha256 != pack_sha256
        or slot.operation_id != f"{run_id}:quality:{slot.blind_profile_code}:{slot.case_id}"
        for slot in schedule
    ):
        raise ValueError("provider_quality_schedule_binding_mismatch")

    ordered_schedule = sorted(schedule, key=lambda item: item.sequence)
    if ordered_schedule:
        profile_order = [
            slot.blind_profile_code
            for slot in ordered_schedule
            if slot.case_id == pack.cases[0].case_id
        ]
        if len(profile_order) != len(profile_pins) or set(profile_order) != set(profile_pins):
            raise ValueError("provider_quality_schedule_counterbalance_invalid")
        expected_schedule: list[tuple[str, str]] = []
        for case_index, case in enumerate(pack.cases):
            offset = case_index % len(profile_order)
            expected_order = profile_order[offset:] + profile_order[:offset]
            expected_schedule.extend((code, case.case_id) for code in expected_order)
        actual_schedule = [(slot.blind_profile_code, slot.case_id) for slot in ordered_schedule]
        if actual_schedule != expected_schedule:
            raise ValueError("provider_quality_schedule_counterbalance_invalid")

    trial_index: dict[tuple[str, str], ProviderQualityProbeTrial] = {}
    for trial in parsed_trials:
        key = (trial.blind_profile_code, trial.case_id)
        slot = next(
            (item for item in schedule if (item.blind_profile_code, item.case_id) == key), None
        )
        if key not in expected_keys or key in trial_index or slot is None:
            raise ValueError("provider_quality_trial_assignment_mismatch")
        if (
            trial.pack_id != pack.pack_id
            or trial.pack_sha256 != pack_sha256
            or trial.rubric_id != rubric.rubric_id
            or trial.rubric_sha256 != rubric_sha256
            or trial.run_id != run_id
            or trial.operation_id != slot.operation_id
            or (trial.profile_id, trial.profile_fingerprint)
            != profile_pins[slot.blind_profile_code]
        ):
            raise ValueError("provider_quality_trial_version_mismatch")
        trial_index[key] = trial
    rows: list[ProviderQualityComparisonRow] = []
    for slot in sorted(schedule, key=lambda item: item.sequence):
        trial = trial_index.get((slot.blind_profile_code, slot.case_id))
        if trial is None:
            case = next(item for item in pack.cases if item.case_id == slot.case_id)
            rows.append(
                ProviderQualityComparisonRow(
                    sequence=slot.sequence,
                    operation_id=slot.operation_id,
                    input_sha256=case.input_sha256,
                    pack_sha256=pack_sha256,
                    input_refs=case.source_refs,
                    blind_profile_code=slot.blind_profile_code,
                    case_id=slot.case_id,
                    run_id=run_id,
                )
            )
            continue
        rows.append(
            ProviderQualityComparisonRow(
                sequence=slot.sequence,
                operation_id=trial.operation_id,
                input_sha256=trial.input_sha256,
                pack_sha256=trial.pack_sha256,
                operation_ref=trial.operation_ref,
                input_refs=trial.input_refs,
                result_schema_ref=trial.result_schema_ref,
                consumer_ref=trial.consumer_ref,
                permission_ref=trial.permission_ref,
                blind_profile_code=slot.blind_profile_code,
                case_id=slot.case_id,
                run_id=trial.run_id,
                trial_id=trial.trial_id,
                operation_binding_sha256=trial.operation_binding_sha256,
                producer_event_id=trial.producer_event_id,
                producer_event_sha256=trial.producer_event_sha256,
                producer_response_sha256=trial.producer_response_sha256,
                producer_cost_origin=trial.producer_cost_origin,
                producer_cost_usd=trial.producer_cost_usd,
                physical_attempt_id=trial.physical_attempt_id,
                physical_payload_sha256=trial.physical_payload_sha256,
                response_sha256=trial.response_sha256,
                transport=trial.transport,
                response_binding=trial.response_binding,
                structure=trial.structure,
                operation_binding=trial.operation_binding,
                source_binding=trial.source_binding,
                semantic=trial.semantic,
                price=trial.price,
                price_evidence_ref=trial.price_evidence_ref,
                cost_usd=trial.cost_usd,
                latency_ms=trial.latency_ms,
            )
        )
    status: Literal["complete", "not_established"] = (
        "complete"
        if len(trial_index) == len(schedule) and bool(schedule) and physical_attempts_unique
        else "not_established"
    )
    return ProviderQualityComparisonReport(
        run_id=run_id,
        pack_id=pack.pack_id,
        pack_sha256=pack_sha256,
        rubric_id=rubric.rubric_id,
        rubric_sha256=rubric_sha256,
        status=status,
        rows=tuple(rows),
    )


def _provider_quality_pack_sha256(pack: ProviderQualityProbePack) -> str:
    canonical_pack = json.dumps(pack.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(canonical_pack.encode()).hexdigest()}"


def _physical_attempt_ids_unique(trials: Iterable[ProviderQualityProbeTrial]) -> bool:
    """Return whether every identified physical call appears in at most one slot."""
    attempt_ids: set[str] = set()
    for trial in trials:
        attempt_id = trial.physical_attempt_id
        if attempt_id is None:
            continue
        if attempt_id in attempt_ids:
            return False
        attempt_ids.add(attempt_id)
    return True


def _provider_quality_rubric_sha256(rubric: ProviderQualityRubric) -> str:
    canonical_rubric = json.dumps(
        rubric.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return f"sha256:{hashlib.sha256(canonical_rubric.encode()).hexdigest()}"


def select_provider_profile_candidate(
    *,
    rule: ProviderProfileSelectionRule,
    pack: ProviderQualityProbePack,
    rubric: ProviderQualityRubric,
    profiles: Iterable[ProviderProfileSelectionGateEvidence],
    selected_profile_pins: Mapping[tuple[str, str], tuple[str, str]],
    trials: Iterable[ProviderQualityProbeTrial],
) -> ProviderProfileSelectionDecision:
    """Produce a deterministic advisory candidate from exact profile evidence.

    This function does not resolve grants, reserve budget, select a route, or
    confer authority. Callers must create ``profiles`` only after independently
    reconciling the exact registry, capability, grant-purpose, and budget
    evidence. ``selected_profile_pins`` maps ``(run_id, blind_profile_code)``
    to the exact ``(profile_id, profile_fingerprint)`` selected for that run.
    A returned candidate still requires the normal operation owner to recheck
    admission immediately before dispatch.
    """
    pack_sha256 = _provider_quality_pack_sha256(pack)
    rubric_sha256 = _provider_quality_rubric_sha256(rubric)
    if (
        rule.scenario_pack_id != pack.pack_id
        or rule.scenario_pack_sha256 != pack_sha256
        or rule.rubric_id != rubric.rubric_id
        or rule.rubric_sha256 != rubric_sha256
    ):
        raise ValueError("provider_profile_selection_rule_evidence_version_mismatch")

    parsed_profiles = tuple(profiles)
    parsed_trials = tuple(trials)
    if not _physical_attempt_ids_unique(parsed_trials):
        raise ValueError("provider_quality_duplicate_physical_attempt")
    profile_index = {item.profile_id: item for item in parsed_profiles}
    pin_index = dict(selected_profile_pins)
    if len(profile_index) != len(parsed_profiles):
        raise ValueError("provider_profile_selection_duplicate_profile")
    if not profile_index:
        if pin_index:
            raise ValueError("provider_profile_selection_pins_without_profiles")
        return ProviderProfileSelectionDecision(
            rule_version=rule.rule_version,
            purpose=rule.purpose,
            scenario_pack_id=pack.pack_id,
            scenario_pack_sha256=pack_sha256,
            rubric_id=rubric.rubric_id,
            rubric_sha256=rubric_sha256,
            status="not_established",
            composition_status="partial",
            minimum_sample_count=rule.minimum_sample_count,
            minimum_quality_score=rule.minimum_quality_score,
            max_cost_usd=rule.max_cost_usd,
            value_priority=rule.value_priority,
            value_choice_ref=rule.value_choice_ref,
            value_choice_provenance=rule.value_choice_provenance,
            rows=(),
            next_action="Select and independently reconcile at least one exact profile.",
        )

    if not pin_index:
        raise ValueError("provider_profile_selection_pins_missing")
    pin_runs = {run_id for run_id, _blind_code in pin_index}
    if any(
        not run_id.strip() or re.fullmatch(r"blind-[a-f0-9]{20}", blind_code) is None
        for run_id, blind_code in pin_index
    ):
        raise ValueError("provider_profile_selection_pin_identity_invalid")
    for run_id in pin_runs:
        run_pins = [
            identity
            for (pinned_run_id, _blind_code), identity in pin_index.items()
            if pinned_run_id == run_id
        ]
        if len(run_pins) != len(profile_index) or {
            profile_id for profile_id, _fingerprint in run_pins
        } != set(profile_index):
            raise ValueError("provider_profile_selection_pin_denominator_mismatch")
        if any(
            fingerprint != profile_index[profile_id].profile_fingerprint
            for profile_id, fingerprint in run_pins
        ):
            raise ValueError("provider_profile_selection_pin_fingerprint_mismatch")

    trial_ids: set[str] = set()
    operation_ids: set[str] = set()
    pin_mismatch_profiles: set[str] = set()
    for trial in parsed_trials:
        if trial.profile_id not in profile_index:
            raise ValueError("provider_profile_selection_trial_outside_roster")
        if trial.trial_id in trial_ids or trial.operation_id in operation_ids:
            raise ValueError("provider_profile_selection_duplicate_trial")
        selected_pin = pin_index.get((trial.run_id, trial.blind_profile_code))
        if selected_pin != (trial.profile_id, trial.profile_fingerprint):
            pin_mismatch_profiles.add(trial.profile_id)
            if selected_pin is not None:
                pin_mismatch_profiles.add(selected_pin[0])
        trial_ids.add(trial.trial_id)
        operation_ids.add(trial.operation_id)

    rows = tuple(
        _provider_profile_selection_row(
            profile=profile,
            rule=rule,
            pack=pack,
            pack_sha256=pack_sha256,
            rubric=rubric,
            rubric_sha256=rubric_sha256,
            trials=parsed_trials,
            pin_index=pin_index,
            pin_mismatch_profiles=pin_mismatch_profiles,
            expected_runs=pin_runs,
        )
        for profile in sorted(parsed_profiles, key=lambda item: item.profile_id)
    )
    candidates = [
        row
        for row in rows
        if row.gate_status == "pass"
        and row.quality_status == "pass"
        and row.price_status == "pass"
        and row.quality_score is not None
        and row.receipt_verified_max_cost_usd_per_run is not None
    ]
    unresolved = any(
        row.gate_status == "not_established"
        or (
            row.gate_status == "pass"
            and (row.quality_status == "not_established" or row.price_status == "not_established")
        )
        for row in rows
    )
    status: Literal["candidate", "limited", "not_established"]
    composition_status: Literal["complete", "partial", "contested"]
    recommendation: str | None = None
    next_action: str
    if not candidates:
        status = "limited" if unresolved else "not_established"
        composition_status = "partial" if unresolved else "complete"
        next_action = (
            "Resolve missing profile, quality, receipt, grant-purpose, or budget evidence and replay."
            if unresolved
            else "No profile passed the exact admission, quality, and receipt-backed cost criteria."
        )
    elif unresolved:
        status = "limited"
        composition_status = "partial"
        next_action = "Complete the missing candidate evidence before comparing or carrying a profile forward."
    else:
        recommendation = _provider_profile_unique_candidate(candidates, rule.value_priority)
        if recommendation is None:
            status = "limited"
            composition_status = "contested"
            next_action = "Resolve the quality-versus-cost tradeoff or exact tie through an authorized value choice."
        else:
            status = "candidate"
            composition_status = "complete"
            next_action = (
                "Treat this only as a candidate; the operation owner must revalidate purpose, grant, "
                "profile, endpoint, and budget before an explicit caller selects a route."
            )

    return ProviderProfileSelectionDecision(
        rule_version=rule.rule_version,
        purpose=rule.purpose,
        scenario_pack_id=pack.pack_id,
        scenario_pack_sha256=pack_sha256,
        rubric_id=rubric.rubric_id,
        rubric_sha256=rubric_sha256,
        status=status,
        composition_status=composition_status,
        minimum_sample_count=rule.minimum_sample_count,
        minimum_quality_score=rule.minimum_quality_score,
        max_cost_usd=rule.max_cost_usd,
        value_priority=rule.value_priority,
        value_choice_ref=rule.value_choice_ref,
        value_choice_provenance=rule.value_choice_provenance,
        recommended_candidate_profile_id=recommendation,
        rows=rows,
        next_action=next_action,
    )


def _provider_profile_selection_row(
    *,
    profile: ProviderProfileSelectionGateEvidence,
    rule: ProviderProfileSelectionRule,
    pack: ProviderQualityProbePack,
    pack_sha256: str,
    rubric: ProviderQualityRubric,
    rubric_sha256: str,
    trials: tuple[ProviderQualityProbeTrial, ...],
    pin_index: Mapping[tuple[str, str], tuple[str, str]],
    pin_mismatch_profiles: set[str],
    expected_runs: set[str],
) -> ProviderProfileSelectionRow:
    reasons: list[str] = []
    purpose_status: _CHECK = "pass" if profile.purpose == rule.purpose else "fail"
    if purpose_status == "fail":
        reasons.append("operation_purpose_mismatch")

    capability_status = _provider_quality_deciding_status(
        profile.capability_status, profile.capability_provenance
    )
    if capability_status == "pass" and not set(rule.required_capabilities).issubset(
        profile.verified_capabilities
    ):
        capability_status = "fail"
        reasons.append("required_capability_not_verified")
    elif capability_status == "not_established":
        reasons.append(
            "capability_predicate_not_reconciled"
            if profile.capability_status != "not_established"
            else "capability_verification_missing"
        )
    elif capability_status == "fail":
        reasons.append("capability_verification_failed")

    grant_status = _provider_quality_deciding_status(profile.grant_status, profile.grant_provenance)
    if grant_status == "pass" and profile.grant_purpose != rule.purpose:
        grant_status = "fail"
        reasons.append("grant_purpose_mismatch")
    elif grant_status == "not_established":
        reasons.append(
            "grant_predicate_not_reconciled"
            if profile.grant_status != "not_established"
            else "grant_evidence_missing"
        )
    elif grant_status == "fail":
        reasons.append("grant_denied")

    budget_status = _provider_quality_deciding_status(
        profile.budget_status, profile.budget_provenance
    )
    if budget_status == "not_established":
        reasons.append(
            "budget_predicate_not_reconciled"
            if profile.budget_status != "not_established"
            else "budget_evidence_missing"
        )
    elif budget_status == "fail":
        reasons.append("budget_admission_failed")
    gate_status: _CHECK = (
        "fail"
        if "fail" in {purpose_status, capability_status, grant_status, budget_status}
        else (
            "pass"
            if all(
                item == "pass"
                for item in (purpose_status, capability_status, grant_status, budget_status)
            )
            else "not_established"
        )
    )

    candidate_trials = tuple(item for item in trials if item.profile_id == profile.profile_id)
    identity_mismatch = any(
        item.provider != profile.provider
        or item.model_id != profile.model_id
        or item.profile_fingerprint != profile.profile_fingerprint
        or item.endpoint_fingerprint != profile.endpoint_fingerprint
        for item in candidate_trials
    )
    version_mismatch = any(
        item.pack_id != pack.pack_id
        or item.pack_sha256 != pack_sha256
        or item.rubric_id != rubric.rubric_id
        or item.rubric_sha256 != rubric_sha256
        for item in candidate_trials
    )
    if identity_mismatch:
        reasons.append("quality_profile_or_endpoint_fingerprint_mismatch")
    if version_mismatch:
        reasons.append("quality_pack_or_rubric_mismatch")
    pin_mismatch = profile.profile_id in pin_mismatch_profiles
    if pin_mismatch:
        reasons.append("quality_profile_pin_mismatch")

    expected_cases = {item.case_id for item in pack.cases}
    valid_trials = tuple(
        item
        for item in candidate_trials
        if item.provider == profile.provider
        and item.model_id == profile.model_id
        and item.profile_fingerprint == profile.profile_fingerprint
        and item.endpoint_fingerprint == profile.endpoint_fingerprint
        and item.pack_id == pack.pack_id
        and item.pack_sha256 == pack_sha256
        and item.rubric_id == rubric.rubric_id
        and item.rubric_sha256 == rubric_sha256
        and pin_index.get((item.run_id, item.blind_profile_code))
        == (item.profile_id, item.profile_fingerprint)
        and item.input_sha256
        == next(case.input_sha256 for case in pack.cases if case.case_id == item.case_id)
        and item.operation_id == f"{item.run_id}:quality:{item.blind_profile_code}:{item.case_id}"
    )
    grouped: dict[str, dict[str, ProviderQualityProbeTrial]] = defaultdict(dict)
    for trial in valid_trials:
        if trial.case_id in grouped[trial.run_id]:
            raise ValueError("provider_profile_selection_duplicate_sample_case")
        grouped[trial.run_id][trial.case_id] = trial

    complete_runs: list[tuple[ProviderQualityProbeTrial, ...]] = []
    # Every pinned run has exactly one assignment per profile. A lost whole
    # branch leaves no trial from which to infer its own absence.
    incomplete_run_count = len(expected_runs - grouped.keys())
    for run_id, cases_by_id in grouped.items():
        if set(cases_by_id) != expected_cases:
            incomplete_run_count += 1
            continue
        sample_rows = tuple(cases_by_id[case.case_id] for case in pack.cases)
        if any(
            not any(
                status == "fail"
                for status in (
                    item.transport,
                    item.response_binding,
                    item.structure,
                    item.operation_binding,
                    item.source_binding,
                    item.semantic,
                )
            )
            and not all(
                status == "pass"
                for status in (
                    item.transport,
                    item.response_binding,
                    item.structure,
                    item.operation_binding,
                    item.source_binding,
                    item.semantic,
                )
            )
            for item in sample_rows
        ):
            incomplete_run_count += 1
            continue
        complete_runs.append(sample_rows)

    complete_samples = tuple(item for group in complete_runs for item in group)
    complete_sample_count = len(complete_samples)
    if (
        identity_mismatch
        or version_mismatch
        or pin_mismatch
        or incomplete_run_count
        or not complete_samples
    ):
        quality_status: _CHECK = "not_established"
    elif complete_sample_count < rule.minimum_sample_count:
        quality_status = "not_established"
        reasons.append("quality_sample_count_below_minimum")
    else:
        quality_status = "pass"
    if not candidate_trials:
        reasons.append("quality_evidence_missing")
    elif incomplete_run_count:
        reasons.append("quality_run_incomplete")
    elif complete_sample_count < rule.minimum_sample_count:
        reasons.append("quality_sample_count_below_minimum")

    successful_sample_count = sum(
        item.transport == "pass"
        and item.response_binding == "pass"
        and item.structure == "pass"
        and item.operation_binding == "pass"
        and item.source_binding == "pass"
        and item.semantic == "pass"
        for item in complete_samples
    )
    quality_score = (
        Decimal(successful_sample_count) / Decimal(complete_sample_count)
        if complete_sample_count
        else None
    )
    if (
        quality_status == "pass"
        and quality_score is not None
        and quality_score < rule.minimum_quality_score
    ):
        quality_status = "fail"
        reasons.append("quality_below_approved_minimum")
    latencies = [item.latency_ms for item in complete_samples if item.latency_ms is not None]
    latency_average = Decimal(sum(latencies)) / Decimal(len(latencies)) if latencies else None

    receipt_costs_by_run: list[Decimal] = []
    price_evidence_refs = sorted(
        {
            item.price_evidence_ref
            for item in complete_samples
            if item.price_evidence_ref is not None
        }
    )
    if complete_runs and any(item.price == "fail" for item in complete_samples):
        price_status: _CHECK = "fail"
        reasons.append("receipt_or_price_check_failed")
    elif complete_runs and all(
        item.price == "pass" and item.cost_usd is not None and item.price_evidence_ref is not None
        for item in complete_samples
    ):
        receipt_costs_by_run = [
            sum((item.cost_usd for item in run if item.cost_usd is not None), Decimal(0))
            for run in complete_runs
        ]
        allowed_cost = min(
            rule.max_cost_usd,
            profile.available_budget_usd
            if budget_status == "pass" and profile.available_budget_usd is not None
            else rule.max_cost_usd,
        )
        price_status = (
            "pass" if max(receipt_costs_by_run, default=Decimal(0)) <= allowed_cost else "fail"
        )
        if price_status == "fail":
            reasons.append("receipt_backed_cost_exceeds_cap")
    else:
        price_status = "not_established"
        reasons.append("receipt_backed_price_missing")

    if incomplete_run_count and price_status == "pass":
        # Preserve the receipts and averages for observed rounds without
        # treating them as proof of the price of an absent attempt.
        price_status = "not_established"
        reasons.append("receipt_backed_price_incomplete")

    run_count = len(complete_runs)
    reported_values = [
        item.producer_cost_usd
        for item in complete_samples
        if item.producer_cost_origin == "reported" and item.producer_cost_usd is not None
    ]
    estimated_values = [
        item.producer_cost_usd
        for item in complete_samples
        if item.producer_cost_origin == "estimated" and item.producer_cost_usd is not None
    ]
    reported_cost_per_run = (
        sum(reported_values, Decimal(0)) / Decimal(run_count)
        if run_count and reported_values
        else None
    )
    estimated_cost_per_run = (
        sum(estimated_values, Decimal(0)) / Decimal(run_count)
        if run_count and estimated_values
        else None
    )
    reuse_count = sum(item.producer_cost_origin == "reuse" for item in complete_samples)
    unknown_cost_count = sum(
        item.producer_cost_origin in {None, "unknown"} for item in complete_samples
    )
    receipt_cost_average = (
        sum(receipt_costs_by_run, Decimal(0)) / Decimal(len(receipt_costs_by_run))
        if receipt_costs_by_run
        else None
    )
    return ProviderProfileSelectionRow(
        profile_id=profile.profile_id,
        provider=profile.provider,
        model_id=profile.model_id,
        profile_fingerprint=profile.profile_fingerprint,
        endpoint_fingerprint=profile.endpoint_fingerprint,
        purpose=profile.purpose,
        capability_evidence_ref=profile.capability_evidence_ref,
        grant_evidence_ref=profile.grant_evidence_ref,
        budget_evidence_ref=profile.budget_evidence_ref,
        input_sha256s=tuple(sorted({item.input_sha256 for item in candidate_trials})),
        input_refs=tuple(sorted({ref for item in candidate_trials for ref in item.input_refs})),
        purpose_status=purpose_status,
        capability_status=capability_status,
        capability_provenance=profile.capability_provenance,
        grant_status=grant_status,
        grant_provenance=profile.grant_provenance,
        budget_status=budget_status,
        budget_provenance=profile.budget_provenance,
        gate_status=gate_status,
        quality_status=quality_status,
        price_status=price_status,
        complete_sample_count=complete_sample_count,
        incomplete_run_count=incomplete_run_count,
        quality_score=quality_score,
        latency_ms_avg=latency_average,
        receipt_verified_cost_usd_per_run=receipt_cost_average,
        receipt_verified_max_cost_usd_per_run=(
            max(receipt_costs_by_run) if receipt_costs_by_run else None
        ),
        reported_cost_usd_per_run=reported_cost_per_run,
        estimated_cost_usd_per_run=estimated_cost_per_run,
        reuse_sample_count=reuse_count,
        unknown_cost_sample_count=unknown_cost_count,
        price_evidence_refs=tuple(price_evidence_refs),
        reasons=tuple(dict.fromkeys(reasons)),
    )


def _provider_quality_deciding_status(
    status: _CHECK,
    provenance: _PREDICATE_PROVENANCE,
) -> _CHECK:
    if provenance not in {"recomputed", "independently_reconciled"}:
        return "not_established"
    return status


def _provider_profile_unique_candidate(
    candidates: list[ProviderProfileSelectionRow],
    value_priority: Literal["quality_first", "cost_first"] | None,
) -> str | None:
    if value_priority == "quality_first":
        best_quality = max(
            item.quality_score for item in candidates if item.quality_score is not None
        )
        quality_rows = [item for item in candidates if item.quality_score == best_quality]
        best_cost = min(
            item.receipt_verified_max_cost_usd_per_run
            for item in quality_rows
            if item.receipt_verified_max_cost_usd_per_run is not None
        )
        winners = [
            item for item in quality_rows if item.receipt_verified_max_cost_usd_per_run == best_cost
        ]
    elif value_priority == "cost_first":
        best_cost = min(
            item.receipt_verified_max_cost_usd_per_run
            for item in candidates
            if item.receipt_verified_max_cost_usd_per_run is not None
        )
        cost_rows = [
            item for item in candidates if item.receipt_verified_max_cost_usd_per_run == best_cost
        ]
        best_quality = max(
            item.quality_score for item in cost_rows if item.quality_score is not None
        )
        winners = [item for item in cost_rows if item.quality_score == best_quality]
    else:
        winners = [
            candidate
            for candidate in candidates
            if not any(
                other.profile_id != candidate.profile_id
                and other.quality_score >= candidate.quality_score
                and other.receipt_verified_max_cost_usd_per_run
                <= candidate.receipt_verified_max_cost_usd_per_run
                and (
                    other.quality_score > candidate.quality_score
                    or other.receipt_verified_max_cost_usd_per_run
                    < candidate.receipt_verified_max_cost_usd_per_run
                )
                for other in candidates
            )
        ]
    return winners[0].profile_id if len(winners) == 1 else None


def provider_model_evidence_key(
    *,
    provider: str,
    model_id: str,
    model_fingerprint: str,
) -> str:
    """Return the stable ledger key for a provider/model/fingerprint tuple."""
    return (
        f"provider:{_safe_key_part(provider)}"
        f"|model:{_safe_key_part(model_id)}"
        f"|fingerprint:{_safe_key_part(model_fingerprint)}"
    )


def _reconcile_controlled_rows(
    observations: list[ProviderModelQualityObservation], task: ControlledGroundingTask
) -> list[ProviderModelQualityObservation]:
    """Keep disputed or duplicate observations visible without counting them as votes."""
    controlled = [row for row in observations if row.scenario_pack_id == task.scenario_pack_id]
    if not controlled:
        return observations

    def identity(row: ProviderModelQualityObservation) -> tuple[str, str, str]:
        return row.provider, row.model_id, row.model_fingerprint

    requests = Counter((identity(row), row.request_fingerprint) for row in controlled)
    events = Counter((identity(row), row.observation_id) for row in controlled)
    expected = task.required_evidence_refs
    reconciled = []
    for row in observations:
        if row.scenario_pack_id != task.scenario_pack_id or row.system_confounded:
            reconciled.append(row)
            continue
        evidence = row.raw_evidence
        reason = None
        if row.scenario_id != task.task_id or evidence.get("controlled_grounding_task") != expected:
            reason = "controlled_task_mismatch"
        elif (
            not row.observation_id
            or not row.observation_id.strip()
            or row.request_fingerprint in {None, "", "unknown_request_fingerprint"}
            or evidence.get("request_fingerprint") != row.request_fingerprint
        ):
            reason = "controlled_request_unbound"
        elif (
            requests[identity(row), row.request_fingerprint] != 1
            or events[identity(row), row.observation_id] != 1
        ):
            reason = "controlled_observation_not_unique"
        elif (row.grounding_valid or row.citation_faithfulness_valid) and (
            evidence.get("observed_grounding_refs") != expected or row.refusal_detected
        ):
            # A real failed grounding trial is still evidence of failure.
            # Only a positive assertion contradicting the saved observation is disputed.
            reason = "controlled_grounding_claim_unreconciled"
        if reason is not None:
            row = row.model_copy(update={"system_confounded": True, "confounding_signal": reason})
        reconciled.append(row)
    return reconciled


def build_provider_model_quality_ledger(
    observations: Iterable[ProviderModelQualityObservation | Mapping[str, Any]],
    *,
    default_model_choices: Iterable[DefaultProductionModelChoice | Mapping[str, Any]] | None = None,
    generated_at: datetime | None = None,
    thresholds: ProviderModelQualityThresholds | None = None,
    max_evidence_age_days: int = 14,
    hidden_answer_tokens: Iterable[str] | None = None,
) -> ProviderModelQualityLedger:
    """Aggregate lane observations into a sanitized provider/model quality ledger."""
    return _build_quality_ledger_for_task(
        observations,
        task=controlled_grounding_task(),
        default_model_choices=default_model_choices,
        generated_at=generated_at,
        thresholds=thresholds,
        max_evidence_age_days=max_evidence_age_days,
        hidden_answer_tokens=hidden_answer_tokens,
    )


def _build_quality_ledger_for_task(
    observations: Iterable[ProviderModelQualityObservation | Mapping[str, Any]],
    *,
    task: ControlledGroundingTask,
    default_model_choices: Iterable[DefaultProductionModelChoice | Mapping[str, Any]] | None = None,
    generated_at: datetime | None = None,
    thresholds: ProviderModelQualityThresholds | None = None,
    max_evidence_age_days: int = 14,
    hidden_answer_tokens: Iterable[str] | None = None,
) -> ProviderModelQualityLedger:
    """Reconcile the selected task once before aggregating observed rows."""
    generated = _ensure_aware_utc(generated_at or datetime.now(UTC))
    active_thresholds = thresholds or ProviderModelQualityThresholds()
    hidden_tokens = {token for token in (str(item) for item in hidden_answer_tokens or []) if token}
    grouped: dict[str, list[ProviderModelQualityObservation]] = defaultdict(list)
    parsed_observations = [
        item
        if isinstance(item, ProviderModelQualityObservation)
        else ProviderModelQualityObservation.model_validate(item)
        for item in observations
    ]
    parsed_observations = _reconcile_controlled_rows(parsed_observations, task)
    for observation in parsed_observations:
        grouped[
            provider_model_evidence_key(
                provider=observation.provider,
                model_id=observation.model_id,
                model_fingerprint=observation.model_fingerprint,
            )
        ].append(observation)

    entries = [
        _build_entry(
            evidence_key=evidence_key,
            observations=items,
            thresholds=active_thresholds,
            hidden_answer_tokens=hidden_tokens,
        )
        for evidence_key, items in sorted(grouped.items())
    ]
    entry_index = {entry.evidence_key: entry for entry in entries}
    choices = [
        item
        if isinstance(item, DefaultProductionModelChoice)
        else DefaultProductionModelChoice.model_validate(item)
        for item in default_model_choices or []
    ]
    reviews = [
        _review_default_model_choice(
            choice,
            entry_index=entry_index,
            generated_at=generated,
            max_evidence_age_days=max_evidence_age_days,
        )
        for choice in choices
    ]
    summary = _ledger_summary(
        observations=parsed_observations,
        entries=entries,
        reviews=reviews,
    )
    ledger = ProviderModelQualityLedger(
        generated_at=generated,
        entries=entries,
        default_model_reviews=reviews,
        summary=summary,
    )
    ledger.provider_model_quality_ledger_ref = _ledger_ref(ledger)
    return ledger


def compare_provider_models(
    ledger: ProviderModelQualityLedger,
    *,
    scenario_pack_id: str,
) -> ProviderModelComparison:
    """Compare provider/model entries by stable scenario pack id only."""
    rows: list[ProviderModelComparisonRow] = []
    for entry in ledger.entries:
        if scenario_pack_id not in entry.scenario_pack_ids:
            continue
        if entry.scenario_pack_ids != [scenario_pack_id]:
            # A v1 ledger has only one aggregate for this model. Neither
            # its means nor its retained sample can recover a pack subset.
            raise ValueError("provider_quality_pack_aggregate_not_separable")
        metrics = entry.metrics
        rows.append(
            ProviderModelComparisonRow(
                provider=entry.provider,
                model_id=entry.model_id,
                model_fingerprint=entry.model_fingerprint,
                evidence_key=entry.evidence_key,
                sample_count=metrics.decision_sample_count,
                selected_variant_quality_avg=metrics.selected_variant_quality_avg,
                schema_failure_rate=metrics.schema_failure_rate,
                grounding_failure_rate=metrics.grounding_failure_rate,
                citation_faithfulness_failure_rate=(metrics.citation_faithfulness_failure_rate),
                disagreement_rate=metrics.disagreement_rate,
                refusal_rate=metrics.refusal_rate,
                degradation_rate=metrics.degradation_rate,
                latency_ms_avg=metrics.latency_ms_avg,
                cost_usd_avg=metrics.cost_usd_avg,
                request_fingerprints=list(entry.request_fingerprints),
                drift_action=entry.drift_action,
            )
        )
    rows.sort(
        key=lambda row: (
            -(
                row.selected_variant_quality_avg
                if row.selected_variant_quality_avg is not None
                else -1
            ),
            row.schema_failure_rate,
            row.grounding_failure_rate,
            row.latency_ms_avg if row.latency_ms_avg is not None else float("inf"),
            row.evidence_key,
        )
    )
    return ProviderModelComparison(
        scenario_pack_id=scenario_pack_id,
        generated_at=ledger.generated_at,
        rankings=rows,
    )


def controlled_grounding_task() -> ControlledGroundingTask:
    """Return the frozen evidence-bound provider quality task."""

    return ControlledGroundingTask()


def build_controlled_grounding_observation(
    *,
    provider: str,
    model_id: str,
    model_fingerprint: str,
    sample_index: int,
    task: ControlledGroundingTask | Mapping[str, Any] | None = None,
    observed_at: datetime | None = None,
    grounding_refs: Mapping[str, str] | None = None,
    schema_valid: bool = True,
    refusal_detected: bool = False,
    degradation_behavior: str | None = None,
    request_fingerprint: str | None = None,
    latency_ms: float | None = None,
    cost_usd: float | None = None,
    raw_evidence: Mapping[str, Any] | None = None,
) -> ProviderModelQualityObservation:
    """Build one observation for the controlled grounding task."""

    resolved_task = _controlled_task(task)
    expected_refs = resolved_task.required_evidence_refs
    observed_refs = dict(grounding_refs or {})
    refs_complete = all(_clean_text(observed_refs.get(key), fallback="") for key in expected_refs)
    grounding_valid = refs_complete and all(
        observed_refs.get(key) == value for key, value in expected_refs.items()
    )
    request_fp = request_fingerprint or _request_fingerprint(
        provider=provider,
        model_id=model_id,
        model_fingerprint=model_fingerprint,
        task_id=resolved_task.task_id,
        sample_index=sample_index,
    )
    selected_quality = 0.95 if schema_valid and grounding_valid and not refusal_detected else 0.40
    evidence = {
        **(raw_evidence or {}),
        "controlled_grounding_task": resolved_task.required_evidence_refs,
        "observed_grounding_refs": observed_refs,
        "request_fingerprint": request_fp,
    }
    return ProviderModelQualityObservation(
        observation_id=f"{resolved_task.task_id}:{_safe_key_part(model_id)}:{sample_index}",
        lane_id=f"controlled-grounding:{_safe_key_part(model_id)}:{sample_index}",
        lane_kind="quarantined_live",
        provider=provider,
        model_id=model_id,
        model_fingerprint=model_fingerprint,
        scenario_pack_id=resolved_task.scenario_pack_id,
        scenario_id=resolved_task.task_id,
        observed_at=observed_at or datetime.now(UTC),
        schema_valid=bool(schema_valid and refs_complete and not refusal_detected),
        healing_count=0,
        json_valid=bool(schema_valid),
        tool_call_valid=True,
        grounding_valid=bool(grounding_valid and not refusal_detected),
        citation_faithfulness_valid=bool(grounding_valid and not refusal_detected),
        disagreement_detected=False,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        context_pressure=0.05,
        provider_error_code=None,
        refusal_detected=refusal_detected,
        degradation_behavior=degradation_behavior,
        request_fingerprint=request_fp,
        selected_variant_quality=selected_quality,
        quarantined=True,
        raw_evidence=evidence,
    )


def build_controlled_provider_model_comparison(
    observations: Iterable[ProviderModelQualityObservation | Mapping[str, Any]],
    *,
    candidate_models: Iterable[DefaultProductionModelChoice | Mapping[str, Any]],
    default_model_choice: DefaultProductionModelChoice | Mapping[str, Any],
    task: ControlledGroundingTask | Mapping[str, Any] | None = None,
    generated_at: datetime | None = None,
    thresholds: ProviderModelQualityThresholds | None = None,
    min_samples_per_model: int = MIN_CONTROLLED_GROUNDING_SAMPLES_PER_MODEL,
    hidden_answer_tokens: Iterable[str] | None = None,
) -> ControlledProviderModelComparison:
    """Compare candidate models on the frozen controlled grounding task."""

    resolved_task = _controlled_task(task)
    generated = _ensure_aware_utc(generated_at or datetime.now(UTC))
    candidates: list[DefaultProductionModelChoice] = []
    for item in candidate_models:
        if isinstance(item, DefaultProductionModelChoice):
            candidates.append(item)
            continue
        if isinstance(item, Mapping):
            payload = dict(item)
            payload.setdefault("usage", "candidate")
            candidates.append(DefaultProductionModelChoice.model_validate(payload))
    default_choice = (
        default_model_choice
        if isinstance(default_model_choice, DefaultProductionModelChoice)
        else DefaultProductionModelChoice.model_validate(default_model_choice)
    )
    parsed_observations = [
        item
        if isinstance(item, ProviderModelQualityObservation)
        else ProviderModelQualityObservation.model_validate(item)
        for item in observations
    ]
    controlled_observations = [
        observation
        for observation in parsed_observations
        if observation.scenario_pack_id == resolved_task.scenario_pack_id
    ]
    ledger = _build_quality_ledger_for_task(
        controlled_observations,
        task=resolved_task,
        default_model_choices=[default_choice],
        generated_at=generated,
        thresholds=thresholds,
        hidden_answer_tokens=hidden_answer_tokens,
    )
    rows: list[ControlledProviderModelComparisonRow] = []
    entry_index = ledger.entries_by_key
    for candidate in candidates:
        evidence_key = provider_model_evidence_key(
            provider=candidate.provider,
            model_id=candidate.model_id,
            model_fingerprint=candidate.model_fingerprint,
        )
        entry = entry_index.get(evidence_key)
        if entry is None:
            rows.append(
                ControlledProviderModelComparisonRow(
                    provider=candidate.provider,
                    model_id=candidate.model_id,
                    model_fingerprint=candidate.model_fingerprint,
                    evidence_key=evidence_key,
                    sample_count=0,
                    schema_failure_rate=1.0,
                    grounding_failure_rate=1.0,
                    refusal_rate=0.0,
                    degradation_rate=0.0,
                    latency_ms_avg=None,
                    latency_ms_p95=None,
                    cost_usd_total=0.0,
                    cost_usd_avg=None,
                    selected_variant_quality_avg=None,
                    request_fingerprints=[],
                    drift_action="block_production_approval",
                    drift_reasons=["controlled_quality_evidence_missing"],
                )
            )
            continue
        metrics = entry.metrics
        rows.append(
            ControlledProviderModelComparisonRow(
                provider=entry.provider,
                model_id=entry.model_id,
                model_fingerprint=entry.model_fingerprint,
                evidence_key=entry.evidence_key,
                sample_count=metrics.decision_sample_count,
                schema_failure_rate=metrics.schema_failure_rate,
                grounding_failure_rate=metrics.grounding_failure_rate,
                refusal_rate=metrics.refusal_rate,
                degradation_rate=metrics.degradation_rate,
                latency_ms_avg=metrics.latency_ms_avg,
                latency_ms_p95=metrics.latency_ms_p95,
                cost_usd_total=metrics.cost_usd_total,
                cost_usd_avg=metrics.cost_usd_avg,
                selected_variant_quality_avg=metrics.selected_variant_quality_avg,
                request_fingerprints=list(entry.request_fingerprints),
                drift_action=entry.drift_action,
                drift_reasons=list(entry.drift_reasons),
            )
        )
    rows.sort(
        key=lambda row: (
            -row.sample_count,
            row.schema_failure_rate,
            row.grounding_failure_rate,
            row.latency_ms_avg if row.latency_ms_avg is not None else float("inf"),
            row.evidence_key,
        )
    )
    default_gate = _controlled_default_model_gate(
        default_choice=default_choice,
        rows=rows,
        ledger=ledger,
        min_samples_per_model=max(1, int(min_samples_per_model)),
    )
    summary = _controlled_comparison_summary(
        rows=rows,
        default_gate=default_gate,
        min_samples_per_model=max(1, int(min_samples_per_model)),
    )
    return ControlledProviderModelComparison(
        generated_at=generated,
        controlled_task=resolved_task,
        min_samples_per_model=max(1, int(min_samples_per_model)),
        rows=rows,
        default_model_gate=default_gate,
        summary=summary,
    )


def _controlled_default_model_gate(
    *,
    default_choice: DefaultProductionModelChoice,
    rows: list[ControlledProviderModelComparisonRow],
    ledger: ProviderModelQualityLedger,
    min_samples_per_model: int,
) -> dict[str, Any]:
    evidence_key = provider_model_evidence_key(
        provider=default_choice.provider,
        model_id=default_choice.model_id,
        model_fingerprint=default_choice.model_fingerprint,
    )
    row = next((item for item in rows if item.evidence_key == evidence_key), None)
    review = next(
        (item for item in ledger.default_model_reviews if item.evidence_key == evidence_key),
        None,
    )
    reasons: list[str] = []
    if row is None:
        reasons.append("controlled_default_model_evidence_missing")
        sample_count = 0
        drift_action = "block_production_approval"
    else:
        sample_count = row.sample_count
        drift_action = row.drift_action
        if row.sample_count < min_samples_per_model:
            reasons.append("controlled_sample_count_below_minimum")
        if row.drift_action == "demote":
            reasons.append("controlled_default_model_demoted")
        elif row.drift_action == "require_review":
            reasons.append("controlled_default_model_requires_review")
        reasons.extend(row.drift_reasons)
    if any(
        other.evidence_key != evidence_key and other.sample_count < min_samples_per_model
        for other in rows
    ):
        reasons.append("controlled_comparison_sample_count_below_minimum")
    if review is not None and review.action == "block_production_approval":
        reasons.extend(review.reasons)
    reasons = sorted(set(reasons))
    if not reasons:
        action = "approve"
    elif "controlled_default_model_requires_review" in reasons and all(
        reason == "controlled_default_model_requires_review"
        or reason in (row.drift_reasons if row is not None else [])
        for reason in reasons
    ):
        action = "require_review"
    else:
        action = "block_production_approval"
    return {
        "authority_effect": "none",
        "provider": default_choice.provider,
        "model_id": default_choice.model_id,
        "model_fingerprint": default_choice.model_fingerprint,
        "usage": default_choice.usage,
        "evidence_key": evidence_key,
        "action": action,
        "reasons": reasons,
        "sample_count": sample_count,
        "required_sample_count": min_samples_per_model,
        "drift_action": drift_action,
    }


def _controlled_comparison_summary(
    *,
    rows: list[ControlledProviderModelComparisonRow],
    default_gate: Mapping[str, Any],
    min_samples_per_model: int,
) -> dict[str, Any]:
    under_sampled = [row.evidence_key for row in rows if row.sample_count < min_samples_per_model]
    action = str(default_gate.get("action") or "")
    if action == "approve" and not under_sampled:
        status = "pass"
    elif action == "require_review":
        status = "warn"
    else:
        status = "fail"
    return {
        "status": status,
        "candidate_count": len(rows),
        "under_sampled_candidate_count": len(under_sampled),
        "under_sampled_evidence_keys": under_sampled,
        "min_samples_per_model": min_samples_per_model,
        "default_model_action": action,
        "authority_effect": "none",
    }


def _controlled_task(
    task: ControlledGroundingTask | Mapping[str, Any] | None,
) -> ControlledGroundingTask:
    if isinstance(task, ControlledGroundingTask):
        return task
    if isinstance(task, Mapping):
        return ControlledGroundingTask.model_validate(task)
    return controlled_grounding_task()


def _request_fingerprint(
    *,
    provider: str,
    model_id: str,
    model_fingerprint: str,
    task_id: str,
    sample_index: int,
) -> str:
    payload = json.dumps(
        {
            "provider": provider,
            "model_id": model_id,
            "model_fingerprint": model_fingerprint,
            "task_id": task_id,
            "sample_index": sample_index,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def sanitize_provider_quality_payload(
    value: object,
    *,
    hidden_answer_tokens: Iterable[str] | None = None,
    key_hint: str | None = None,
) -> object:
    """Recursively sanitize evidence without preserving credentials or answers."""
    hidden_tokens = set(hidden_answer_tokens or ())
    normalized_key = str(key_hint or "").replace("-", "_").casefold()
    if normalized_key in HIDDEN_ANSWER_KEYS:
        return "[redacted_hidden_answer]"
    if key_hint and SECRET_KEY_RE.search(key_hint):
        return _redacted_secret(value)
    if isinstance(value, Mapping):
        return {
            str(key): sanitize_provider_quality_payload(
                item,
                hidden_answer_tokens=hidden_tokens,
                key_hint=str(key),
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            sanitize_provider_quality_payload(
                item,
                hidden_answer_tokens=hidden_tokens,
                key_hint=key_hint,
            )
            for item in value
        ]
    if isinstance(value, tuple):
        return [
            sanitize_provider_quality_payload(
                item,
                hidden_answer_tokens=hidden_tokens,
                key_hint=key_hint,
            )
            for item in value
        ]
    if isinstance(value, str):
        redacted = value
        for token in hidden_tokens:
            if token and token in redacted:
                redacted = redacted.replace(token, "[redacted_hidden_answer]")
        return redacted
    return value


def _build_entry(
    *,
    evidence_key: str,
    observations: list[ProviderModelQualityObservation],
    thresholds: ProviderModelQualityThresholds,
    hidden_answer_tokens: set[str],
) -> ProviderModelQualityEntry:
    observations = sorted(
        observations,
        key=lambda observation: (
            _ensure_aware_utc(observation.observed_at),
            observation.lane_id,
        ),
    )
    first = observations[0]
    metrics = _metrics(observations)
    drift_action, drift_reasons = _drift_decision(metrics, thresholds=thresholds)
    if metrics.system_confounded_sample_count:
        drift_reasons = sorted({*drift_reasons, "system_confounded_samples_excluded"})
        if metrics.decision_sample_count <= 0:
            drift_action = "require_review"
            drift_reasons = sorted({*drift_reasons, "controlled_evidence_bound_task_required"})
        elif drift_action == "approve":
            drift_action = "require_review"
    return ProviderModelQualityEntry(
        evidence_key=evidence_key,
        provider=first.provider,
        model_id=first.model_id,
        model_fingerprint=first.model_fingerprint,
        scenario_pack_ids=sorted({item.scenario_pack_id for item in observations}),
        evidence_lane_kinds=sorted(
            {item.lane_kind for item in observations},
            key=lambda item: (_LANE_KIND_ORDER.get(item, 99), item),
        ),
        first_observed_at=_ensure_aware_utc(observations[0].observed_at),
        last_observed_at=_ensure_aware_utc(observations[-1].observed_at),
        metrics=metrics,
        drift_action=drift_action,
        drift_reasons=drift_reasons,
        request_fingerprints=sorted(
            {
                item.request_fingerprint
                for item in observations
                if item.request_fingerprint is not None
            }
        ),
        sanitized_evidence_samples=[
            sanitize_provider_quality_payload(
                _observation_evidence_sample(item),
                hidden_answer_tokens=hidden_answer_tokens,
            )
            for item in observations[:MAX_RETAINED_EVIDENCE_SAMPLES]
            if item.raw_evidence or item.system_confounded
        ],
    )


def _metrics(
    observations: list[ProviderModelQualityObservation],
) -> ProviderModelQualityMetrics:
    count = len(observations)
    decision_observations = [item for item in observations if not item.system_confounded]
    decision_count = len(decision_observations)
    latencies = [item.latency_ms for item in decision_observations if item.latency_ms is not None]
    costs = [item.cost_usd for item in decision_observations if item.cost_usd is not None]
    context_pressures = [
        item.context_pressure for item in decision_observations if item.context_pressure is not None
    ]
    selected_quality = [
        item.selected_variant_quality
        for item in decision_observations
        if item.selected_variant_quality is not None
    ]
    return ProviderModelQualityMetrics(
        sample_count=count,
        decision_sample_count=decision_count,
        simulated_sample_count=sum(1 for item in observations if item.lane_kind == "simulated"),
        quarantined_live_sample_count=sum(
            1 for item in observations if item.lane_kind == "quarantined_live" or item.quarantined
        ),
        system_confounded_sample_count=sum(1 for item in observations if item.system_confounded),
        schema_failure_rate=_rate(
            sum(1 for item in decision_observations if not item.schema_valid),
            decision_count,
        ),
        healing_count=sum(item.healing_count for item in decision_observations),
        healing_count_avg=_rate(
            sum(item.healing_count for item in decision_observations),
            decision_count,
        ),
        json_validity_rate=_rate(
            sum(1 for item in decision_observations if item.json_valid),
            decision_count,
        ),
        tool_call_validity_rate=_rate(
            sum(1 for item in decision_observations if item.tool_call_valid),
            decision_count,
        ),
        grounding_failure_rate=_rate(
            sum(1 for item in decision_observations if not item.grounding_valid),
            decision_count,
        ),
        citation_faithfulness_failure_rate=_rate(
            sum(1 for item in decision_observations if not item.citation_faithfulness_valid),
            decision_count,
        ),
        disagreement_rate=_rate(
            sum(1 for item in decision_observations if item.disagreement_detected),
            decision_count,
        ),
        latency_ms_avg=_avg(latencies),
        latency_ms_p50=_round_float(median(latencies)) if latencies else None,
        latency_ms_p95=_percentile(latencies, 0.95),
        cost_usd_total=_round_float(sum(costs)) if costs else 0.0,
        cost_usd_avg=_avg(costs),
        context_pressure_avg=_avg(context_pressures),
        context_pressure_max=(_round_float(max(context_pressures)) if context_pressures else None),
        provider_error_rate=_rate(
            sum(1 for item in decision_observations if item.provider_error_code),
            decision_count,
        ),
        refusal_rate=_rate(
            sum(1 for item in decision_observations if item.refusal_detected),
            decision_count,
        ),
        degradation_rate=_rate(
            sum(1 for item in decision_observations if item.degradation_behavior),
            decision_count,
        ),
        selected_variant_quality_avg=_avg(selected_quality),
        selected_variant_quality_min=(
            _round_float(min(selected_quality)) if selected_quality else None
        ),
    )


def _drift_decision(
    metrics: ProviderModelQualityMetrics,
    *,
    thresholds: ProviderModelQualityThresholds,
) -> tuple[str, list[str]]:
    demote_reasons: list[str] = []
    review_reasons: list[str] = []
    _append_if(
        demote_reasons,
        "schema_failure_rate",
        metrics.schema_failure_rate >= thresholds.demote_schema_failure_rate,
    )
    _append_if(
        demote_reasons,
        "grounding_failure_rate",
        metrics.grounding_failure_rate >= thresholds.demote_grounding_failure_rate,
    )
    _append_if(
        demote_reasons,
        "citation_faithfulness_failure_rate",
        metrics.citation_faithfulness_failure_rate
        >= thresholds.demote_citation_faithfulness_failure_rate,
    )
    _append_if(
        demote_reasons,
        "disagreement_rate",
        metrics.disagreement_rate >= thresholds.demote_disagreement_rate,
    )
    _append_if(
        demote_reasons,
        "provider_error_rate",
        metrics.provider_error_rate >= thresholds.block_provider_error_rate,
    )
    if metrics.context_pressure_max is not None:
        _append_if(
            demote_reasons,
            "context_pressure",
            metrics.context_pressure_max >= thresholds.block_context_pressure,
        )
    if metrics.selected_variant_quality_avg is not None:
        _append_if(
            demote_reasons,
            "selected_variant_quality",
            metrics.selected_variant_quality_avg < thresholds.demote_selected_variant_quality,
        )

    if demote_reasons:
        return "demote", sorted(set(demote_reasons))

    _append_if(
        review_reasons,
        "schema_failure_rate",
        metrics.schema_failure_rate >= thresholds.review_schema_failure_rate,
    )
    _append_if(
        review_reasons,
        "grounding_failure_rate",
        metrics.grounding_failure_rate >= thresholds.review_grounding_failure_rate,
    )
    _append_if(
        review_reasons,
        "citation_faithfulness_failure_rate",
        metrics.citation_faithfulness_failure_rate
        >= thresholds.review_citation_faithfulness_failure_rate,
    )
    _append_if(
        review_reasons,
        "disagreement_rate",
        metrics.disagreement_rate >= thresholds.review_disagreement_rate,
    )
    _append_if(
        review_reasons,
        "provider_error_rate",
        metrics.provider_error_rate >= thresholds.review_provider_error_rate,
    )
    if metrics.context_pressure_max is not None:
        _append_if(
            review_reasons,
            "context_pressure",
            metrics.context_pressure_max >= thresholds.review_context_pressure,
        )
    if metrics.selected_variant_quality_avg is not None:
        _append_if(
            review_reasons,
            "selected_variant_quality",
            metrics.selected_variant_quality_avg < thresholds.review_selected_variant_quality,
        )
    if review_reasons:
        return "require_review", sorted(set(review_reasons))
    return "approve", []


def _review_default_model_choice(
    choice: DefaultProductionModelChoice,
    *,
    entry_index: dict[str, ProviderModelQualityEntry],
    generated_at: datetime,
    max_evidence_age_days: int,
) -> DefaultModelQualityReview:
    evidence_key = provider_model_evidence_key(
        provider=choice.provider,
        model_id=choice.model_id,
        model_fingerprint=choice.model_fingerprint,
    )
    entry = entry_index.get(evidence_key)
    if entry is None:
        return DefaultModelQualityReview(
            provider=choice.provider,
            model_id=choice.model_id,
            model_fingerprint=choice.model_fingerprint,
            usage=choice.usage,
            evidence_key=evidence_key,
            action="block_production_approval",
            reasons=["quality_evidence_missing"],
        )

    stale_cutoff = generated_at - timedelta(days=max(0, max_evidence_age_days))
    if entry.last_observed_at < stale_cutoff:
        return DefaultModelQualityReview(
            provider=choice.provider,
            model_id=choice.model_id,
            model_fingerprint=choice.model_fingerprint,
            usage=choice.usage,
            evidence_key=evidence_key,
            action="block_production_approval",
            reasons=["quality_evidence_stale"],
            last_observed_at=entry.last_observed_at,
        )

    return DefaultModelQualityReview(
        provider=choice.provider,
        model_id=choice.model_id,
        model_fingerprint=choice.model_fingerprint,
        usage=choice.usage,
        evidence_key=evidence_key,
        action=entry.drift_action,
        reasons=list(entry.drift_reasons),
        last_observed_at=entry.last_observed_at,
    )


def _ledger_summary(
    *,
    observations: list[ProviderModelQualityObservation],
    entries: list[ProviderModelQualityEntry],
    reviews: list[DefaultModelQualityReview],
) -> dict[str, Any]:
    review_actions = {review.action for review in reviews}
    entry_actions = {entry.drift_action for entry in entries}
    if (
        "block_production_approval" in review_actions
        or "demote" in review_actions
        or "demote" in entry_actions
    ):
        status = "fail"
    elif "require_review" in review_actions or "require_review" in entry_actions:
        status = "warn"
    else:
        status = "pass"
    return {
        "status": status,
        "observation_count": len(observations),
        "decision_observation_count": sum(1 for item in observations if not item.system_confounded),
        "system_confounded_observations": sum(1 for item in observations if item.system_confounded),
        "entry_count": len(entries),
        "simulated_observations": sum(1 for item in observations if item.lane_kind == "simulated"),
        "quarantined_live_observations": sum(
            1 for item in observations if item.lane_kind == "quarantined_live" or item.quarantined
        ),
        "default_model_review_count": len(reviews),
        "default_model_actions": sorted(review_actions),
        "entry_actions": sorted(entry_actions),
    }


def _observation_evidence_sample(
    observation: ProviderModelQualityObservation,
) -> dict[str, Any]:
    sample = dict(observation.raw_evidence or {})
    if observation.system_confounded:
        sample["system_confounded"] = True
        sample["confounding_signal"] = (
            observation.confounding_signal or "upstream_evidence_spine_incomplete"
        )
        sample["upstream_spine_blocker_refs"] = list(observation.upstream_spine_blocker_refs)
    return sample


def _ledger_ref(ledger: ProviderModelQualityLedger) -> str:
    payload = ledger.model_dump(mode="json", exclude={"provider_model_quality_ledger_ref"})
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _rate(numerator: float, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return _round_float(numerator / denominator)


def _avg(values: list[float]) -> float | None:
    if not values:
        return None
    return _round_float(sum(values) / len(values))


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, round((len(ordered) - 1) * percentile)))
    return _round_float(ordered[index])


def _round_float(value: float) -> float:
    return round(float(value), 6)


def _append_if(items: list[str], value: str, condition: bool) -> None:
    if condition:
        items.append(value)


def _clean_text(value: object, *, fallback: str) -> str:
    text = str(value or "").strip()
    if not text:
        return fallback
    if any(char in text for char in "\r\n\t"):
        return fallback
    lowered = text.casefold()
    if SECRET_KEY_RE.search(text) or lowered.startswith(("sk-", "bearer ")):
        return fallback
    return text[:256]


def _safe_key_part(value: str) -> str:
    text = _clean_text(value, fallback="unknown")
    return text.replace("|", "_").replace("\n", "_").replace("\r", "_")


def _ensure_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _redacted_secret(value: object) -> dict[str, object]:
    if value in (None, "", [], {}):
        return {"present": False}
    return {
        "present": True,
        "fingerprint": "sha256:" + hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12],
    }


__all__ = [
    "CONTROLLED_GROUNDING_TASK_ID",
    "DEFAULT_CONTROLLED_GROUNDING_SCENARIO_PACK_ID",
    "MIN_CONTROLLED_GROUNDING_SAMPLES_PER_MODEL",
    "SCHEMA_VERSION",
    "ControlledGroundingTask",
    "ControlledProviderModelComparison",
    "ControlledProviderModelComparisonRow",
    "DefaultModelQualityReview",
    "DefaultProductionModelChoice",
    "ProviderModelComparison",
    "ProviderModelComparisonRow",
    "ProviderModelQualityEntry",
    "ProviderModelQualityLedger",
    "ProviderModelQualityMetrics",
    "ProviderModelQualityObservation",
    "ProviderModelQualityThresholds",
    "build_controlled_grounding_observation",
    "build_controlled_provider_model_comparison",
    "build_provider_model_quality_ledger",
    "compare_provider_models",
    "controlled_grounding_task",
    "provider_model_evidence_key",
    "sanitize_provider_quality_payload",
]
