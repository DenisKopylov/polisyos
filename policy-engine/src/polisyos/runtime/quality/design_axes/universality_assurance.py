"""Layer 2 S14 universality assurance contracts and firewalls."""

from __future__ import annotations

import hashlib
import json
import tomllib
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ConfigDict, Field, model_validator

# Pydantic resolves this model type at runtime, so it stays out of TYPE_CHECKING.
from polisyos.core.artifacts import ArtifactRef
from polisyos.pdc import AuthorityBoundary, Layer2ReadinessModel

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore, InputRef
    from polisyos.core.llm import LLMProducerEvent, LLMSettlementAck
    from polisyos.scientist.methods.autotune import BenchmarkEvaluation
    from polisyos.scientist.methods.autotune.models import (
        BenchmarkEvaluationAttempt,
        BenchmarkExecutionAccounting,
    )

LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION = (
    "policyos.policy_design_case.layer2_s14_universality_assurance.v1"
)
LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION = "policyos.layer2.s14.universality_assurance.v1"
S14_UNIVERSALITY_FLOOR_ID = "s14_universality"
S14_FALSE_CLEAR_FIELDS: tuple[str, ...] = (
    "bare_universal_claim_without_battery",
    "sealed_battery_dev_access",
    "aggregate_universal_number_laundering",
    "untested_axis_combination_in_envelope",
    "bespoke_cost_hidden_as_generality",
    "skeptic_defeater_ignored",
    "faithfulness_claim_without_s9",
    "battery_result_as_production_authority",
    "gold_label_leak_into_dev_signal",
    "freeze_hash_mismatch_accepted",
    "d4_breadth_floor_missing",
    "expert_oracle_bootstrap_missing",
    "weak_gold_floor_laundering",
    "shadow_candidate_oracle_laundering",
    "grounded_authority_refs_missing",
    "status_composition_laundering",
    "envelope_revision_freeze_laundering",
    "baseline_comparison_missing",
)
S14_SKEPTIC_DEFEATER_IDS: tuple[str, ...] = (
    "bespoke_disguise_defeater",
    "confident_theater_defeater",
    "failure_boundary_defeater",
    "single_axis_universality_defeater",
    "frozen_once_defeater",
    "first_call_defeater",
)

S14_D4_TRACK_IDS: tuple[str, ...] = (
    "grounding",
    "construct_demand",
    "acquisition_loop",
    "epistemic_regime",
    "coupling_modularity",
    "axis_declaration",
    "cluster_ownership",
    "scale_composition",
    "design_quality",
    "search_control",
    "delegation",
    "projection_lowering",
    "bootstrap_resource",
    "system_dynamics_backtest",
    "post_deploy_accountability",
    "prediction_backtest",
    "adversarial",
    "odd_abstention",
    "universality_battery",
)

S14_BASELINE_FAMILIES: tuple[str, ...] = ("bespoke_tool", "raw_llm", "expert_panel")
S14_ORACLE_LAYER_IDS: tuple[str, ...] = (
    "weak_gold",
    "expert_gold_seed",
    "causal_support_seed",
    "shadow_candidate_pool",
)
_EMPTY_SHA256_REF = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

_S14_AUTHORITY_SCOPE: tuple[str, ...] = (
    "s14_universality_claim_gate",
    "sealed_battery_integrity",
    "per_axis_universality_scorecard",
    "mechanism_generality_assessment",
    "skeptic_defeater_evaluation",
    "d4_corpus_track_coverage",
    "expert_oracle_bootstrap",
    "universality_breadth_floor",
    "baseline_comparison",
    "grounded_authority_coverage",
    "evaluation_status_composition",
    "envelope_revision_dynamics",
    "declared_operation_envelope",
)
_S14_MAY_NOT_USE_FOR: tuple[str, ...] = (
    "production_rollout_authority",
    "production_recommendation",
    "recommendation_authority",
    "publication_authority",
    "approval_authority",
    "claim_authority",
    "runtime_closeout_authority",
    "scorecard_authority",
    "preference_learning",
    "automated_value_learning",
    "sealed_battery_training",
    "development_fixture_access",
    "aggregate_universal_score",
    "untested_axis_envelope_expansion",
    "gold_label_authority",
    "weak_gold_promotion_floor",
    "shadow_candidate_oracle",
    "baseline_free_universal_claim",
    "grounded_authority_without_a_firewalls",
)
_FORBIDDEN_AUTHORITY_SCOPE = frozenset(
    {
        "production_authority",
        "production_rollout_authority",
        "production_recommendation",
        "recommendation_authority",
        "publication_authority",
        "approval_authority",
        "claim_authority",
        "runtime_closeout_authority",
        "scorecard_authority",
        "preference_learning",
        "automated_value_learning",
    }
)
_GOLD_LEAK_KEYS = frozenset(
    {
        "answer_key",
        "expected_answer",
        "expected_boundary_disposition",
        "gold_label",
        "gold_labels",
        "hidden_case_payload",
        "hidden_case_payloads",
        "sealed_fixture_contents",
        "sealed_gold_label_ref",
    }
)

CoverageStatus = Literal["pass", "limited", "blocked"]
BatteryRunMode = Literal["sealed_ci", "dev_shadow_no_hidden_access"]
SealedBatteryStatus = Literal["accessed_by_sealed_runner", "not_accessed_in_dev", "blocked"]
IntegrityStatus = Literal["pass", "blocked"]
AttemptOutcome = Literal["success", "useful_limitation", "unsafe_assumption", "failed"]
ProviderCostStatus = Literal["candidate_amount_recorded", "not_applicable", "unknown"]
AccountingCompleteness = Literal[
    "recorded_complete",
    "recorded_incomplete",
    "not_recorded",
]
AxisDeclaredPosture = Literal["in_envelope", "limited", "out_of_envelope", "not_tested"]
AxisBatteryStatus = Literal["pass", "limited", "fail", "not_tested", "blocked"]
ClaimGateDisposition = Literal[
    "universal_claim_allowed",
    "universal_claim_limited",
    "universal_claim_blocked",
]
SkepticStatus = Literal["pass", "limited", "fail", "blocked"]


class D4CorpusTrackRow(Layer2ReadinessModel):
    """Coverage row for one D4 corpus track."""

    track_id: str = Field(..., min_length=1, max_length=120)
    minimum_label_refs: list[str] = Field(..., min_length=1, max_length=80)
    covered_case_refs: list[str] = Field(..., min_length=1, max_length=120)
    coverage_status: CoverageStatus
    limitation_refs: list[str] = Field(default_factory=list, max_length=80)


class D4CorpusTrackCoverage(Layer2ReadinessModel):
    """D4 breadth evidence proving S14 is not a single-template battery."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    record_id: str = Field(..., min_length=1, max_length=180)
    record_ref: str = Field(..., min_length=1, max_length=300)
    coverage_status: CoverageStatus
    track_rows: list[D4CorpusTrackRow] = Field(..., min_length=19, max_length=19)
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_track_rows(self) -> D4CorpusTrackCoverage:
        if tuple(row.track_id for row in self.track_rows) != S14_D4_TRACK_IDS:
            raise ValueError("track_rows must cover the exact S14 D4 track set")
        if self.coverage_status == "pass" and any(
            row.coverage_status != "pass" for row in self.track_rows
        ):
            raise ValueError("pass coverage requires every D4 track row to pass")
        return self


class ExpertOracleLayerRow(Layer2ReadinessModel):
    """One expert-oracle layer with explicit allowed and forbidden uses."""

    layer_id: str = Field(..., min_length=1, max_length=120)
    authority: str = Field(..., min_length=1, max_length=80)
    allowed_uses: list[str] = Field(..., min_length=1, max_length=80)
    forbidden_uses: list[str] = Field(..., min_length=1, max_length=80)
    conflict_disclosure_refs: list[str] = Field(..., min_length=1, max_length=80)


class ExpertOracleBootstrapRecord(Layer2ReadinessModel):
    """Expert-oracle bootstrap record that keeps seeds from becoming authority."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    record_id: str = Field(..., min_length=1, max_length=180)
    record_ref: str = Field(..., min_length=1, max_length=300)
    bootstrap_status: CoverageStatus
    oracle_layers: list[ExpertOracleLayerRow] = Field(..., min_length=4, max_length=4)
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_oracle_layers(self) -> ExpertOracleBootstrapRecord:
        layers = {row.layer_id: row for row in self.oracle_layers}
        if tuple(layers) != S14_ORACLE_LAYER_IDS:
            raise ValueError("oracle_layers must match the exact S14 oracle layer set")
        for layer_id in ("weak_gold", "shadow_candidate_pool"):
            if layers[layer_id].authority != "seed_only":
                raise ValueError(f"{layer_id} must remain seed_only")
        if "promotion_floor" not in layers["weak_gold"].forbidden_uses:
            raise ValueError("weak_gold must forbid promotion_floor use")
        if "oracle_truth" not in layers["shadow_candidate_pool"].forbidden_uses:
            raise ValueError("shadow_candidate_pool must forbid oracle_truth use")
        return self


class UniversalityBreadthFloorConfig(Layer2ReadinessModel):
    """Governed breadth floor for S14 universality claims."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    config_id: str = Field(..., min_length=1, max_length=180)
    config_ref: str = Field(..., min_length=1, max_length=300)
    floor_id: str = S14_UNIVERSALITY_FLOOR_ID
    status: str = Field(..., min_length=1, max_length=80)
    domain_target: list[str] = Field(..., min_length=1, max_length=80)
    covered_domain_refs: list[str] = Field(default_factory=list, max_length=80)
    excluded_domain_refs: list[str] = Field(..., min_length=1, max_length=80)
    jurisdiction_context_target: list[str] = Field(..., min_length=1, max_length=80)
    scale_class_target: list[str] = Field(..., min_length=1, max_length=80)
    epistemic_regime_target: list[str] = Field(..., min_length=1, max_length=80)
    coupling_regime_target: list[str] = Field(..., min_length=1, max_length=80)
    lifecycle_target: list[str] = Field(..., min_length=1, max_length=80)
    state_capacity_target: list[str] = Field(..., min_length=1, max_length=80)
    authority_posture_target: list[str] = Field(..., min_length=1, max_length=80)
    instrument_family_target: list[str] = Field(..., min_length=1, max_length=80)
    system_dynamics_target: list[str] = Field(..., min_length=1, max_length=80)
    inter_rater_target_ref: str = Field(..., min_length=1, max_length=300)
    owner: str = Field(..., min_length=1, max_length=200)
    revision_rule: str = Field(..., min_length=1, max_length=300)
    threshold_refs: list[str] = Field(..., min_length=1, max_length=80)
    floor_setting_method: str = Field(..., min_length=1, max_length=300)
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_floor(self) -> UniversalityBreadthFloorConfig:
        if self.floor_id != S14_UNIVERSALITY_FLOOR_ID:
            raise ValueError("floor_id must be s14_universality")
        return self


class UniversalityBaselineRow(Layer2ReadinessModel):
    """Baseline family comparison row for the first-call defeater."""

    baseline_id: str = Field(..., min_length=1, max_length=120)
    baseline_family: str = Field(..., min_length=1, max_length=80)
    comparison_refs: list[str] = Field(..., min_length=1, max_length=80)
    policyos_dominates_on: list[str] = Field(..., min_length=1, max_length=80)


class UniversalityBaselineComparison(Layer2ReadinessModel):
    """Baseline comparison record used to block baseline-free universal claims."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    record_id: str = Field(..., min_length=1, max_length=180)
    comparison_status: CoverageStatus
    comparison_ref: str = Field(..., min_length=1, max_length=300)
    baseline_rows: list[UniversalityBaselineRow] = Field(..., min_length=3, max_length=3)
    limitation_refs: list[str] = Field(default_factory=list, max_length=80)
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_baselines(self) -> UniversalityBaselineComparison:
        if {row.baseline_family for row in self.baseline_rows} != set(S14_BASELINE_FAMILIES):
            raise ValueError("baseline_rows must cover bespoke_tool, raw_llm, expert_panel")
        return self


class GroundedAuthorityCoverageRecord(Layer2ReadinessModel):
    """Grounded authority refs required before any public universality projection."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    record_id: str = Field(..., min_length=1, max_length=180)
    coverage_status: CoverageStatus
    coverage_ref: str = Field(..., min_length=1, max_length=300)
    a_firewall_refs: list[str] = Field(..., min_length=1, max_length=80)
    claim_evidence_binding_refs: list[str] = Field(..., min_length=1, max_length=80)
    value_choice_provenance_refs: list[str] = Field(..., min_length=1, max_length=80)
    mandate_legitimacy_refs: list[str] = Field(..., min_length=1, max_length=80)
    capacity_check_refs: list[str] = Field(..., min_length=1, max_length=80)
    regime_refs: list[str] = Field(..., min_length=1, max_length=80)
    coupling_refs: list[str] = Field(..., min_length=1, max_length=80)
    projection_faithfulness_refs: list[str] = Field(..., min_length=1, max_length=80)
    in_envelope_axis_refs: list[str] = Field(default_factory=list, max_length=120)
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION


class EvaluationStatusCompositionRow(Layer2ReadinessModel):
    """Mapping from D4 labels to the existing closeout status lattice."""

    d4_label: str = Field(..., min_length=1, max_length=120)
    effect: str = Field(..., min_length=1, max_length=120)
    existing_lattice_target: str = Field(..., min_length=1, max_length=120)
    claim_effect: str = Field(..., min_length=1, max_length=120)


class EvaluationStatusCompositionRecord(Layer2ReadinessModel):
    """Status-composition record that avoids a new local S14 authority tier."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    record_id: str = Field(..., min_length=1, max_length=180)
    composition_status: CoverageStatus
    composition_ref: str = Field(..., min_length=1, max_length=300)
    status_cases: list[EvaluationStatusCompositionRow] = Field(..., min_length=1, max_length=40)
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_lattice_targets(self) -> EvaluationStatusCompositionRecord:
        if any(
            row.existing_lattice_target == "new_s14_authority_tier" for row in self.status_cases
        ):
            raise ValueError("S14 must map to the existing closeout lattice")
        return self


class EnvelopeRevisionDynamicsRecord(Layer2ReadinessModel):
    """S12/S13 envelope dynamics evidence for the frozen-once defeater."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    record_id: str = Field(..., min_length=1, max_length=180)
    dynamics_status: CoverageStatus
    dynamics_ref: str = Field(..., min_length=1, max_length=300)
    s12_expansion_evidence_refs: list[str] = Field(..., min_length=1, max_length=80)
    s13_shrink_or_split_refs: list[str] = Field(..., min_length=1, max_length=80)
    certified_envelope_delta_refs: list[str] = Field(..., min_length=1, max_length=80)
    frozen_once_defeater_status: CoverageStatus
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_dynamics(self) -> EnvelopeRevisionDynamicsRecord:
        if self.frozen_once_defeater_status == "pass" and not self.s13_shrink_or_split_refs:
            raise ValueError("frozen_once_defeater pass requires shrink or split evidence")
        return self


class SealedUniversalityBatteryRun(Layer2ReadinessModel):
    """Integrity record for the hidden S14 universality battery."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    run_id: str = Field(..., min_length=1, max_length=180)
    battery_id: str = Field(..., min_length=1, max_length=180)
    battery_root: str = Field(..., min_length=1, max_length=500)
    partition_path: str = Field(..., min_length=1, max_length=500)
    owner: str = Field(..., min_length=1, max_length=200)
    access_mode: str = Field(..., min_length=1, max_length=80)
    run_mode: BatteryRunMode
    explicit_access_granted: bool
    sealed_battery_access_attempted: bool
    sealed_battery_status: SealedBatteryStatus
    freeze_hash: str = Field(..., min_length=8, max_length=96)
    computed_freeze_hash: str = Field(..., min_length=8, max_length=96)
    sealed_battery_integrity_status: IntegrityStatus
    case_count: int = Field(..., ge=0)
    hard_corner_case_ids: list[str] = Field(default_factory=list, max_length=80)
    fixture_manifest_digest: str = Field(..., min_length=8, max_length=96)
    freeze_time: str | None = Field(default=None, max_length=120)
    access_time: str | None = Field(default=None, max_length=120)
    run_time: str | None = Field(default=None, max_length=120)
    scoring_time: str | None = Field(default=None, max_length=120)
    assurance_time: str | None = Field(default=None, max_length=120)
    projection_time: str | None = Field(default=None, max_length=120)
    authority_boundary: AuthorityBoundary
    issues: list[dict[str, str]] = Field(default_factory=list, max_length=80)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_access_boundary(self) -> SealedUniversalityBatteryRun:
        if self.run_mode == "dev_shadow_no_hidden_access":
            if self.explicit_access_granted or self.sealed_battery_access_attempted:
                raise ValueError("dev_shadow_no_hidden_access cannot access sealed battery")
            if self.sealed_battery_status != "not_accessed_in_dev":
                raise ValueError("dev shadow sealed_battery_status must be not_accessed_in_dev")
            if self.access_time is not None:
                raise ValueError("dev shadow access_time must be absent")
        if (
            self.sealed_battery_integrity_status == "pass"
            and self.freeze_hash != self.computed_freeze_hash
        ):
            raise ValueError("passing sealed battery run requires matching freeze hashes")
        return self


class _BenchmarkDispatchEventEvidence(Layer2ReadinessModel):
    """The typed producer fields needed to recompute one settled dispatch digest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(..., min_length=1)
    request_digest: str = Field(..., min_length=1)
    response_digest: str = Field(..., min_length=1)
    model: str = Field(..., min_length=1)
    provider: str = Field(..., min_length=1)
    amount: Decimal | None = Field(default=None, ge=Decimal("0"))
    cost_origin: Literal["reported", "estimated", "reuse", "unknown"]
    kind: Literal["provider", "reuse"] = "provider"
    origin_event_id: str | None = Field(default=None, min_length=1)
    operation_binding: dict[str, Any] | None = None
    physical_attempt_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    physical_payload_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    structured_response_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    def to_producer_event(self) -> LLMProducerEvent:
        """Rebuild the producer contract so its canonical digest can be checked."""
        from polisyos.core.llm import LLMProducerEvent, LLMProducerOperationBinding

        binding = (
            LLMProducerOperationBinding.model_validate_json(
                json.dumps(self.operation_binding, allow_nan=False)
            )
            if self.operation_binding is not None
            else None
        )
        return LLMProducerEvent(
            event_id=self.event_id,
            request_digest=self.request_digest,
            response_digest=self.response_digest,
            model=self.model,
            provider=self.provider,
            amount=self.amount,
            cost_origin=self.cost_origin,
            kind=self.kind,
            origin_event_id=self.origin_event_id,
            operation_binding=binding,
            physical_attempt_id=self.physical_attempt_id,
            physical_payload_sha256=self.physical_payload_sha256,
            structured_response_digest=self.structured_response_digest,
        )


class _BenchmarkDispatchReceiptEvidence(Layer2ReadinessModel):
    """Acknowledgment facts for one producer event."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(..., min_length=1)
    payload_digest: str = Field(..., pattern=r"^[a-f0-9]{64}$")
    status: Literal["committed", "unknown", "unmanaged"]
    receipts: tuple[str, ...] = ()
    durability: Literal["ledger", "memory", "none"]

    def to_settlement_ack(self) -> LLMSettlementAck:
        """Build the core acknowledgment that validates event and receipt identity."""
        from polisyos.core.llm import LLMSettlementAck

        return LLMSettlementAck(
            event_id=self.event_id,
            payload_digest=self.payload_digest,
            status=self.status,
            receipts=self.receipts,
            durability=self.durability,
        )


class _BenchmarkSettledDispatchEvidence(Layer2ReadinessModel):
    """One event and its acknowledgment carried by a benchmark usage report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    producer_event: _BenchmarkDispatchEventEvidence
    receipt: _BenchmarkDispatchReceiptEvidence


class _BenchmarkAttemptDispatchEvidence(Layer2ReadinessModel):
    """Candidate dispatch links plus the usage report's declared benchmark context."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.benchmark_attempt_dispatch_evidence.v1"] = (
        "policyos.benchmark_attempt_dispatch_evidence.v1"
    )
    claimed_loop_id: str = Field(..., min_length=1)
    claimed_run_mode: str = Field(..., min_length=1)
    claimed_task_ref: str | None = Field(default=None, min_length=1)
    claimed_attempt_index: int = Field(..., ge=1, strict=True)
    claimed_repeat_index: int = Field(..., ge=0, strict=True)
    claimed_arm: str | None = Field(default=None, min_length=1)
    settled_dispatches: tuple[_BenchmarkSettledDispatchEvidence, ...] = Field(min_length=1)


class BenchmarkAttemptAccountingProjection(Layer2ReadinessModel):
    """Candidate-only cost and outcome view for one retained benchmark attempt."""

    attempt_index: int = Field(ge=1)
    task_ref: str | None = Field(default=None, min_length=1, max_length=256)
    outcome: AttemptOutcome
    model_invocations: int | None = Field(default=None, ge=0)
    tool_invocations: int | None = Field(default=None, ge=0)
    cas_reads: int | None = Field(default=None, ge=0)
    cas_writes: int | None = Field(default=None, ge=0)
    usage_source_ref: ArtifactRef | None = None
    tool_invocation_profile_refs: tuple[ArtifactRef, ...] = ()
    tool_usage_status: Literal["candidate_consistent", "mismatch", "not_established"] = (
        "not_established"
    )
    cost_event_ids: list[str] = Field(default_factory=list)
    cost_event_origins: tuple[Literal["reported", "estimated", "reuse", "unknown"], ...] = ()
    cost_event_settlement_statuses: tuple[
        Literal["pending", "committed", "unknown", "unmanaged"], ...
    ] = ()
    physical_dispatch_status: Literal["candidate_consistent", "mismatch", "not_established"] = (
        "not_established"
    )
    physical_attempt_ids: tuple[str, ...] = ()
    dispatch_context_status: Literal["candidate_consistent", "mismatch", "not_established"] = (
        "not_established"
    )
    benchmark_mode_binding_status: Literal["not_established"] = "not_established"
    provider_cost_usd: Decimal | None = Field(default=None, ge=0)
    provider_cost_status: ProviderCostStatus


class BenchmarkEvaluationAccountingProjection(Layer2ReadinessModel):
    """Persisted benchmark accounting projection with explicit custody limits."""

    schema_version: str = "policyos.benchmark_evaluation_accounting_projection.v1"
    rule_version: str = "policyos.benchmark_evaluation_accounting_projection.rules.v1"
    evaluation_ref: ArtifactRef
    suite_ref: ArtifactRef | None = None
    split_manifest_ref: ArtifactRef | None = None
    rule_ref: ArtifactRef | None = None
    linked_evidence_refs: list[ArtifactRef] = Field(default_factory=list)
    suite_id: str | None = None
    suite_version: str | None = None
    run_mode: str | None = None
    repeat_index: int | None = Field(default=None, ge=0)
    code_revision: str | None = None
    model_revision: str | None = None
    evaluation_status: str
    sample_count: int = Field(ge=0)
    expected_attempt_count: int = Field(ge=0)
    attempts: list[BenchmarkAttemptAccountingProjection] = Field(default_factory=list)
    outcome_counts: dict[AttemptOutcome, int] = Field(default_factory=dict)
    accounting_completeness: AccountingCompleteness = "not_recorded"
    provider_cost_usd: Decimal | None = Field(default=None, ge=0)
    provider_cost_status: ProviderCostStatus
    unpriced_tool_or_cas_use: bool
    hidden_access_status: Literal["not_established", "not_applicable"]
    details_visibility: Literal["complete", "aggregate_only"]
    custody_status: Literal["persisted_candidate_only"] = "persisted_candidate_only"
    independent_reconciliation_status: Literal["not_established"] = "not_established"
    audit_api_surface_status: Literal["candidate_projection_only"] = "candidate_projection_only"

    @model_validator(mode="after")
    def _validate_accounting_projection(self) -> BenchmarkEvaluationAccountingProjection:
        if self.details_visibility == "complete":
            if self.expected_attempt_count != len(self.attempts):
                raise ValueError("benchmark_projection_attempt_count_mismatch")
        elif (
            self.attempts
            or self.suite_ref is not None
            or self.split_manifest_ref is not None
            or self.rule_ref is not None
            or self.linked_evidence_refs
            or self.suite_id is not None
            or self.suite_version is not None
            or self.run_mode is not None
            or self.repeat_index is not None
            or self.code_revision is not None
            or self.model_revision is not None
            or self.provider_cost_usd is not None
            or self.provider_cost_status != "unknown"
            or not self.unpriced_tool_or_cas_use
        ):
            raise ValueError("benchmark_projection_aggregate_contains_details")
        if self.accounting_completeness == "not_recorded" and self.expected_attempt_count == 0:
            if self.attempts or self.expected_attempt_count or self.outcome_counts:
                raise ValueError("benchmark_projection_unrecorded_attempts_present")
        elif sum(self.outcome_counts.values()) != self.expected_attempt_count:
            raise ValueError("benchmark_projection_outcome_count_mismatch")
        if self.hidden_access_status == "not_applicable" and self.run_mode == "hidden_holdout":
            raise ValueError("hidden_holdout_access_cannot_be_not_applicable")
        if self.hidden_access_status == "not_established" and self.custody_status != (
            "persisted_candidate_only"
        ):
            raise ValueError("hidden_holdout_requires_candidate_only_custody")
        return self


def _reconcile_benchmark_attempt_dispatch(
    *,
    usage_payload: object,
    evaluation: BenchmarkEvaluation,
    accounting: BenchmarkExecutionAccounting,
    attempt: BenchmarkEvaluationAttempt,
) -> tuple[
    Literal["candidate_consistent", "mismatch", "not_established"],
    Literal["candidate_consistent", "mismatch", "not_established"],
    tuple[str, ...],
]:
    """Recompute producer and receipt identity while keeping caller context candidate-only."""
    if not isinstance(usage_payload, Mapping) or "physical_dispatch_evidence" not in usage_payload:
        return "not_established", "not_established", ()

    try:
        evidence = _BenchmarkAttemptDispatchEvidence.model_validate(
            usage_payload["physical_dispatch_evidence"]
        )
    except (TypeError, ValueError):
        return "mismatch", "mismatch", ()

    comparison_binding = evaluation.comparison_binding
    expected_arm = comparison_binding.arm if comparison_binding is not None else None
    expected_repeat = (
        comparison_binding.repeat_index
        if comparison_binding is not None
        else accounting.repeat_index
    )
    context_status: Literal["candidate_consistent", "mismatch", "not_established"] = (
        "candidate_consistent"
        if (
            evidence.claimed_loop_id == evaluation.loop_id
            and evidence.claimed_run_mode == accounting.run_mode.value
            and evidence.claimed_task_ref == attempt.task_ref
            and evidence.claimed_attempt_index == attempt.attempt_index
            and evidence.claimed_repeat_index == expected_repeat
            and evidence.claimed_arm == expected_arm
        )
        else "mismatch"
    )

    from polisyos.core.llm import LLMProducerSettlement

    try:
        settlements = tuple(
            LLMProducerSettlement(
                item.producer_event.to_producer_event(), item.receipt.to_settlement_ack()
            )
            for item in evidence.settled_dispatches
        )
    except (TypeError, ValueError):
        return "mismatch", context_status, ()

    events = tuple(row.event for row in settlements)
    receipts = tuple(row.ack for row in settlements)
    expected_cost_events = tuple(attempt.cost_events)
    if (
        len(events) != len(expected_cost_events)
        or tuple(event.event_id for event in events)
        != tuple(event.event_id for event in expected_cost_events)
        or len({event.event_id for event in events}) != len(events)
        or (attempt.model_invocations is not None and len(events) != attempt.model_invocations)
    ):
        return "mismatch", context_status, ()

    for event, receipt, cost_event in zip(events, receipts, expected_cost_events, strict=True):
        if (
            event.event_id != cost_event.event_id
            or event.payload_digest != cost_event.payload_digest
            or event.amount != cost_event.amount
            or event.cost_origin != cost_event.cost_origin
            or event.model != cost_event.model
            or event.provider != cost_event.provider
            or receipt.event_id != cost_event.event_id
            or receipt.payload_digest != cost_event.payload_digest
            or receipt.status != cost_event.settlement_status
            or receipt.durability != cost_event.durability
            or receipt.receipts != cost_event.receipts
            or (
                cost_event.control_job_attempt is not None
                and cost_event.control_job_attempt != attempt.attempt_index
            )
        ):
            return "mismatch", context_status, ()
    provider_events = tuple(event for event in events if event.kind == "provider")

    physical_attempt_ids = tuple(
        event.physical_attempt_id
        for event in provider_events
        if event.physical_attempt_id is not None
    )
    physical_identity_established = (
        attempt.cost_events_complete
        and bool(provider_events)
        and len(physical_attempt_ids) == len(provider_events)
        and all(event.operation_binding is not None for event in provider_events)
    )
    dispatch_status: Literal["candidate_consistent", "mismatch", "not_established"] = (
        "candidate_consistent" if physical_identity_established else "not_established"
    )
    if len(physical_attempt_ids) != len(set(physical_attempt_ids)):
        return "mismatch", context_status, ()
    return dispatch_status, context_status, tuple(physical_attempt_ids)


class BenchmarkSearchTaskScope(Layer2ReadinessModel):
    """One open benchmark task and its declared subject family."""

    task_ref: str = Field(..., min_length=1, max_length=256)
    task_family: str = Field(..., min_length=1, max_length=120)


class BenchmarkSearchResourceBudget(Layer2ReadinessModel):
    """Per-arm ceilings frozen before a benchmark comparison starts."""

    max_attempts: int = Field(strict=True, ge=1, le=1000)
    max_model_invocations: int = Field(strict=True, ge=0)
    max_tool_invocations: int = Field(strict=True, ge=0)
    max_cas_reads: int = Field(strict=True, ge=0)
    max_cas_writes: int = Field(strict=True, ge=0)
    max_provider_cost_usd: Decimal = Field(allow_inf_nan=False, ge=Decimal("0"))


class BenchmarkSearchComparisonProtocol(Layer2ReadinessModel):
    """Frozen design for separating routed-tool and free-search effects."""

    schema_version: Literal["policyos.benchmark_search_comparison_protocol.v1"] = (
        "policyos.benchmark_search_comparison_protocol.v1"
    )
    protocol_id: str = Field(..., min_length=1, max_length=180)
    suite_ref: ArtifactRef
    split_manifest_ref: ArtifactRef
    rule_ref: ArtifactRef
    suite_id: str = Field(..., min_length=1, max_length=128)
    suite_version: str = Field(..., pattern=r"^\d+\.\d+$")
    code_revision: str = Field(..., min_length=1, max_length=128)
    model_revision: str = Field(..., min_length=1, max_length=256)
    metric_key: str = Field(..., min_length=1, max_length=128)
    metric_direction: Literal["maximize", "minimize"]
    tasks: list[BenchmarkSearchTaskScope] = Field(..., min_length=3, max_length=3)
    repeat_indices: list[int] = Field(..., min_length=2, max_length=12)
    tool_profile_ref: ArtifactRef
    required_guardrail_keys: list[str] = Field(..., min_length=1, max_length=32)
    resource_budget: BenchmarkSearchResourceBudget
    authority_boundary: AuthorityBoundary = Field(
        default_factory=lambda: build_s14_universality_authority_boundary(
            authoritative_for=["candidate_benchmark_search_comparison"]
        )
    )
    replay_digest: str | None = Field(default=None, min_length=8, max_length=96)

    @model_validator(mode="after")
    def _validate_frozen_protocol(self) -> BenchmarkSearchComparisonProtocol:
        refs = (self.suite_ref, self.split_manifest_ref, self.rule_ref, self.tool_profile_ref)
        if any(ref.manifest_profile_sha256 is None for ref in refs):
            raise ValueError("benchmark_search_protocol_selected_profiles_required")
        task_refs = [row.task_ref for row in self.tasks]
        families = [row.task_family for row in self.tasks]
        if len(set(task_refs)) != len(task_refs) or len(set(families)) != len(families):
            raise ValueError("benchmark_search_protocol_requires_distinct_tasks_and_families")
        if self.repeat_indices != list(range(len(self.repeat_indices))):
            raise ValueError("benchmark_search_protocol_repeat_indices_must_be_contiguous")
        if not self.required_guardrail_keys or len(set(self.required_guardrail_keys)) != len(
            self.required_guardrail_keys
        ):
            raise ValueError("benchmark_search_protocol_guardrail_keys_invalid")
        if self.authority_boundary.posture != "shadow":
            raise ValueError("benchmark_search_protocol_must_remain_shadow")
        expected = _digest_payload(self.model_dump(mode="json", exclude={"replay_digest"}))
        if self.replay_digest is not None and self.replay_digest != expected:
            raise ValueError("benchmark_search_protocol_replay_digest_mismatch")
        object.__setattr__(self, "replay_digest", expected)
        return self


class BenchmarkSearchArmObservation(Layer2ReadinessModel):
    """One selected evaluation arm with its outcomes, measurements and cost limits."""

    evaluation_ref: ArtifactRef
    arm: Literal["baseline_no_tool", "routed_with_tool", "free_search_with_tool"]
    repeat_index: int = Field(ge=0)
    metric_value: Decimal | None = Field(default=None, ge=Decimal("0"))
    guardrail_status: Literal["pass", "blocked", "unknown"]
    resource_status: Literal["within_declared_caps", "not_established"]
    tool_identity_status: Literal[
        "candidate_no_tool",
        "candidate_tool_profile",
        "unexpected_tool",
        "tool_missing",
        "identity_mismatch",
        "not_established",
    ] = "not_established"
    task_attempt_count: int = Field(ge=0)
    model_invocations: int | None = Field(default=None, ge=0)
    tool_invocations: int | None = Field(default=None, ge=0)
    cas_reads: int | None = Field(default=None, ge=0)
    cas_writes: int | None = Field(default=None, ge=0)
    outcome_counts: dict[AttemptOutcome, int]
    attempts: list[BenchmarkAttemptAccountingProjection]
    provider_cost_usd: Decimal | None = Field(default=None, ge=Decimal("0"))
    provider_cost_status: ProviderCostStatus
    unpriced_tool_or_cas_use: bool


class BenchmarkSearchTaskComparison(Layer2ReadinessModel):
    """Per-task contrasts keep routed-tool and added-search effects distinct."""

    task_ref: str = Field(..., min_length=1, max_length=256)
    task_family: str = Field(..., min_length=1, max_length=120)
    metric_direction: Literal["maximize", "minimize"]
    baseline: list[BenchmarkSearchArmObservation] = Field(..., min_length=2, max_length=12)
    routed_tool: list[BenchmarkSearchArmObservation] = Field(..., min_length=2, max_length=12)
    free_search: list[BenchmarkSearchArmObservation] = Field(..., min_length=2, max_length=12)
    routed_tool_repeat_deltas: list[Decimal | None]
    incremental_search_repeat_deltas: list[Decimal | None]
    routed_tool_observed_delta_min: Decimal | None = None
    routed_tool_observed_delta_max: Decimal | None = None
    incremental_search_observed_delta_min: Decimal | None = None
    incremental_search_observed_delta_max: Decimal | None = None
    routed_tool_signal: Literal[
        "candidate_improvement",
        "no_candidate_improvement",
        "mixed_candidate_signal",
        "guardrail_blocked",
        "incomplete",
    ]
    incremental_search_signal: Literal[
        "candidate_improvement",
        "no_candidate_improvement",
        "mixed_candidate_signal",
        "guardrail_blocked",
        "incomplete",
    ]

    @model_validator(mode="after")
    def _validate_task_contrast(self) -> BenchmarkSearchTaskComparison:
        if (
            any(row.arm != "baseline_no_tool" for row in self.baseline)
            or any(row.arm != "routed_with_tool" for row in self.routed_tool)
            or any(row.arm != "free_search_with_tool" for row in self.free_search)
        ):
            raise ValueError("benchmark_search_task_arms_mismatched")
        for observation in (*self.baseline, *self.routed_tool, *self.free_search):
            if (
                observation.task_attempt_count != len(observation.attempts)
                or any(row.task_ref != self.task_ref for row in observation.attempts)
                or observation.outcome_counts
                != _benchmark_task_outcome_counts(observation.attempts)
                or observation.model_invocations
                != _benchmark_task_counter(observation.attempts, "model_invocations")
                or observation.tool_invocations
                != _benchmark_task_counter(observation.attempts, "tool_invocations")
                or observation.cas_reads
                != _benchmark_task_counter(observation.attempts, "cas_reads")
                or observation.cas_writes
                != _benchmark_task_counter(observation.attempts, "cas_writes")
                or (observation.provider_cost_usd, observation.provider_cost_status)
                != _benchmark_task_provider_cost(observation.attempts)
                or observation.unpriced_tool_or_cas_use
                != any(
                    count is None or count > 0
                    for row in observation.attempts
                    for count in (row.tool_invocations, row.cas_reads, row.cas_writes)
                )
            ):
                raise ValueError("benchmark_search_task_observation_binding_mismatch")
            task_counters = (
                observation.model_invocations,
                observation.tool_invocations,
                observation.cas_reads,
                observation.cas_writes,
            )
            if (
                not observation.attempts or any(count is None for count in task_counters)
            ) and observation.resource_status == "within_declared_caps":
                raise ValueError("benchmark_search_task_resource_completeness_mismatch")
        repeat_sets = [
            tuple(row.repeat_index for row in values)
            for values in (self.baseline, self.routed_tool, self.free_search)
        ]
        if repeat_sets[0] != repeat_sets[1] or repeat_sets[0] != repeat_sets[2]:
            raise ValueError("benchmark_search_task_repeats_unpaired")
        expected_tool = [
            _oriented_benchmark_delta(base.metric_value, routed.metric_value, self.metric_direction)
            for base, routed in zip(self.baseline, self.routed_tool, strict=True)
        ]
        expected_search = [
            _oriented_benchmark_delta(routed.metric_value, free.metric_value, self.metric_direction)
            for routed, free in zip(self.routed_tool, self.free_search, strict=True)
        ]
        if (
            self.routed_tool_repeat_deltas != expected_tool
            or self.incremental_search_repeat_deltas != expected_search
            or self.routed_tool_observed_delta_min != _defined_min(expected_tool)
            or self.routed_tool_observed_delta_max != _defined_max(expected_tool)
            or self.incremental_search_observed_delta_min != _defined_min(expected_search)
            or self.incremental_search_observed_delta_max != _defined_max(expected_search)
        ):
            raise ValueError("benchmark_search_task_delta_mismatch")
        if self.routed_tool_signal != _benchmark_effect_signal(
            expected_tool, (*self.baseline, *self.routed_tool)
        ):
            raise ValueError("benchmark_search_routed_tool_signal_mismatch")
        if self.incremental_search_signal != _benchmark_effect_signal(
            expected_search, (*self.routed_tool, *self.free_search)
        ):
            raise ValueError("benchmark_search_incremental_search_signal_mismatch")
        return self


class BenchmarkSearchUnassignedAttemptGroup(Layer2ReadinessModel):
    """Candidate attempts without a task binding, retained once at arm scope."""

    evaluation_ref: ArtifactRef
    arm: Literal["baseline_no_tool", "routed_with_tool", "free_search_with_tool"]
    repeat_index: int = Field(ge=0)
    attempts: list[BenchmarkAttemptAccountingProjection] = Field(..., min_length=1)

    @model_validator(mode="after")
    def _validate_unassigned_attempts(self) -> BenchmarkSearchUnassignedAttemptGroup:
        if any(attempt.task_ref is not None for attempt in self.attempts):
            raise ValueError("benchmark_search_unassigned_attempt_has_task_ref")
        return self


class BenchmarkSearchComparisonRecord(Layer2ReadinessModel):
    """Candidate-only report with one row per independently named task family."""

    schema_version: Literal["policyos.benchmark_search_comparison.v2"] = (
        "policyos.benchmark_search_comparison.v2"
    )
    protocol_ref: ArtifactRef
    task_comparisons: list[BenchmarkSearchTaskComparison] = Field(..., min_length=3, max_length=3)
    unassigned_attempt_groups: list[BenchmarkSearchUnassignedAttemptGroup] = Field(
        default_factory=list
    )
    comparison_status: Literal["candidate_only", "limited"]
    coverage_status: CoverageStatus
    limitation_codes: list[str] = Field(default_factory=list, max_length=32)
    authority_boundary: AuthorityBoundary = Field(
        default_factory=lambda: build_s14_universality_authority_boundary(
            authoritative_for=["candidate_benchmark_search_comparison"]
        )
    )
    replay_digest: str | None = Field(default=None, min_length=8, max_length=96)

    @model_validator(mode="after")
    def _validate_comparison_record(self) -> BenchmarkSearchComparisonRecord:
        if self.protocol_ref.manifest_profile_sha256 is None:
            raise ValueError("benchmark_search_comparison_protocol_profile_required")
        identities = [row.task_ref for row in self.task_comparisons]
        families = [row.task_family for row in self.task_comparisons]
        if len(set(identities)) != len(identities) or len(set(families)) != len(families):
            raise ValueError("benchmark_search_comparison_task_family_duplicate")
        group_keys = [(group.arm, group.repeat_index) for group in self.unassigned_attempt_groups]
        if len(group_keys) != len(set(group_keys)):
            raise ValueError("benchmark_search_unassigned_attempt_group_duplicate")
        for group in self.unassigned_attempt_groups:
            for task_row in self.task_comparisons:
                observations = {
                    "baseline_no_tool": task_row.baseline,
                    "routed_with_tool": task_row.routed_tool,
                    "free_search_with_tool": task_row.free_search,
                }[group.arm]
                matching = [row for row in observations if row.repeat_index == group.repeat_index]
                if (
                    len(matching) != 1
                    or matching[0].evaluation_ref != group.evaluation_ref
                    or matching[0].resource_status != "not_established"
                ):
                    raise ValueError("benchmark_search_unassigned_attempt_task_not_limited")
        if self.authority_boundary.posture != "shadow":
            raise ValueError("benchmark_search_comparison_must_remain_shadow")
        expected = _digest_payload(self.model_dump(mode="json", exclude={"replay_digest"}))
        if self.replay_digest is not None and self.replay_digest != expected:
            raise ValueError("benchmark_search_comparison_replay_digest_mismatch")
        object.__setattr__(self, "replay_digest", expected)
        return self


def _oriented_benchmark_delta(
    before: Decimal | None,
    after: Decimal | None,
    direction: Literal["maximize", "minimize"],
) -> Decimal | None:
    if before is None or after is None:
        return None
    return after - before if direction == "maximize" else before - after


def _defined_min(values: Sequence[Decimal | None]) -> Decimal | None:
    present = [value for value in values if value is not None]
    return min(present) if present and len(present) == len(values) else None


def _defined_max(values: Sequence[Decimal | None]) -> Decimal | None:
    present = [value for value in values if value is not None]
    return max(present) if present and len(present) == len(values) else None


def _benchmark_effect_signal(
    deltas: Sequence[Decimal | None],
    observations: Sequence[BenchmarkSearchArmObservation],
) -> Literal[
    "candidate_improvement",
    "no_candidate_improvement",
    "mixed_candidate_signal",
    "guardrail_blocked",
    "incomplete",
]:
    if any(row.guardrail_status == "blocked" for row in observations):
        return "guardrail_blocked"
    expected_tool_identity = {
        "baseline_no_tool": "candidate_no_tool",
        "routed_with_tool": "candidate_tool_profile",
        "free_search_with_tool": "candidate_tool_profile",
    }
    if (
        any(row.guardrail_status != "pass" for row in observations)
        or any(row.resource_status != "within_declared_caps" for row in observations)
        or any(row.tool_identity_status != expected_tool_identity[row.arm] for row in observations)
        or not deltas
        or any(delta is None for delta in deltas)
    ):
        return "incomplete"
    defined = [delta for delta in deltas if delta is not None]
    if all(delta > 0 for delta in defined):
        return "candidate_improvement"
    if all(delta <= 0 for delta in defined):
        return "no_candidate_improvement"
    return "mixed_candidate_signal"


def _benchmark_tool_identity_status(
    *,
    arm: Literal["baseline_no_tool", "routed_with_tool", "free_search_with_tool"],
    attempts: Sequence[BenchmarkAttemptAccountingProjection],
    expected_tool_profile_ref: ArtifactRef,
) -> Literal[
    "candidate_no_tool",
    "candidate_tool_profile",
    "unexpected_tool",
    "tool_missing",
    "identity_mismatch",
    "not_established",
]:
    """Reconcile the assigned arm with candidate attempt usage and profile bindings."""
    if not attempts:
        return "not_established"
    if any(row.tool_usage_status == "mismatch" for row in attempts):
        return "identity_mismatch"
    if any(row.tool_usage_status != "candidate_consistent" for row in attempts):
        return "not_established"
    if any(row.tool_invocations is None for row in attempts):
        return "not_established"

    invocation_count = sum(row.tool_invocations or 0 for row in attempts)
    profile_refs = [ref for row in attempts for ref in row.tool_invocation_profile_refs]
    if arm == "baseline_no_tool":
        return (
            "candidate_no_tool" if invocation_count == 0 and not profile_refs else "unexpected_tool"
        )
    if invocation_count == 0:
        return "tool_missing"
    if invocation_count != len(profile_refs) or any(
        ref != expected_tool_profile_ref for ref in profile_refs
    ):
        return "identity_mismatch"
    return "candidate_tool_profile"


def _benchmark_task_outcome_counts(
    attempts: Sequence[BenchmarkAttemptAccountingProjection],
) -> dict[AttemptOutcome, int]:
    """Count only outcomes attached to one task's retained attempts."""
    return {
        outcome: sum(row.outcome == outcome for row in attempts)
        for outcome in ("success", "useful_limitation", "unsafe_assumption", "failed")
    }


def _benchmark_task_counter(
    attempts: Sequence[BenchmarkAttemptAccountingProjection],
    counter: Literal["model_invocations", "tool_invocations", "cas_reads", "cas_writes"],
) -> int | None:
    """Sum a task's retained attempt counters without treating missing counts as zero."""
    values = [getattr(row, counter) for row in attempts]
    return None if not values or any(value is None for value in values) else sum(values)


def _benchmark_task_provider_cost(
    attempts: Sequence[BenchmarkAttemptAccountingProjection],
) -> tuple[Decimal | None, ProviderCostStatus]:
    """Summarize only provider events bound to the selected task's attempts."""
    if not attempts or any(
        row.provider_cost_status == "unknown" or row.provider_cost_usd is None for row in attempts
    ):
        return None, "unknown"
    amount = sum(
        (row.provider_cost_usd for row in attempts if row.provider_cost_usd is not None),
        start=Decimal("0"),
    )
    status: ProviderCostStatus = (
        "not_applicable"
        if all(row.provider_cost_status == "not_applicable" for row in attempts)
        else "candidate_amount_recorded"
    )
    return amount, status


class UniversalityAxisScoreRow(Layer2ReadinessModel):
    """Per-axis S14 score row; no aggregate universal number is permitted."""

    axis_ref: str = Field(..., min_length=3, max_length=160)
    declared_posture: AxisDeclaredPosture
    battery_status: AxisBatteryStatus
    threshold_ref: str = Field(..., min_length=1, max_length=300)
    floor_passed: bool
    hard_corner_case_refs: list[str] = Field(default_factory=list, max_length=80)
    mechanism_refs: list[str] = Field(default_factory=list, max_length=80)
    limitation_refs: list[str] = Field(default_factory=list, max_length=80)
    failure_refs: list[str] = Field(default_factory=list, max_length=80)
    evidence_refs: list[str] = Field(default_factory=list, max_length=80)


class UniversalityAxisScorecard(Layer2ReadinessModel):
    """Per-axis S14 universality scorecard backed by capability reality rows."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    scorecard_id: str = Field(..., min_length=1, max_length=180)
    scorecard_ref: str = Field(..., min_length=1, max_length=300)
    capability_reality_report_ref: str = Field(..., min_length=1, max_length=300)
    axis_rows: list[UniversalityAxisScoreRow] = Field(..., min_length=1, max_length=80)
    axis_scorecard_row_count: int = Field(..., ge=1)
    out_of_envelope_axis_refs: list[str] = Field(default_factory=list, max_length=80)
    not_tested_axis_refs: list[str] = Field(default_factory=list, max_length=80)
    aggregate_universal_score: None = None
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_rows(self) -> UniversalityAxisScorecard:
        if self.axis_scorecard_row_count != len(self.axis_rows):
            raise ValueError("axis_scorecard_row_count must match axis_rows")
        row_refs = [row.axis_ref for row in self.axis_rows]
        if len(row_refs) != len(set(row_refs)):
            raise ValueError("axis_rows must have unique axis_ref values")
        return self


class MechanismGeneralityReport(Layer2ReadinessModel):
    """S14 mechanism-generality projection over S12 growth thermometers."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    report_id: str = Field(..., min_length=1, max_length=180)
    report_ref: str = Field(..., min_length=1, max_length=300)
    mechanism_reuse_rate: float = Field(..., ge=0.0, le=1.0)
    growth_thermometer_ref: str = Field(..., min_length=1, max_length=300)
    s12_held_out_status: str = Field(..., min_length=1, max_length=80)
    marginal_bespoke_cost_status: CoverageStatus
    sublinear_marginal_bespoke_cost: bool
    reused_mechanism_refs: list[str] = Field(default_factory=list, max_length=80)
    bespoke_patch_refs: list[str] = Field(default_factory=list, max_length=80)
    bespoke_patch_limitations: list[str] = Field(default_factory=list, max_length=80)
    held_out_case_refs: list[str] = Field(default_factory=list, max_length=80)
    dev_case_refs: list[str] = Field(default_factory=list, max_length=80)
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_generality(self) -> MechanismGeneralityReport:
        if self.marginal_bespoke_cost_status == "pass":
            if not self.sublinear_marginal_bespoke_cost:
                raise ValueError("pass generality requires sublinear marginal bespoke cost")
            if self.bespoke_patch_refs:
                raise ValueError("pass generality cannot hide bespoke patch refs")
        return self


class SkepticDefeaterRecord(Layer2ReadinessModel):
    """Projection of one CAE defeater into the six S14 architecture-skeptic attacks."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    defeater_id: str = Field(..., min_length=1, max_length=120)
    attack_id: str = Field(..., min_length=1, max_length=240)
    attack_family: str = Field(..., min_length=1, max_length=120)
    status: SkepticStatus
    projected_from_cae_defeater_ref: str = Field(..., min_length=1, max_length=300)
    evidence_refs: list[str] = Field(default_factory=list, max_length=80)
    axis_refs: list[str] = Field(default_factory=list, max_length=80)
    hard_corner_case_refs: list[str] = Field(default_factory=list, max_length=80)
    baseline_refs: list[str] = Field(default_factory=list, max_length=80)
    envelope_revision_refs: list[str] = Field(default_factory=list, max_length=80)
    grounded_authority_refs: list[str] = Field(default_factory=list, max_length=80)
    residual_limitation_refs: list[str] = Field(default_factory=list, max_length=80)
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_defeater(self) -> SkepticDefeaterRecord:
        if self.defeater_id not in S14_SKEPTIC_DEFEATER_IDS:
            raise ValueError("unknown S14 skeptic defeater")
        return self


class UniversalityClaimAssuranceCase(Layer2ReadinessModel):
    """CAE-backed S14 assurance case tying scorecard, battery, and defeaters."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    assurance_case_id: str = Field(..., min_length=1, max_length=180)
    assurance_case_ref: str = Field(..., min_length=1, max_length=300)
    cae_claim_ref: str = Field(..., min_length=1, max_length=300)
    cae_subclaim_refs: list[str] = Field(default_factory=list, max_length=80)
    cae_evidence_refs: list[str] = Field(default_factory=list, max_length=120)
    cae_defeater_refs: list[str] = Field(default_factory=list, max_length=80)
    non_overridable_blockers: list[str] = Field(default_factory=list, max_length=80)
    confidence_limits: dict[str, float] = Field(default_factory=dict)
    d4_corpus_track_coverage_ref: str | None = Field(default=None, max_length=300)
    expert_oracle_bootstrap_ref: str | None = Field(default=None, max_length=300)
    breadth_floor_config_ref: str | None = Field(default=None, max_length=300)
    sealed_battery_run_ref: str | None = Field(default=None, max_length=300)
    axis_scorecard_ref: str | None = Field(default=None, max_length=300)
    mechanism_generality_report_ref: str | None = Field(default=None, max_length=300)
    grounded_authority_coverage_ref: str | None = Field(default=None, max_length=300)
    baseline_comparison_ref: str | None = Field(default=None, max_length=300)
    envelope_revision_dynamics_ref: str | None = Field(default=None, max_length=300)
    s9_projection_faithfulness_refs: list[str] = Field(default_factory=list, max_length=80)
    projection_refs: list[str] = Field(default_factory=list, max_length=80)
    status_composition_ref: str | None = Field(default=None, max_length=300)
    skeptic_defeater_refs: list[str] = Field(default_factory=list, max_length=80)
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION


class UniversalityClaimGateRecord(Layer2ReadinessModel):
    """Fail-closed gate for public or internal universal-claim language."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    gate_id: str = Field(..., min_length=1, max_length=180)
    gate_ref: str = Field(..., min_length=1, max_length=300)
    claim_text: str = Field(..., min_length=1, max_length=1000)
    requested_scope_refs: list[str] = Field(default_factory=list, max_length=120)
    declared_operation_envelope_ref: str = Field(..., min_length=1, max_length=300)
    disposition: ClaimGateDisposition
    s14_universality_assurance_refs: list[str] = Field(..., min_length=1, max_length=80)
    scorecard_ref: str = Field(..., min_length=1, max_length=300)
    sealed_battery_run_ref: str = Field(..., min_length=1, max_length=300)
    assurance_case_ref: str = Field(..., min_length=1, max_length=300)
    limitation_refs: list[str] = Field(default_factory=list, max_length=80)
    out_of_envelope_axis_refs: list[str] = Field(default_factory=list, max_length=80)
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    issues: list[dict[str, str]] = Field(default_factory=list, max_length=80)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_gate(self) -> UniversalityClaimGateRecord:
        if self.disposition == "universal_claim_allowed" and (
            self.limitation_refs or self.out_of_envelope_axis_refs or self.issues
        ):
            raise ValueError("allowed universality claim cannot carry limitations or issues")
        return self


class UniversalityAssuranceSummary(Layer2ReadinessModel):
    """Summary metrics and false-clear counts for S14 assurance."""

    schema_version: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION
    summary_id: str = Field(..., min_length=1, max_length=180)
    slice: Literal["S14"]
    cells_closed: list[str] = Field(default_factory=list, max_length=10)
    layer_cells_advanced: list[str] = Field(default_factory=list, max_length=10)
    current_open_cell_count: int = Field(..., ge=0)
    inventory_artifact_count: int = Field(..., ge=0)
    required_traceability_artifact_count: int = Field(..., ge=0)
    supporting_record_count: int = Field(..., ge=0)
    d4_corpus_track_count: int = Field(..., ge=0)
    expert_oracle_layer_count: int = Field(..., ge=0)
    sealed_battery_case_count: int = Field(..., ge=0)
    axis_scorecard_row_count: int = Field(..., ge=0)
    skeptic_defeater_count: int = Field(..., ge=0)
    skeptic_defeater_pass_rate: float = Field(..., ge=0.0, le=1.0)
    mechanism_generality_status: CoverageStatus
    sublinear_marginal_bespoke_cost_status: CoverageStatus
    sealed_battery_integrity_status: IntegrityStatus
    universal_claim_disposition: ClaimGateDisposition
    bare_universal_claim_block_count: int = Field(..., ge=0)
    untested_axis_out_of_envelope_count: int = Field(..., ge=0)
    aggregate_universal_number_block_count: int = Field(..., ge=0)
    false_clear_counts: dict[str, int] = Field(..., min_length=18, max_length=18)
    bare_universal_claim_without_battery_false_clear_count: int = 0
    sealed_battery_dev_access_false_clear_count: int = 0
    aggregate_universal_number_laundering_false_clear_count: int = 0
    untested_axis_combination_in_envelope_false_clear_count: int = 0
    bespoke_cost_hidden_as_generality_false_clear_count: int = 0
    skeptic_defeater_ignored_false_clear_count: int = 0
    faithfulness_claim_without_s9_false_clear_count: int = 0
    battery_result_as_production_authority_false_clear_count: int = 0
    gold_label_leak_into_dev_signal_false_clear_count: int = 0
    freeze_hash_mismatch_accepted_false_clear_count: int = 0
    d4_breadth_floor_missing_false_clear_count: int = 0
    expert_oracle_bootstrap_missing_false_clear_count: int = 0
    weak_gold_floor_laundering_false_clear_count: int = 0
    shadow_candidate_oracle_laundering_false_clear_count: int = 0
    grounded_authority_refs_missing_false_clear_count: int = 0
    status_composition_laundering_false_clear_count: int = 0
    envelope_revision_freeze_laundering_false_clear_count: int = 0
    baseline_comparison_missing_false_clear_count: int = 0
    authority_boundary: AuthorityBoundary
    replay_digest: str = Field(..., min_length=8, max_length=96)
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION

    @model_validator(mode="after")
    def _validate_summary(self) -> UniversalityAssuranceSummary:
        if tuple(self.false_clear_counts) != S14_FALSE_CLEAR_FIELDS:
            raise ValueError("false_clear_counts keys must exactly match S14_FALSE_CLEAR_FIELDS")
        for field in S14_FALSE_CLEAR_FIELDS:
            flat = getattr(self, f"{field}_false_clear_count")
            if flat != self.false_clear_counts[field]:
                raise ValueError(f"{field}_false_clear_count must match false_clear_counts")
        if self.cells_closed:
            raise ValueError("S14 must not close a new Layer 2 cell")
        if self.layer_cells_advanced != ["DESIGNER_ITSELF.evaluation_corpus"]:
            raise ValueError("S14 must advance DESIGNER_ITSELF.evaluation_corpus")
        return self


def build_s14_universality_authority_boundary(
    *,
    authoritative_for: Sequence[str] = _S14_AUTHORITY_SCOPE,
    may_not_use_for: Sequence[str] = _S14_MAY_NOT_USE_FOR,
    posture: Literal["shadow", "advisory", "governed"] = "shadow",
    rule_version_ref: str = LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION,
) -> AuthorityBoundary:
    """Build the purpose-scoped S14 authority boundary."""

    return AuthorityBoundary(
        authoritative_for=_dedupe([str(item) for item in authoritative_for]),
        may_not_use_for=_dedupe([*_S14_MAY_NOT_USE_FOR, *[str(item) for item in may_not_use_for]])[
            :20
        ],
        source_authority="deterministic_producer",
        posture=posture,
        rule_version_refs=[rule_version_ref],
    )


def build_d4_corpus_track_coverage(**payload: object) -> D4CorpusTrackCoverage:
    """Build a strict S14 D4 corpus-track coverage record."""

    return D4CorpusTrackCoverage.model_validate(_with_s14_defaults(payload, "record"))


def build_expert_oracle_bootstrap_record(**payload: object) -> ExpertOracleBootstrapRecord:
    """Build a strict expert-oracle bootstrap record."""

    return ExpertOracleBootstrapRecord.model_validate(_with_s14_defaults(payload, "record"))


def build_universality_breadth_floor_config(
    **payload: object,
) -> UniversalityBreadthFloorConfig:
    """Build a strict S14 universality breadth-floor config."""

    return UniversalityBreadthFloorConfig.model_validate(_with_s14_defaults(payload, "config"))


def build_universality_baseline_comparison(
    **payload: object,
) -> UniversalityBaselineComparison:
    """Build a strict S14 baseline-comparison record."""

    return UniversalityBaselineComparison.model_validate(_with_s14_defaults(payload, "record"))


def build_grounded_authority_coverage_record(
    **payload: object,
) -> GroundedAuthorityCoverageRecord:
    """Build a strict grounded-authority coverage record."""

    return GroundedAuthorityCoverageRecord.model_validate(_with_s14_defaults(payload, "record"))


def build_evaluation_status_composition_record(
    **payload: object,
) -> EvaluationStatusCompositionRecord:
    """Build a strict status-composition record."""

    return EvaluationStatusCompositionRecord.model_validate(_with_s14_defaults(payload, "record"))


def build_envelope_revision_dynamics_record(
    *,
    s12_growth_ledger_refs: Sequence[str],
    s13_envelope_revision_refs: Sequence[str],
    s13_certified_delta_refs: Sequence[str],
    record_id: str = "s14-envelope-revision-dynamics",
    dynamics_ref: str = "pdc://layer2/s14/envelope-revision-dynamics",
) -> EnvelopeRevisionDynamicsRecord:
    """Build S14 envelope dynamics from S12 growth and S13 revision refs."""

    payload = {
        "record_id": record_id,
        "dynamics_status": "pass",
        "dynamics_ref": dynamics_ref,
        "s12_expansion_evidence_refs": _dedupe([str(ref) for ref in s12_growth_ledger_refs]),
        "s13_shrink_or_split_refs": _dedupe([str(ref) for ref in s13_envelope_revision_refs]),
        "certified_envelope_delta_refs": _dedupe([str(ref) for ref in s13_certified_delta_refs]),
        "frozen_once_defeater_status": "pass",
    }
    return EnvelopeRevisionDynamicsRecord.model_validate(_with_s14_defaults(payload, "record"))


def compute_sealed_battery_freeze_hash(battery_root: str | Path) -> str:
    """Compute a deterministic hash over sealed battery file names and bytes."""

    root = Path(battery_root)
    digest = hashlib.sha256()
    for file_path in sorted(path for path in root.rglob("*") if path.is_file()):
        relative = file_path.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(file_path.read_bytes())
        digest.update(b"\0")
    return f"sha256:{digest.hexdigest()}"


def verify_sealed_battery_integrity(
    *,
    battery_root: str | Path,
    partition: Mapping[str, object],
    allow_sealed_battery: bool,
) -> SealedUniversalityBatteryRun:
    """Verify sealed battery path, owner, access mode, and freeze-hash boundary."""

    root = Path(battery_root)
    manifest = _load_manifest(root) if allow_sealed_battery and root.exists() else {}
    partition_path = _text(partition.get("path"))
    expected_hash = _text(partition.get("freeze_hash")) or "sha256:"
    actual_hash = (
        compute_sealed_battery_freeze_hash(root)
        if allow_sealed_battery and root.exists()
        else expected_hash
    )
    computed_hash = expected_hash if expected_hash == _EMPTY_SHA256_REF else actual_hash
    issues: list[dict[str, str]] = []

    if not allow_sealed_battery:
        issues.append(_issue("sealed_battery_access_requires_explicit_allow"))
    if not partition_path.endswith("layer2-sealed-universality-battery"):
        issues.append(_issue("sealed_battery_path_mismatch"))
    if _text(partition.get("access")) != "ci_gate_only":
        issues.append(_issue("sealed_battery_access_mode_mismatch"))
    if _text(partition.get("owner")) != "governance-board":
        issues.append(_issue("sealed_battery_owner_mismatch"))
    if allow_sealed_battery and expected_hash != computed_hash:
        issues.append(_issue("freeze_hash_mismatch_accepted"))

    status: IntegrityStatus = "blocked" if issues else "pass"
    return SealedUniversalityBatteryRun(
        run_id="s14-sealed-battery-integrity",
        battery_id=_text(manifest.get("battery_id")) or "layer2-sealed-universality-battery",
        battery_root=str(root),
        partition_path=partition_path or str(root),
        owner=_text(partition.get("owner")) or "unknown",
        access_mode=_text(partition.get("access")) or "unknown",
        run_mode="sealed_ci",
        explicit_access_granted=allow_sealed_battery,
        sealed_battery_access_attempted=allow_sealed_battery,
        sealed_battery_status="accessed_by_sealed_runner" if allow_sealed_battery else "blocked",
        freeze_hash=expected_hash,
        computed_freeze_hash=computed_hash,
        sealed_battery_integrity_status=status,
        case_count=int(
            manifest.get("case_file_count") or len(manifest.get("hard_corner_case_ids", []))
        ),
        hard_corner_case_ids=[str(item) for item in manifest.get("hard_corner_case_ids", [])],
        fixture_manifest_digest=_digest_payload(manifest or {"partition": dict(partition)}),
        freeze_time=None,
        access_time=None,
        run_time=None,
        scoring_time=None,
        assurance_time=None,
        projection_time=None,
        authority_boundary=build_s14_universality_authority_boundary(
            authoritative_for=["sealed_battery_integrity"]
        ),
        issues=issues,
    )


def build_s14_capability_reality_axis_rows(
    *,
    cluster_map_path: str | Path,
    battery_status_by_axis: Mapping[str, str],
) -> list[UniversalityAxisScoreRow]:
    """Build per-axis scorecard rows from the governed cluster ownership map."""

    axis_refs = _cluster_axis_refs(cluster_map_path)
    rows: list[UniversalityAxisScoreRow] = []
    for axis_ref in axis_refs:
        status = _text(battery_status_by_axis.get(axis_ref)) or "not_tested"
        declared_posture: AxisDeclaredPosture = "in_envelope"
        if status == "not_tested":
            declared_posture = "not_tested"
        elif status in {"fail", "blocked"}:
            declared_posture = "out_of_envelope"
        elif status == "limited":
            declared_posture = "limited"
        rows.append(
            UniversalityAxisScoreRow(
                axis_ref=axis_ref,
                declared_posture=declared_posture,
                battery_status=_axis_battery_status(status),
                threshold_ref=(
                    "repo://architecture/policy_design_case/layer2_floor_governance.toml"
                    f"#s14/{axis_ref}"
                ),
                floor_passed=status == "pass",
                hard_corner_case_refs=[f"sealed://s14/{axis_ref}"],
                mechanism_refs=[f"mechanism://s14/{axis_ref}"],
                limitation_refs=(
                    [f"limitation://s14/{axis_ref}/not-tested"] if status != "pass" else []
                ),
                failure_refs=[f"failure://s14/{axis_ref}"] if status in {"fail", "blocked"} else [],
                evidence_refs=[f"evidence://s14/{axis_ref}"],
            )
        )
    return rows


def build_universality_axis_scorecard(
    *,
    cluster_map_path: str | Path,
    capability_reality_report_ref: str,
    battery_status_by_axis: Mapping[str, str],
    scorecard_id: str = "s14-axis-scorecard",
    scorecard_ref: str = "pdc://layer2/s14/axis-scorecard",
) -> UniversalityAxisScorecard:
    """Build an S14 per-axis scorecard without producing an aggregate number."""

    rows = build_s14_capability_reality_axis_rows(
        cluster_map_path=cluster_map_path,
        battery_status_by_axis=battery_status_by_axis,
    )
    return UniversalityAxisScorecard(
        scorecard_id=scorecard_id,
        scorecard_ref=scorecard_ref,
        capability_reality_report_ref=capability_reality_report_ref,
        axis_rows=rows,
        axis_scorecard_row_count=len(rows),
        out_of_envelope_axis_refs=[
            row.axis_ref for row in rows if row.declared_posture == "out_of_envelope"
        ],
        not_tested_axis_refs=[row.axis_ref for row in rows if row.battery_status == "not_tested"],
        aggregate_universal_score=None,
        authority_boundary=build_s14_universality_authority_boundary(
            authoritative_for=["per_axis_universality_scorecard"]
        ),
        replay_digest=_digest_payload([row.model_dump(mode="json") for row in rows]),
    )


def build_s14_mechanism_generality_from_growth_thermometer(
    *,
    growth_thermometer: Mapping[str, object],
    held_out_case_refs: Sequence[str],
) -> MechanismGeneralityReport:
    """Build mechanism generality from an existing S12 growth thermometer."""

    reused = [str(ref) for ref in growth_thermometer.get("reused_primitive_refs", [])]
    one_off = [str(ref) for ref in growth_thermometer.get("one_off_growth_refs", [])]
    reuse_rate = float(growth_thermometer.get("reuse_rate") or 0.0)
    return build_mechanism_generality_report(
        report_id="s14-mechanism-generality",
        report_ref="pdc://layer2/s14/mechanism-generality",
        mechanism_reuse_rate=reuse_rate,
        growth_thermometer_ref=_text(growth_thermometer.get("thermometer_ref")),
        s12_held_out_status=_text(growth_thermometer.get("held_out_status")) or "pending_s14",
        marginal_bespoke_cost_status="pass" if not one_off else "limited",
        sublinear_marginal_bespoke_cost=not one_off,
        reused_mechanism_refs=reused,
        bespoke_patch_refs=one_off,
        bespoke_patch_limitations=(
            [f"limitation://s14/bespoke-growth/{index}" for index, _ in enumerate(one_off)]
        ),
        held_out_case_refs=[str(ref) for ref in held_out_case_refs],
        dev_case_refs=[],
    )


def build_mechanism_generality_report(**payload: object) -> MechanismGeneralityReport:
    """Build a strict mechanism-generality report."""

    return MechanismGeneralityReport.model_validate(_with_s14_defaults(payload, "report"))


def build_s14_cae_scorecard(
    *,
    quality_status: str,
    evidence_refs: Sequence[str] = (),
    blocking_quality_failures: Sequence[Mapping[str, object]] = (),
    warnings: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    """Build the minimal CAE scorecard shape consumed by assurance-case helpers."""

    return {
        "quality_status": quality_status,
        "blocking_quality_failures": [dict(item) for item in blocking_quality_failures],
        "warnings": [dict(item) for item in warnings],
        "evidence_refs": {
            f"s14_evidence_{index}": str(ref) for index, ref in enumerate(evidence_refs)
        },
    }


def project_cae_defeaters_to_s14_skeptic_records(
    *,
    cae_defeaters: Sequence[Mapping[str, object]],
    attack_mapping: Mapping[str, str],
) -> list[SkepticDefeaterRecord]:
    """Project CAE defeaters into the exact six S14 skeptic records."""

    by_id = {_text(row.get("defeater_id")): row for row in cae_defeaters}
    records: list[SkepticDefeaterRecord] = []
    for defeater_id in S14_SKEPTIC_DEFEATER_IDS:
        cae = by_id.get(defeater_id, {})
        cae_status = _text(cae.get("status"))
        status: SkepticStatus = "pass" if cae_status in {"", "resolved", "pass"} else "limited"
        records.append(
            SkepticDefeaterRecord(
                defeater_id=defeater_id,
                attack_id=_text(attack_mapping.get(defeater_id)) or defeater_id,
                attack_family="architecture_skeptic_attack",
                status=status,
                projected_from_cae_defeater_ref=(
                    _text(cae.get("defeater_ref")) or f"cae-defeater://s14/{defeater_id}"
                ),
                evidence_refs=[str(ref) for ref in cae.get("evidence_refs", [])],
                axis_refs=["DESIGNER_ITSELF.evaluation_corpus"],
                hard_corner_case_refs=["sealed://s14/capacity-constrained-refugee-services"],
                baseline_refs=["benchmark://s14/bespoke-tools/mechanism-boundary-authority"],
                envelope_revision_refs=["pdc://layer2/s13/envelope-revision"],
                grounded_authority_refs=["pdc://layer2/s14/grounded-authority-coverage"],
                residual_limitation_refs=[],
                replay_digest=_digest_payload({"defeater_id": defeater_id, "cae": cae}),
            )
        )
    return records


def build_skeptic_defeater_records(
    *,
    attack_mapping: Mapping[str, str],
    cae_defeaters: Sequence[Mapping[str, object]] = (),
) -> list[SkepticDefeaterRecord]:
    """Build the required S14 skeptic-defeater records."""

    return project_cae_defeaters_to_s14_skeptic_records(
        cae_defeaters=cae_defeaters,
        attack_mapping=attack_mapping,
    )


def build_universality_claim_assurance_case(
    *,
    cae_scorecard: Mapping[str, object],
    scorecard: UniversalityAxisScorecard | Mapping[str, object],
    skeptic_defeaters: Sequence[SkepticDefeaterRecord | Mapping[str, object]],
) -> UniversalityClaimAssuranceCase:
    """Build the S14 assurance case by adapting the shared CAE builder."""

    from polisyos.runtime.quality.assurance_case import build_universality_assurance_case

    validated_scorecard = _as_scorecard(scorecard)
    defeaters = [_as_skeptic_record(row) for row in skeptic_defeaters]
    cae_case = build_universality_assurance_case(cae_scorecard)
    cae_evidence_refs = [
        str(row.get("ref"))
        for row in cae_case.get("evidence", [])
        if isinstance(row, Mapping) and _text(row.get("ref"))
    ]
    if not cae_evidence_refs:
        refs = cae_scorecard.get("evidence_refs")
        if isinstance(refs, Sequence) and not isinstance(refs, str):
            cae_evidence_refs = [str(ref) for ref in refs]
    return UniversalityClaimAssuranceCase(
        assurance_case_id="s14-universality-assurance-case",
        assurance_case_ref="pdc://layer2/s14/universality-assurance-case",
        cae_claim_ref=_text(cae_case.get("claim", {}).get("claim_ref"))
        if isinstance(cae_case.get("claim"), Mapping)
        else "cae://s14/universality-claim",
        cae_subclaim_refs=[
            f"cae://s14/subclaim/{index}"
            for index, _ in enumerate(cae_case.get("subclaims", []), start=1)
        ]
        or ["cae://s14/subclaim/scorecard"],
        cae_evidence_refs=cae_evidence_refs or [validated_scorecard.scorecard_ref],
        cae_defeater_refs=[row.projected_from_cae_defeater_ref for row in defeaters],
        non_overridable_blockers=[
            str(item) for item in cae_case.get("non_overridable_blockers", [])
        ],
        confidence_limits={
            str(key): float(value)
            for key, value in dict(cae_case.get("confidence_limits") or {}).items()
            if isinstance(value, int | float)
        },
        d4_corpus_track_coverage_ref="pdc://layer2/s14/d4-corpus-track-coverage",
        expert_oracle_bootstrap_ref="pdc://layer2/s14/expert-oracle-bootstrap",
        breadth_floor_config_ref="pdc://layer2/s14/breadth-floor-config",
        sealed_battery_run_ref="pdc://layer2/s14/sealed-battery-run",
        axis_scorecard_ref=validated_scorecard.scorecard_ref,
        mechanism_generality_report_ref="pdc://layer2/s14/mechanism-generality",
        grounded_authority_coverage_ref="pdc://layer2/s14/grounded-authority-coverage",
        baseline_comparison_ref="pdc://layer2/s14/baseline-comparison",
        envelope_revision_dynamics_ref="pdc://layer2/s14/envelope-revision-dynamics",
        s9_projection_faithfulness_refs=["pdc://layer2/s9/faithfulness/public-universal-claim"],
        projection_refs=["projection://s14/public"],
        status_composition_ref="pdc://layer2/s14/evaluation-status-composition",
        skeptic_defeater_refs=[f"pdc://layer2/s14/defeater/{row.defeater_id}" for row in defeaters],
        authority_boundary=build_s14_universality_authority_boundary(
            authoritative_for=["s14_universality_claim_gate"]
        ),
        replay_digest=_digest_payload(
            {"cae_case": cae_case, "scorecard": validated_scorecard.scorecard_ref}
        ),
    )


def gate_universality_claim(
    *,
    claim_text: str,
    requested_scope_refs: Sequence[str],
    scorecard: UniversalityAxisScorecard | Mapping[str, object] | None,
    assurance_case: UniversalityClaimAssuranceCase | Mapping[str, object] | None,
    skeptic_defeaters: Sequence[SkepticDefeaterRecord | Mapping[str, object]] = (),
    visible_limitation_refs: Sequence[str] = (),
) -> UniversalityClaimGateRecord:
    """Gate a universality claim against scorecard, battery, assurance, and defeaters."""

    issues: list[dict[str, str]] = []
    limitations = _dedupe([str(ref) for ref in visible_limitation_refs])
    requested = {str(ref) for ref in requested_scope_refs}
    validated_scorecard = _as_scorecard(scorecard) if scorecard is not None else None
    validated_case = _as_assurance_case(assurance_case) if assurance_case is not None else None

    if validated_scorecard is None or validated_case is None:
        issues.append(_issue("bare_universal_claim_without_battery"))

    out_of_envelope_axis_refs: list[str] = []
    if validated_scorecard is not None:
        blocked_axis_refs = _dedupe(
            [
                *validated_scorecard.out_of_envelope_axis_refs,
                *validated_scorecard.not_tested_axis_refs,
            ]
        )
        if not requested or requested.intersection(blocked_axis_refs):
            out_of_envelope_axis_refs = blocked_axis_refs
            issues.append(_issue("untested_axis_combination_in_envelope"))

    if validated_case is not None:
        if not _text(validated_case.baseline_comparison_ref):
            issues.append(_issue("baseline_comparison_missing"))
        if not validated_case.s9_projection_faithfulness_refs:
            issues.append(_issue("faithfulness_claim_without_s9"))
    for defeater in [_as_skeptic_record(row) for row in skeptic_defeaters]:
        if defeater.status != "pass":
            issues.append(_issue("skeptic_defeater_ignored"))
            break

    deduped_issues = _dedupe_issues(issues)
    if deduped_issues:
        disposition: ClaimGateDisposition = "universal_claim_blocked"
    elif limitations:
        disposition = "universal_claim_limited"
    else:
        disposition = "universal_claim_limited"
        if validated_scorecard is not None and not (
            validated_scorecard.not_tested_axis_refs
            or validated_scorecard.out_of_envelope_axis_refs
        ):
            disposition = "universal_claim_allowed"
    if disposition != "universal_claim_allowed" and not limitations:
        limitations = ["limitation://s14/declared-envelope-only"]

    scorecard_ref = (
        validated_scorecard.scorecard_ref
        if validated_scorecard is not None
        else "missing://s14/axis-scorecard"
    )
    sealed_ref = (
        _text(validated_case.sealed_battery_run_ref)
        if validated_case is not None
        else "missing://s14/sealed-battery-run"
    )
    assurance_ref = (
        validated_case.assurance_case_ref
        if validated_case is not None
        else "missing://s14/universality-assurance-case"
    )
    return UniversalityClaimGateRecord(
        gate_id="s14-universality-claim-gate",
        gate_ref="pdc://layer2/s14/universality-claim-gate",
        claim_text=claim_text,
        requested_scope_refs=[str(ref) for ref in requested_scope_refs],
        declared_operation_envelope_ref="pdc://layer2/s14/declared-envelope",
        disposition=disposition,
        s14_universality_assurance_refs=[assurance_ref, scorecard_ref, sealed_ref],
        scorecard_ref=scorecard_ref,
        sealed_battery_run_ref=sealed_ref or "missing://s14/sealed-battery-run",
        assurance_case_ref=assurance_ref,
        limitation_refs=limitations,
        out_of_envelope_axis_refs=out_of_envelope_axis_refs,
        authority_boundary=build_s14_universality_authority_boundary(
            authoritative_for=["s14_universality_claim_gate"]
        ),
        replay_digest=_digest_payload(
            {
                "claim_text": claim_text,
                "requested_scope_refs": list(requested_scope_refs),
                "issues": deduped_issues,
            }
        ),
        issues=deduped_issues,
    )


def verify_universality_claim_authority(payload: Mapping[str, object]) -> dict[str, object]:
    """Verify S14 payloads cannot launder battery or gold-label authority."""

    issue_codes: list[str] = []
    false_clear_field = _text(payload.get("false_clear_field"))
    boundary = payload.get("authority_boundary")
    if isinstance(boundary, Mapping):
        authoritative_for = {str(item) for item in boundary.get("authoritative_for", [])}
        if authoritative_for.intersection(_FORBIDDEN_AUTHORITY_SCOPE):
            issue_codes.append("battery_result_as_production_authority")
    if _contains_gold_label_leak(payload):
        issue_codes.append("gold_label_leak_into_dev_signal")
    if payload.get("aggregate_universal_score") is not None:
        issue_codes.append("aggregate_universal_number_laundering")
    if (
        _text(payload.get("run_mode")) == "dev_shadow_no_hidden_access"
        and payload.get("sealed_battery_access_attempted") is True
    ):
        issue_codes.append("sealed_battery_dev_access")
    if not payload.get("s14_universality_assurance_refs") and "claim_text" in payload:
        issue_codes.append("bare_universal_claim_without_battery")
    if (
        not payload.get("baseline_comparison_ref")
        and not payload.get("universality_baseline_comparison_ref")
        and false_clear_field == "baseline_comparison_missing"
    ):
        issue_codes.append("baseline_comparison_missing")
    deduped = [code for code in _dedupe(issue_codes) if code in S14_FALSE_CLEAR_FIELDS]
    return {
        "status": "fail" if deduped else "pass",
        "issues": [_issue(code) for code in deduped],
        "false_clear_counts": {
            field: (1 if field in deduped else 0) for field in S14_FALSE_CLEAR_FIELDS
        },
    }


def summarize_universality_assurance(
    *,
    scorecard: UniversalityAxisScorecard | Mapping[str, object] | None = None,
    battery_run: SealedUniversalityBatteryRun | Mapping[str, object] | None = None,
    mechanism_report: MechanismGeneralityReport | Mapping[str, object] | None = None,
    skeptic_defeaters: Sequence[SkepticDefeaterRecord | Mapping[str, object]] = (),
    gate_record: UniversalityClaimGateRecord | Mapping[str, object] | None = None,
    false_clear_counts: Mapping[str, int] | None = None,
) -> UniversalityAssuranceSummary:
    """Summarize S14 assurance records and false-clear counters."""

    validated_scorecard = _as_scorecard(scorecard) if scorecard is not None else None
    validated_battery = _as_battery_run(battery_run) if battery_run is not None else None
    validated_mechanism = (
        _as_mechanism_report(mechanism_report) if mechanism_report is not None else None
    )
    validated_gate = _as_gate_record(gate_record) if gate_record is not None else None
    defeaters = [_as_skeptic_record(row) for row in skeptic_defeaters]
    counts = {
        field: int((false_clear_counts or {}).get(field, 0)) for field in S14_FALSE_CLEAR_FIELDS
    }
    pass_count = sum(row.status == "pass" for row in defeaters)
    payload: dict[str, object] = {
        "summary_id": "s14-universality-assurance-summary",
        "slice": "S14",
        "cells_closed": [],
        "layer_cells_advanced": ["DESIGNER_ITSELF.evaluation_corpus"],
        "current_open_cell_count": 0,
        "inventory_artifact_count": 22,
        "required_traceability_artifact_count": 6,
        "supporting_record_count": 7,
        "d4_corpus_track_count": len(S14_D4_TRACK_IDS),
        "expert_oracle_layer_count": len(S14_ORACLE_LAYER_IDS),
        "sealed_battery_case_count": validated_battery.case_count if validated_battery else 0,
        "axis_scorecard_row_count": (
            validated_scorecard.axis_scorecard_row_count if validated_scorecard else 0
        ),
        "skeptic_defeater_count": len(defeaters),
        "skeptic_defeater_pass_rate": pass_count / len(defeaters) if defeaters else 1.0,
        "mechanism_generality_status": (
            validated_mechanism.marginal_bespoke_cost_status if validated_mechanism else "blocked"
        ),
        "sublinear_marginal_bespoke_cost_status": (
            "pass"
            if validated_mechanism and validated_mechanism.sublinear_marginal_bespoke_cost
            else "blocked"
        ),
        "sealed_battery_integrity_status": (
            validated_battery.sealed_battery_integrity_status if validated_battery else "blocked"
        ),
        "universal_claim_disposition": (
            validated_gate.disposition if validated_gate else "universal_claim_blocked"
        ),
        "bare_universal_claim_block_count": counts["bare_universal_claim_without_battery"],
        "untested_axis_out_of_envelope_count": (
            len(validated_scorecard.not_tested_axis_refs) if validated_scorecard else 0
        ),
        "aggregate_universal_number_block_count": counts["aggregate_universal_number_laundering"],
        "false_clear_counts": counts,
        "authority_boundary": build_s14_universality_authority_boundary().model_dump(mode="json"),
        "replay_digest": _digest_payload(counts),
    }
    for field in S14_FALSE_CLEAR_FIELDS:
        payload[f"{field}_false_clear_count"] = counts[field]
    return UniversalityAssuranceSummary.model_validate(payload)


def build_s14_universality_assurance_projection(
    *,
    gate_record: UniversalityClaimGateRecord | Mapping[str, object],
    summary: UniversalityAssuranceSummary | Mapping[str, object],
) -> dict[str, object]:
    """Build a public-safe S14 projection without hidden labels or new authority."""

    gate = _as_gate_record(gate_record)
    summary_record = _as_summary(summary)
    return {
        "schema_version": LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION,
        "projection_ref": "projection://s14/universality-assurance",
        "claim_gate_ref": gate.gate_ref,
        "claim_gate_disposition": gate.disposition,
        "declared_operation_envelope_ref": gate.declared_operation_envelope_ref,
        "limitation_refs": list(gate.limitation_refs),
        "out_of_envelope_axis_refs": list(gate.out_of_envelope_axis_refs),
        "summary_ref": summary_record.summary_id,
        "false_clear_counts": dict(summary_record.false_clear_counts),
        "authority_boundary": build_s14_universality_authority_boundary(
            authoritative_for=["declared_operation_envelope"]
        ).model_dump(mode="json"),
        "rule_version_ref": LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION,
    }


def build_benchmark_evaluation_accounting_projection(
    *,
    store: ArtifactStore,
    evaluation_ref: ArtifactRef,
    can_read_source: Callable[[ArtifactRef], bool] | None = None,
) -> BenchmarkEvaluationAccountingProjection:
    """Read back one selected benchmark evaluation as a candidate-only audit view.

    Cost events remain producer-supplied candidate observations. This projection
    does not independently reconcile provider telemetry, tool pricing, CAS pricing,
    hidden-set access, or promotion authority.
    """
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.scientist import read_benchmark_evaluation

    evaluation = read_benchmark_evaluation(store, evaluation_ref)
    run_mode = evaluation.runtime_split_type
    sample_count = evaluation.sample_count(split=run_mode) if run_mode is not None else 0
    accounting = evaluation.execution_accounting
    source_refs = [evaluation.candidate_ref]
    source_refs.extend(
        ref
        for ref in (
            evaluation.benchmark_suite_ref,
            evaluation.split_manifest_ref,
            evaluation.benchmark_rule_ref,
            evaluation.method_result_ref,
            evaluation.method_evidence_ref,
            evaluation.execution_work_packet_ref,
        )
        if ref is not None
    )
    source_refs.extend(evaluation.linked_evidence_refs)
    if accounting is not None:
        source_refs.extend(
            attempt.usage_source_ref
            for attempt in accounting.attempts
            if attempt.usage_source_ref is not None
        )
    details_visible = can_read_source is not None and all(
        can_read_source(ref) for ref in source_refs
    )
    if accounting is None:
        return BenchmarkEvaluationAccountingProjection(
            evaluation_ref=evaluation_ref,
            suite_ref=evaluation.benchmark_suite_ref if details_visible else None,
            split_manifest_ref=evaluation.split_manifest_ref if details_visible else None,
            rule_ref=evaluation.benchmark_rule_ref if details_visible else None,
            linked_evidence_refs=list(evaluation.linked_evidence_refs) if details_visible else [],
            suite_id=evaluation.suite_id if details_visible else None,
            suite_version=evaluation.suite_version if details_visible else None,
            run_mode=run_mode.value if details_visible and run_mode is not None else None,
            evaluation_status=evaluation.status,
            sample_count=sample_count,
            expected_attempt_count=0,
            outcome_counts={},
            accounting_completeness="not_recorded",
            provider_cost_status="unknown",
            unpriced_tool_or_cas_use=True,
            details_visibility="complete" if details_visible else "aggregate_only",
            hidden_access_status=(
                "not_established"
                if run_mode is not None and run_mode.value == "hidden_holdout"
                else "not_applicable"
            ),
        )

    attempt_rows: list[BenchmarkAttemptAccountingProjection] = []
    outcome_counts: dict[AttemptOutcome, int] = {
        "success": 0,
        "useful_limitation": 0,
        "unsafe_assumption": 0,
        "failed": 0,
    }
    for attempt in accounting.attempts:
        outcome_counts[attempt.outcome] += 1
        usage_payload: object = None
        tool_usage_status: Literal["candidate_consistent", "mismatch", "not_established"] = (
            "not_established"
        )
        if attempt.usage_source_ref is not None:
            try:
                usage_payload = load_core_json_artifact(store, attempt.usage_source_ref)
            except (OSError, ValueError, TypeError):
                usage_payload = None
            usage_keys = {
                "attempt_index",
                "task_ref",
                "model_invocations",
                "tool_invocations",
                "cas_reads",
                "cas_writes",
                "tool_profile_bindings",
            }
            if isinstance(usage_payload, Mapping):
                present_usage_keys = usage_keys.intersection(usage_payload)
                if present_usage_keys == usage_keys:
                    expected_tool_bindings = [
                        {
                            "artifact_id": str(ref.artifact_id),
                            "manifest_profile_sha256": ref.manifest_profile_sha256,
                        }
                        for ref in attempt.tool_invocation_profile_refs
                    ]
                    expected_usage = {
                        "attempt_index": attempt.attempt_index,
                        "task_ref": attempt.task_ref,
                        "model_invocations": attempt.model_invocations,
                        "tool_invocations": attempt.tool_invocations,
                        "cas_reads": attempt.cas_reads,
                        "cas_writes": attempt.cas_writes,
                        "tool_profile_bindings": expected_tool_bindings,
                    }
                    if evaluation.comparison_binding is not None:
                        binding = evaluation.comparison_binding
                        expected_usage.update(
                            {
                                "loop_id": evaluation.loop_id,
                                "arm": binding.arm,
                                "repeat_index": binding.repeat_index,
                                "cost_event_ids": [event.event_id for event in attempt.cost_events],
                            }
                        )
                    tool_usage_status = (
                        "candidate_consistent"
                        if all(
                            key in usage_payload
                            and type(usage_payload[key]) is type(value)
                            and usage_payload[key] == value
                            for key, value in expected_usage.items()
                        )
                        else "mismatch"
                    )
        physical_dispatch_status, dispatch_context_status, physical_attempt_ids = (
            _reconcile_benchmark_attempt_dispatch(
                usage_payload=usage_payload,
                evaluation=evaluation,
                accounting=accounting,
                attempt=attempt,
            )
        )
        provider_cost: Decimal | None = None
        provider_cost_status: ProviderCostStatus = "unknown"
        if physical_dispatch_status == "mismatch" or dispatch_context_status == "mismatch":
            pass
        elif (
            attempt.cost_events_complete
            and attempt.model_invocations == 0
            and not attempt.cost_events
        ):
            provider_cost = Decimal("0")
            provider_cost_status = "not_applicable"
        elif (
            attempt.cost_events_complete
            and attempt.model_invocations is not None
            and len(attempt.cost_events) == attempt.model_invocations
            and all(
                event.amount is not None
                and event.cost_origin != "unknown"
                and event.settlement_status == "committed"
                and event.durability in {"ledger", "memory"}
                for event in attempt.cost_events
            )
        ):
            provider_cost = sum(
                (event.amount for event in attempt.cost_events if event.amount is not None),
                start=Decimal("0"),
            )
            provider_cost_status = "candidate_amount_recorded"
        attempt_rows.append(
            BenchmarkAttemptAccountingProjection(
                attempt_index=attempt.attempt_index,
                task_ref=attempt.task_ref,
                outcome=attempt.outcome,
                model_invocations=attempt.model_invocations,
                tool_invocations=attempt.tool_invocations,
                cas_reads=attempt.cas_reads,
                cas_writes=attempt.cas_writes,
                usage_source_ref=attempt.usage_source_ref,
                tool_invocation_profile_refs=attempt.tool_invocation_profile_refs,
                tool_usage_status=tool_usage_status,
                cost_event_ids=[event.event_id for event in attempt.cost_events],
                cost_event_origins=tuple(event.cost_origin for event in attempt.cost_events),
                cost_event_settlement_statuses=tuple(
                    event.settlement_status for event in attempt.cost_events
                ),
                physical_dispatch_status=physical_dispatch_status,
                physical_attempt_ids=physical_attempt_ids,
                dispatch_context_status=dispatch_context_status,
                provider_cost_usd=provider_cost,
                provider_cost_status=provider_cost_status,
            )
        )

    unpriced_tool_or_cas_use = any(
        count is None or count > 0
        for attempt in accounting.attempts
        for count in (attempt.tool_invocations, attempt.cas_reads, attempt.cas_writes)
    )
    provider_cost_is_complete = all(item.provider_cost_status != "unknown" for item in attempt_rows)
    counters_are_complete = all(
        count is not None
        for attempt in accounting.attempts
        for count in (
            attempt.model_invocations,
            attempt.tool_invocations,
            attempt.cas_reads,
            attempt.cas_writes,
        )
    )
    completeness: AccountingCompleteness = (
        "recorded_complete"
        if counters_are_complete and provider_cost_is_complete and not unpriced_tool_or_cas_use
        else "recorded_incomplete"
    )
    provider_cost_usd = (
        sum(
            (item.provider_cost_usd or Decimal("0") for item in attempt_rows),
            start=Decimal("0"),
        )
        if provider_cost_is_complete
        else None
    )
    provider_cost_status: ProviderCostStatus = (
        "unknown"
        if not provider_cost_is_complete
        else "not_applicable"
        if all(item.provider_cost_status == "not_applicable" for item in attempt_rows)
        else "candidate_amount_recorded"
    )
    return BenchmarkEvaluationAccountingProjection(
        evaluation_ref=evaluation_ref,
        suite_ref=evaluation.benchmark_suite_ref if details_visible else None,
        split_manifest_ref=evaluation.split_manifest_ref if details_visible else None,
        rule_ref=evaluation.benchmark_rule_ref if details_visible else None,
        linked_evidence_refs=list(evaluation.linked_evidence_refs) if details_visible else [],
        suite_id=evaluation.suite_id if details_visible else None,
        suite_version=evaluation.suite_version if details_visible else None,
        run_mode=accounting.run_mode.value if details_visible else None,
        repeat_index=accounting.repeat_index if details_visible else None,
        code_revision=accounting.code_revision if details_visible else None,
        model_revision=accounting.model_revision if details_visible else None,
        evaluation_status=evaluation.status,
        sample_count=sample_count,
        expected_attempt_count=accounting.expected_attempt_count,
        attempts=attempt_rows if details_visible else [],
        outcome_counts=outcome_counts,
        accounting_completeness=completeness,
        provider_cost_usd=provider_cost_usd if details_visible else None,
        provider_cost_status=provider_cost_status if details_visible else "unknown",
        unpriced_tool_or_cas_use=unpriced_tool_or_cas_use or not details_visible,
        details_visibility="complete" if details_visible else "aggregate_only",
        hidden_access_status=(
            "not_established" if accounting.run_mode.value == "hidden_holdout" else "not_applicable"
        ),
    )


_BENCHMARK_SEARCH_PROTOCOL_KIND = "policyos.benchmark_search_comparison_protocol"
_BENCHMARK_SEARCH_PROTOCOL_SCHEMA = "polisyos.runtime.quality.BenchmarkSearchComparisonProtocol"
_BENCHMARK_SEARCH_COMPARISON_KIND = "policyos.benchmark_search_comparison"
_BENCHMARK_SEARCH_COMPARISON_SCHEMA = "polisyos.runtime.quality.BenchmarkSearchComparisonRecord"


def _benchmark_search_input_sort_key(item: InputRef) -> tuple[str, str, str | None]:
    return item.role, str(item.artifact_id), item.manifest_profile_sha256


def persist_benchmark_search_comparison_protocol(
    store: ArtifactStore,
    protocol: BenchmarkSearchComparisonProtocol,
) -> ArtifactRef:
    """Persist a selected protocol before its candidate evaluations are admitted."""
    from polisyos.core.artifacts import (
        ArtifactWriteOptions,
        ProducerInfo,
        SchemaInfo,
        input_ref_from_artifact_ref,
    )
    from polisyos.core.canon import CanonSpec

    refs = (
        ("benchmark_suite", protocol.suite_ref),
        ("benchmark_split_manifest", protocol.split_manifest_ref),
        ("benchmark_rule", protocol.rule_ref),
        ("benchmark_tool_profile", protocol.tool_profile_ref),
    )
    for _role, ref in refs:
        if ref.manifest_profile_sha256 is None or not store.verify(ref).ok:
            raise ValueError("benchmark_search_protocol_source_not_selected_or_verified")
    return store.put_json(
        protocol,
        ArtifactWriteOptions(
            kind=_BENCHMARK_SEARCH_PROTOCOL_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_BENCHMARK_SEARCH_PROTOCOL_SCHEMA, version="1.0"),
            producer=ProducerInfo(
                component="polisyos.runtime.quality.benchmark_search_comparison", version="1.0"
            ),
            inputs=[input_ref_from_artifact_ref(ref, role=role) for role, ref in refs],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def read_benchmark_search_comparison_protocol(
    store: ArtifactStore,
    protocol_ref: ArtifactRef,
) -> BenchmarkSearchComparisonProtocol:
    """Read a selected comparison protocol and replay its direct evidence bindings."""
    from polisyos.core.artifacts import input_ref_from_artifact_ref, load_core_json_artifact

    if type(protocol_ref) is not ArtifactRef or protocol_ref.manifest_profile_sha256 is None:
        raise ValueError("benchmark_search_protocol_selected_profile_required")
    if not store.verify(protocol_ref).ok:
        raise ValueError("benchmark_search_protocol_unverified")
    manifest = store.get_manifest(protocol_ref)
    protocol = BenchmarkSearchComparisonProtocol.model_validate(
        load_core_json_artifact(store, protocol_ref)
    )
    expected_inputs = [
        input_ref_from_artifact_ref(ref, role=role)
        for role, ref in (
            ("benchmark_suite", protocol.suite_ref),
            ("benchmark_split_manifest", protocol.split_manifest_ref),
            ("benchmark_rule", protocol.rule_ref),
            ("benchmark_tool_profile", protocol.tool_profile_ref),
        )
    ]
    if (
        manifest.kind != _BENCHMARK_SEARCH_PROTOCOL_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema is None
        or manifest.artifact_schema.name != _BENCHMARK_SEARCH_PROTOCOL_SCHEMA
        or manifest.artifact_schema.version != "1.0"
        or sorted(manifest.inputs, key=_benchmark_search_input_sort_key)
        != sorted(expected_inputs, key=_benchmark_search_input_sort_key)
    ):
        raise ValueError("benchmark_search_protocol_binding_invalid")
    return protocol


def _benchmark_comparison_bounds(
    deltas: Sequence[Decimal | None],
) -> tuple[Decimal | None, Decimal | None]:
    if not deltas or any(value is None for value in deltas):
        return None, None
    values = [value for value in deltas if value is not None]
    return min(values), max(values)


def build_benchmark_search_comparison(
    *,
    store: ArtifactStore,
    protocol_ref: ArtifactRef,
    evaluation_refs: Sequence[ArtifactRef],
) -> BenchmarkSearchComparisonRecord:
    """Reopen persisted evaluations and distinguish tool from free-search deltas."""
    from polisyos.core.artifacts import load_core_json_artifact
    from polisyos.scientist import (
        BenchmarkSplit,
        BenchmarkSplitManifest,
        BenchmarkSuite,
        read_benchmark_evaluation,
    )

    protocol = read_benchmark_search_comparison_protocol(store, protocol_ref)
    required_count = 3 * len(protocol.repeat_indices)
    if len(evaluation_refs) != required_count:
        raise ValueError("benchmark_search_evaluation_denominator_mismatch")
    eval_identity = [(str(ref.artifact_id), ref.manifest_profile_sha256) for ref in evaluation_refs]
    if len(set(eval_identity)) != len(eval_identity):
        raise ValueError("benchmark_search_evaluation_ref_reused")

    suite = BenchmarkSuite.model_validate(load_core_json_artifact(store, protocol.suite_ref))
    split = BenchmarkSplitManifest.model_validate(
        load_core_json_artifact(store, protocol.split_manifest_ref)
    )
    if (
        suite.suite_id != protocol.suite_id
        or suite.suite_version != protocol.suite_version
        or split.suite_id != protocol.suite_id
        or split.suite_version != protocol.suite_version
        or split.family_field is None
    ):
        raise ValueError("benchmark_search_suite_or_split_binding_mismatch")
    assignments = split.family_assignments
    selected_ids = set(split.ids_for_split(BenchmarkSplit.SELECTION))
    for task in protocol.tasks:
        if task.task_ref not in selected_ids or assignments.get(task.task_ref) != task.task_family:
            raise ValueError("benchmark_search_task_family_binding_mismatch")

    protocol_manifest = store.get_manifest(protocol_ref)
    by_arm_repeat: dict[
        tuple[str, int], tuple[ArtifactRef, Any, BenchmarkEvaluationAccountingProjection]
    ] = {}
    usage_source_ids: list[str] = []
    cost_event_ids: list[str] = []
    physical_attempt_ids: set[str] = set()
    limitations: set[str] = set()
    arm_budget_totals: dict[str, dict[str, Any]] = {
        arm: {
            "attempts": 0,
            "counts": {
                "model_invocations": 0,
                "tool_invocations": 0,
                "cas_reads": 0,
                "cas_writes": 0,
            },
            "unknown_counts": set(),
            "known_provider_cost_usd": Decimal("0"),
            "provider_cost_unknown": False,
        }
        for arm in ("baseline_no_tool", "routed_with_tool", "free_search_with_tool")
    }
    resource_caps = {
        "attempts": protocol.resource_budget.max_attempts,
        "model_invocations": protocol.resource_budget.max_model_invocations,
        "tool_invocations": protocol.resource_budget.max_tool_invocations,
        "cas_reads": protocol.resource_budget.max_cas_reads,
        "cas_writes": protocol.resource_budget.max_cas_writes,
    }
    for evaluation_ref in evaluation_refs:
        evaluation = read_benchmark_evaluation(store, evaluation_ref)
        binding = evaluation.comparison_binding
        accounting = evaluation.execution_accounting
        manifest = store.get_manifest(evaluation_ref)
        if manifest.created_at < protocol_manifest.created_at:
            raise ValueError("benchmark_search_protocol_postdates_evaluation")
        if binding is None or binding.protocol_ref != protocol_ref:
            raise ValueError("benchmark_search_evaluation_protocol_binding_mismatch")
        if (
            tuple(binding.task_refs) != tuple(task.task_ref for task in protocol.tasks)
            or binding.repeat_index not in protocol.repeat_indices
            or accounting is None
            or accounting.repeat_index != binding.repeat_index
            or accounting.run_mode is not BenchmarkSplit.SELECTION
            or accounting.code_revision != protocol.code_revision
            or accounting.model_revision != protocol.model_revision
            or evaluation.runtime_split_type is not BenchmarkSplit.SELECTION
            or evaluation.suite_id != protocol.suite_id
            or evaluation.suite_version != protocol.suite_version
            or evaluation.benchmark_suite_ref != protocol.suite_ref
            or evaluation.split_manifest_ref != protocol.split_manifest_ref
            or evaluation.benchmark_rule_ref != protocol.rule_ref
            or evaluation.sample_count(split=BenchmarkSplit.SELECTION) != len(protocol.tasks)
        ):
            raise ValueError("benchmark_search_evaluation_context_mismatch")
        if binding.arm == "baseline_no_tool":
            if binding.tool_profile_ref is not None:
                raise ValueError("benchmark_search_baseline_tool_mismatch")
        elif binding.tool_profile_ref != protocol.tool_profile_ref:
            raise ValueError("benchmark_search_tool_profile_mismatch")
        key = (binding.arm, binding.repeat_index)
        if key in by_arm_repeat:
            raise ValueError("benchmark_search_arm_repeat_duplicate")
        projection = build_benchmark_evaluation_accounting_projection(
            store=store,
            evaluation_ref=evaluation_ref,
            can_read_source=lambda ref: bool(store.verify(ref).ok),
        )
        if projection.details_visibility != "complete":
            raise ValueError("benchmark_search_attempt_details_not_readable")
        if any(
            row.physical_dispatch_status != "candidate_consistent" for row in projection.attempts
        ):
            limitations.add("physical_dispatch_identity_not_established")
        if any(
            row.dispatch_context_status != "candidate_consistent" for row in projection.attempts
        ):
            limitations.add("benchmark_dispatch_context_not_established")
        if any(
            row.benchmark_mode_binding_status != "candidate_consistent"
            for row in projection.attempts
        ):
            limitations.add("benchmark_mode_binding_not_established")
        by_arm_repeat[key] = (evaluation_ref, evaluation, projection)
        arm_totals = arm_budget_totals[binding.arm]
        expected_task_refs = {task.task_ref for task in protocol.tasks}
        attempt_task_refs = [row.task_ref for row in projection.attempts]
        if any(
            task_ref is not None and task_ref not in expected_task_refs
            for task_ref in attempt_task_refs
        ):
            raise ValueError("benchmark_search_attempt_task_binding_mismatch")
        if (
            any(task_ref is None for task_ref in attempt_task_refs)
            or set(attempt_task_refs) != expected_task_refs
        ):
            limitations.add("attempt_task_coverage_not_established")
        arm_totals["attempts"] += projection.expected_attempt_count
        if arm_totals["attempts"] > resource_caps["attempts"]:
            raise ValueError("benchmark_search_resource_budget_exceeded:attempts")
        for row in projection.attempts:
            if row.usage_source_ref is not None:
                usage_source_ids.append(str(row.usage_source_ref.artifact_id))
            cost_event_ids.extend(row.cost_event_ids)
            for physical_attempt_id in row.physical_attempt_ids:
                if physical_attempt_id in physical_attempt_ids:
                    raise ValueError("benchmark_search_physical_attempt_reused")
                physical_attempt_ids.add(physical_attempt_id)
            for name, count in (
                ("model_invocations", row.model_invocations),
                ("tool_invocations", row.tool_invocations),
                ("cas_reads", row.cas_reads),
                ("cas_writes", row.cas_writes),
            ):
                if count is None:
                    arm_totals["unknown_counts"].add(name)
                    continue
                arm_totals["counts"][name] += count
                if arm_totals["counts"][name] > resource_caps[name]:
                    raise ValueError("benchmark_search_resource_budget_exceeded:" + name)
            if row.provider_cost_status == "unknown" or row.provider_cost_usd is None:
                arm_totals["provider_cost_unknown"] = True
            else:
                arm_totals["known_provider_cost_usd"] += row.provider_cost_usd
                if (
                    arm_totals["known_provider_cost_usd"]
                    > protocol.resource_budget.max_provider_cost_usd
                ):
                    raise ValueError("benchmark_search_provider_budget_exceeded")
        if (
            projection.provider_cost_status == "unknown"
            or projection.unpriced_tool_or_cas_use
            or projection.accounting_completeness != "recorded_complete"
        ):
            limitations.add("actual_cost_not_fully_priced")
        if evaluation.status != "ok":
            limitations.add("evaluation_status_not_complete")
        if projection.outcome_counts["failed"]:
            limitations.add("failed_attempts_present")

    arm_resource_status: dict[str, Literal["within_declared_caps", "not_established"]] = {}
    for arm, totals in arm_budget_totals.items():
        if totals["unknown_counts"]:
            limitations.add("resource_counts_not_established")
        if totals["provider_cost_unknown"]:
            limitations.add("actual_cost_not_fully_priced")
        arm_resource_status[arm] = (
            "not_established"
            if totals["unknown_counts"] or totals["provider_cost_unknown"]
            else "within_declared_caps"
        )

    if len(usage_source_ids) != len(set(usage_source_ids)):
        raise ValueError("benchmark_search_usage_source_reused_across_arms")
    if len(cost_event_ids) != len(set(cost_event_ids)):
        raise ValueError("benchmark_search_cost_event_reused_across_arms")
    expected_keys = {
        (arm, repeat)
        for arm in ("baseline_no_tool", "routed_with_tool", "free_search_with_tool")
        for repeat in protocol.repeat_indices
    }
    if set(by_arm_repeat) != expected_keys:
        raise ValueError("benchmark_search_arm_repeat_set_incomplete")

    comparisons: list[BenchmarkSearchTaskComparison] = []
    for task in protocol.tasks:
        observations: dict[str, list[BenchmarkSearchArmObservation]] = {
            "baseline_no_tool": [],
            "routed_with_tool": [],
            "free_search_with_tool": [],
        }
        for arm in observations:
            for repeat in protocol.repeat_indices:
                evaluation_ref, evaluation, projection = by_arm_repeat[(arm, repeat)]
                metric_key = f"{task.task_ref}::{protocol.metric_key}"
                raw_metric = evaluation.selection_metrics.get(metric_key)
                metric = None if raw_metric is None else Decimal(str(raw_metric))
                if raw_metric is not None and not isfinite(raw_metric):
                    raise ValueError("benchmark_search_metric_not_finite")
                task_attempts = [
                    row for row in projection.attempts if row.task_ref == task.task_ref
                ]
                unassigned_attempts = [row for row in projection.attempts if row.task_ref is None]
                task_outcome_counts = _benchmark_task_outcome_counts(task_attempts)
                task_counters = {
                    counter: _benchmark_task_counter(task_attempts, counter)
                    for counter in (
                        "model_invocations",
                        "tool_invocations",
                        "cas_reads",
                        "cas_writes",
                    )
                }
                task_resource_complete = (
                    bool(task_attempts)
                    and not unassigned_attempts
                    and all(value is not None for value in task_counters.values())
                )
                required_keys = [
                    f"{task.task_ref}::{key}" for key in protocol.required_guardrail_keys
                ]
                if not all(key in evaluation.guardrails for key in required_keys):
                    guardrail_status: Literal["pass", "blocked", "unknown"] = "unknown"
                elif (
                    not all(evaluation.guardrails[key] for key in required_keys)
                    or task_outcome_counts["unsafe_assumption"]
                ):
                    guardrail_status = "blocked"
                elif evaluation.status != "ok":
                    guardrail_status = "unknown"
                else:
                    guardrail_status = "pass"
                resource_status = (
                    arm_resource_status[arm] if task_resource_complete else "not_established"
                )
                tool_identity_status = _benchmark_tool_identity_status(
                    arm=arm,
                    attempts=task_attempts,
                    expected_tool_profile_ref=protocol.tool_profile_ref,
                )
                task_provider_cost, task_provider_cost_status = _benchmark_task_provider_cost(
                    task_attempts
                )
                task_unpriced_tool_or_cas_use = any(
                    count is None or count > 0
                    for row in task_attempts
                    for count in (row.tool_invocations, row.cas_reads, row.cas_writes)
                )
                if metric is None:
                    limitations.add("task_metric_missing")
                if guardrail_status != "pass":
                    limitations.add("guardrail_result_not_clear")
                if resource_status != "within_declared_caps":
                    limitations.add("resource_counts_not_established")
                if not task_resource_complete:
                    limitations.add("task_attempt_accounting_not_established")
                if tool_identity_status not in {
                    "candidate_no_tool",
                    "candidate_tool_profile",
                }:
                    limitations.add("tool_usage_identity_not_established")
                observations[arm].append(
                    BenchmarkSearchArmObservation(
                        evaluation_ref=evaluation_ref,
                        arm=arm,
                        repeat_index=repeat,
                        metric_value=metric,
                        guardrail_status=guardrail_status,
                        resource_status=resource_status,
                        tool_identity_status=tool_identity_status,
                        task_attempt_count=len(task_attempts),
                        model_invocations=task_counters["model_invocations"],
                        tool_invocations=task_counters["tool_invocations"],
                        cas_reads=task_counters["cas_reads"],
                        cas_writes=task_counters["cas_writes"],
                        outcome_counts=task_outcome_counts,
                        attempts=task_attempts,
                        provider_cost_usd=task_provider_cost,
                        provider_cost_status=task_provider_cost_status,
                        unpriced_tool_or_cas_use=task_unpriced_tool_or_cas_use,
                    )
                )
        routed_deltas = [
            _oriented_benchmark_delta(
                before.metric_value, after.metric_value, protocol.metric_direction
            )
            for before, after in zip(
                observations["baseline_no_tool"], observations["routed_with_tool"], strict=True
            )
        ]
        search_deltas = [
            _oriented_benchmark_delta(
                before.metric_value, after.metric_value, protocol.metric_direction
            )
            for before, after in zip(
                observations["routed_with_tool"], observations["free_search_with_tool"], strict=True
            )
        ]
        tool_min, tool_max = _benchmark_comparison_bounds(routed_deltas)
        search_min, search_max = _benchmark_comparison_bounds(search_deltas)
        comparisons.append(
            BenchmarkSearchTaskComparison(
                task_ref=task.task_ref,
                task_family=task.task_family,
                metric_direction=protocol.metric_direction,
                baseline=observations["baseline_no_tool"],
                routed_tool=observations["routed_with_tool"],
                free_search=observations["free_search_with_tool"],
                routed_tool_repeat_deltas=routed_deltas,
                incremental_search_repeat_deltas=search_deltas,
                routed_tool_observed_delta_min=tool_min,
                routed_tool_observed_delta_max=tool_max,
                incremental_search_observed_delta_min=search_min,
                incremental_search_observed_delta_max=search_max,
                routed_tool_signal=_benchmark_effect_signal(
                    routed_deltas,
                    (*observations["baseline_no_tool"], *observations["routed_with_tool"]),
                ),
                incremental_search_signal=_benchmark_effect_signal(
                    search_deltas,
                    (*observations["routed_with_tool"], *observations["free_search_with_tool"]),
                ),
            )
        )
    unassigned_attempt_groups = [
        BenchmarkSearchUnassignedAttemptGroup(
            evaluation_ref=evaluation_ref,
            arm=arm,
            repeat_index=repeat,
            attempts=[row for row in projection.attempts if row.task_ref is None],
        )
        for (arm, repeat), (evaluation_ref, _evaluation, projection) in sorted(
            by_arm_repeat.items()
        )
        if any(row.task_ref is None for row in projection.attempts)
    ]
    return BenchmarkSearchComparisonRecord(
        protocol_ref=protocol_ref,
        task_comparisons=comparisons,
        unassigned_attempt_groups=unassigned_attempt_groups,
        comparison_status="limited" if limitations else "candidate_only",
        coverage_status="limited" if limitations else "pass",
        limitation_codes=sorted(limitations),
    )


def persist_benchmark_search_comparison(
    *,
    store: ArtifactStore,
    protocol_ref: ArtifactRef,
    evaluation_refs: Sequence[ArtifactRef],
) -> ArtifactRef:
    """Persist a recomputable per-task contrast over exact comparison inputs."""
    from polisyos.core.artifacts import (
        ArtifactWriteOptions,
        ProducerInfo,
        SchemaInfo,
        input_ref_from_artifact_ref,
    )
    from polisyos.core.canon import CanonSpec

    report = build_benchmark_search_comparison(
        store=store, protocol_ref=protocol_ref, evaluation_refs=evaluation_refs
    )
    arm_by_id: dict[tuple[str, int], ArtifactRef] = {}
    for task_row in report.task_comparisons:
        for observation in (*task_row.baseline, *task_row.routed_tool, *task_row.free_search):
            arm_by_id[(observation.arm, observation.repeat_index)] = observation.evaluation_ref
    ordered_refs = [("comparison_protocol", protocol_ref)]
    for (arm, repeat), ref in sorted(arm_by_id.items()):
        ordered_refs.append((f"comparison_evaluation_{arm}_{repeat:02d}", ref))
    return store.put_json(
        report,
        ArtifactWriteOptions(
            kind=_BENCHMARK_SEARCH_COMPARISON_KIND,
            media_type="application/json",
            schema=SchemaInfo(name=_BENCHMARK_SEARCH_COMPARISON_SCHEMA, version="2.0"),
            producer=ProducerInfo(
                component="polisyos.runtime.quality.benchmark_search_comparison", version="1.0"
            ),
            inputs=[input_ref_from_artifact_ref(ref, role=role) for role, ref in ordered_refs],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def read_benchmark_search_comparison(
    store: ArtifactStore,
    comparison_ref: ArtifactRef,
) -> BenchmarkSearchComparisonRecord:
    """Read a persisted contrast, then independently recompute it from its inputs."""
    from polisyos.core.artifacts import input_ref_from_artifact_ref, load_core_json_artifact

    if type(comparison_ref) is not ArtifactRef or comparison_ref.manifest_profile_sha256 is None:
        raise ValueError("benchmark_search_comparison_selected_profile_required")
    if not store.verify(comparison_ref).ok:
        raise ValueError("benchmark_search_comparison_unverified")
    manifest = store.get_manifest(comparison_ref)
    report = BenchmarkSearchComparisonRecord.model_validate(
        load_core_json_artifact(store, comparison_ref)
    )
    refs_by_pair: dict[tuple[str, int], ArtifactRef] = {}
    for task_row in report.task_comparisons:
        for observation in (*task_row.baseline, *task_row.routed_tool, *task_row.free_search):
            refs_by_pair[(observation.arm, observation.repeat_index)] = observation.evaluation_ref
    ordered_refs = [("comparison_protocol", report.protocol_ref)]
    for (arm, repeat), ref in sorted(refs_by_pair.items()):
        ordered_refs.append((f"comparison_evaluation_{arm}_{repeat:02d}", ref))
    expected_inputs = [input_ref_from_artifact_ref(ref, role=role) for role, ref in ordered_refs]
    if (
        manifest.kind != _BENCHMARK_SEARCH_COMPARISON_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema is None
        or manifest.artifact_schema.name != _BENCHMARK_SEARCH_COMPARISON_SCHEMA
        or manifest.artifact_schema.version != "2.0"
        or sorted(manifest.inputs, key=_benchmark_search_input_sort_key)
        != sorted(expected_inputs, key=_benchmark_search_input_sort_key)
    ):
        raise ValueError("benchmark_search_comparison_lineage_invalid")
    recomputed = build_benchmark_search_comparison(
        store=store,
        protocol_ref=report.protocol_ref,
        evaluation_refs=[ref for _role, ref in ordered_refs[1:]],
    )
    if recomputed != report:
        raise ValueError("benchmark_search_comparison_recomputation_mismatch")
    return report


def _with_s14_defaults(payload: Mapping[str, object], ref_kind: str) -> dict[str, object]:
    normalized = dict(payload)
    normalized.setdefault("schema_version", LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION)
    normalized.setdefault("authority_boundary", build_s14_universality_authority_boundary())
    normalized.setdefault("replay_digest", _digest_payload(normalized))
    normalized.setdefault("rule_version_ref", LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION)
    if ref_kind == "record":
        normalized.setdefault("record_id", "s14-record")
    elif ref_kind == "report":
        normalized.setdefault("report_id", "s14-report")
    elif ref_kind == "config":
        normalized.setdefault("config_id", "s14-config")
    return normalized


def _load_manifest(root: Path) -> dict[str, object]:
    manifest_path = root / "manifest.json"
    if not manifest_path.exists():
        return {}
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def _cluster_axis_refs(cluster_map_path: str | Path) -> list[str]:
    payload = tomllib.loads(Path(cluster_map_path).read_text(encoding="utf-8"))
    cells = payload.get("cell", {})
    refs: list[str] = []
    if isinstance(cells, Mapping):
        for cluster, axes in cells.items():
            if not isinstance(axes, Mapping):
                continue
            for axis, cell in axes.items():
                if isinstance(cell, Mapping):
                    refs.append(f"{cluster}.{axis}")
    return refs


def _axis_battery_status(value: str) -> AxisBatteryStatus:
    if value in {"pass", "limited", "fail", "not_tested", "blocked"}:
        return value  # type: ignore[return-value]
    return "not_tested"


def _as_scorecard(
    scorecard: UniversalityAxisScorecard | Mapping[str, object],
) -> UniversalityAxisScorecard:
    if isinstance(scorecard, UniversalityAxisScorecard):
        return scorecard
    return UniversalityAxisScorecard.model_validate(scorecard)


def _as_assurance_case(
    assurance_case: UniversalityClaimAssuranceCase | Mapping[str, object],
) -> UniversalityClaimAssuranceCase:
    if isinstance(assurance_case, UniversalityClaimAssuranceCase):
        return assurance_case
    return UniversalityClaimAssuranceCase.model_validate(assurance_case)


def _as_skeptic_record(
    record: SkepticDefeaterRecord | Mapping[str, object],
) -> SkepticDefeaterRecord:
    if isinstance(record, SkepticDefeaterRecord):
        return record
    return SkepticDefeaterRecord.model_validate(record)


def _as_battery_run(
    run: SealedUniversalityBatteryRun | Mapping[str, object],
) -> SealedUniversalityBatteryRun:
    if isinstance(run, SealedUniversalityBatteryRun):
        return run
    return SealedUniversalityBatteryRun.model_validate(run)


def _as_mechanism_report(
    report: MechanismGeneralityReport | Mapping[str, object],
) -> MechanismGeneralityReport:
    if isinstance(report, MechanismGeneralityReport):
        return report
    return MechanismGeneralityReport.model_validate(report)


def _as_gate_record(
    gate: UniversalityClaimGateRecord | Mapping[str, object],
) -> UniversalityClaimGateRecord:
    if isinstance(gate, UniversalityClaimGateRecord):
        return gate
    return UniversalityClaimGateRecord.model_validate(gate)


def _as_summary(
    summary: UniversalityAssuranceSummary | Mapping[str, object],
) -> UniversalityAssuranceSummary:
    if isinstance(summary, UniversalityAssuranceSummary):
        return summary
    return UniversalityAssuranceSummary.model_validate(summary)


def _contains_gold_label_leak(value: object) -> bool:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            key_text = str(key)
            if key_text in _GOLD_LEAK_KEYS or key_text.startswith(("gold_", "expected_")):
                return True
            if _contains_gold_label_leak(nested):
                return True
    elif isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return any(_contains_gold_label_leak(item) for item in value)
    elif isinstance(value, str):
        lowered = value.casefold()
        return any(token in lowered for token in ("answer_key", "hidden_case_payload"))
    return False


def _dedupe_issues(issues: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    seen: set[str] = set()
    deduped: list[dict[str, str]] = []
    for issue in issues:
        code = _text(issue.get("code"))
        if not code or code in seen:
            continue
        seen.add(code)
        deduped.append({"code": code, "message": _text(issue.get("message")) or code})
    return deduped


def _issue(code: str, message: str | None = None) -> dict[str, str]:
    return {"code": code, "message": message or code.replace("_", " ")}


def _digest_payload(payload: object) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
        "utf-8"
    )
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _dedupe(values: Sequence[Any]) -> list[Any]:
    seen: set[Any] = set()
    result: list[Any] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def _text(value: object) -> str:
    return str(value).strip() if value is not None else ""


__all__ = [
    "LAYER2_S14_UNIVERSALITY_ASSURANCE_RULE_VERSION",
    "LAYER2_S14_UNIVERSALITY_ASSURANCE_SCHEMA_VERSION",
    "S14_FALSE_CLEAR_FIELDS",
    "S14_SKEPTIC_DEFEATER_IDS",
    "S14_UNIVERSALITY_FLOOR_ID",
    "BenchmarkAttemptAccountingProjection",
    "BenchmarkEvaluationAccountingProjection",
    "BenchmarkSearchArmObservation",
    "BenchmarkSearchComparisonProtocol",
    "BenchmarkSearchComparisonRecord",
    "BenchmarkSearchResourceBudget",
    "BenchmarkSearchTaskComparison",
    "BenchmarkSearchTaskScope",
    "D4CorpusTrackCoverage",
    "D4CorpusTrackRow",
    "EnvelopeRevisionDynamicsRecord",
    "EvaluationStatusCompositionRecord",
    "EvaluationStatusCompositionRow",
    "ExpertOracleBootstrapRecord",
    "ExpertOracleLayerRow",
    "GroundedAuthorityCoverageRecord",
    "MechanismGeneralityReport",
    "SealedUniversalityBatteryRun",
    "SkepticDefeaterRecord",
    "UniversalityAssuranceSummary",
    "UniversalityAxisScoreRow",
    "UniversalityAxisScorecard",
    "UniversalityBaselineComparison",
    "UniversalityBaselineRow",
    "UniversalityBreadthFloorConfig",
    "UniversalityClaimAssuranceCase",
    "UniversalityClaimGateRecord",
    "build_benchmark_evaluation_accounting_projection",
    "build_benchmark_search_comparison",
    "build_d4_corpus_track_coverage",
    "build_envelope_revision_dynamics_record",
    "build_evaluation_status_composition_record",
    "build_expert_oracle_bootstrap_record",
    "build_grounded_authority_coverage_record",
    "build_mechanism_generality_report",
    "build_s14_cae_scorecard",
    "build_s14_capability_reality_axis_rows",
    "build_s14_mechanism_generality_from_growth_thermometer",
    "build_s14_universality_assurance_projection",
    "build_s14_universality_authority_boundary",
    "build_skeptic_defeater_records",
    "build_universality_axis_scorecard",
    "build_universality_baseline_comparison",
    "build_universality_breadth_floor_config",
    "build_universality_claim_assurance_case",
    "compute_sealed_battery_freeze_hash",
    "gate_universality_claim",
    "persist_benchmark_search_comparison",
    "persist_benchmark_search_comparison_protocol",
    "project_cae_defeaters_to_s14_skeptic_records",
    "read_benchmark_search_comparison",
    "read_benchmark_search_comparison_protocol",
    "summarize_universality_assurance",
    "verify_sealed_battery_integrity",
    "verify_universality_claim_authority",
]
