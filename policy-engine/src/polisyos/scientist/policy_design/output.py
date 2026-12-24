"""Typed policy-output artifacts and bundle builder."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from polisyos.core.artifacts import (
    ArtifactStore,
    ProducerInfo,
    artifact_ref_for_manifest,
    read_core_manifest_profile,
)
from polisyos.core.artifacts.manifest import (
    ArtifactManifest,
    ArtifactRef,
    InputRef,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts.ic_verification import ICVerificationCertificateRef
from polisyos.core.contracts.scientist import (
    ChampionPolicyDossierRef,
    ConstraintSatisfactionReportRef,
    DecisionReadinessContractRef,
    GovernanceAccountabilityArtifactRef,
    GovernanceGatePacketRef,
    ImplementationPlanRef,
    PolicyArtifactBundleRef,
    PolicyBriefRef,
    PolicyFrontierReportRef,
    RejectedAlternativesSummaryRef,
    ReplayableAuditBundleRef,
    StressTestReportRef,
    SubgroupImpactReportRef,
    TransportabilityReportRef,
    UncertaintyReportRef,
)
from polisyos.ir.analytics.cross_graph import CrossGraphEvidenceProfile, TransportStatus
from polisyos.ir.analytics.distributional import (
    DistributionalReport,
    ImpactDirection,
)
from polisyos.ir.registry.refs import (
    FiscalFeedbackLinkRef,
    IncentiveCompatibilityCertificateRef,
    MechanismWelfareLossBoundRef,
    OptimizationAmbiguityCertificateRef,
    WelfareBundleRef,
)
from polisyos.scientist.evidence.claims.head_index import ClaimLedgerOwnerPort
from polisyos.scientist.evidence.claims.models import ClaimLedger
from polisyos.scientist.evidence.claims.projections import project_policy_artifact_bundle_claims
from polisyos.scientist.governance.calibration_validation import (
    CalibrationValidationBundle,
    NativePredictionDiagnosticBundle,
)
from polisyos.scientist.methods.autotune.pareto import ParetoHypervolumeIndicator
from polisyos.scientist.methods.doe.stress_report import StressTestReport
from polisyos.scientist.methods.search.artifact_minimality import (
    ArtifactFunction,
    ArtifactMinimalityMixin,
    artifact_functions_field,
)
from polisyos.scientist.methods.search.contracts import (
    ParetoBasisScope,
    ParetoViewAssessment,
    ParetoViewProjection,
)
from polisyos.scientist.methods.search.judge_stack import JudgeVerdict, PolicyPromotionResult
from polisyos.scientist.methods.search.pareto_registry import (
    ParetoRegistrySnapshot,
    ParetoView,
)
from polisyos.scientist.methods.search.readiness import DecisionReadiness, DecisionReadinessContract
from polisyos.scientist.methods.search.uncertainty import UncertaintyEnvelope
from polisyos.scientist.policy_design.objectives import PolicyEvaluationVector
from polisyos.scientist.policy_design.phase3 import (
    Phase3CertificateStatus,
    phase3_gate_reference_blockers,
)
from polisyos.scientist.policy_design.schema import (
    MonitoringSignalSpec,
    PolicyCandidateSchema,
    RolloutStep,
    load_policy_candidate_schema,
)


class TradeoffRow(BaseModel):
    """Tradeoff row public type."""

    model_config = ConfigDict(extra="forbid")

    axis: str = Field(min_length=1)
    champion_value: str = Field(min_length=1)
    comparator_value: str | None = None
    rationale: str = Field(min_length=1)


class PolicyRiskNote(BaseModel):
    """Policy risk note public type."""

    model_config = ConfigDict(extra="forbid")

    risk_id: str = Field(default_factory=lambda: f"risk_{uuid4().hex[:10]}")
    title: str = Field(min_length=1)
    severity: str = Field(min_length=1)
    description: str = Field(min_length=1)
    impacted_groups: list[str] = Field(default_factory=list)
    surfaced_assumptions: list[str] = Field(default_factory=list)


class RecommendedAction(BaseModel):
    """Recommended action public type."""

    model_config = ConfigDict(extra="forbid")

    action_id: str = Field(default_factory=lambda: f"action_{uuid4().hex[:10]}")
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    priority: str = Field(default="medium", min_length=1)


class _SchemaVersionedModel(Protocol):
    """Minimal schema surface shared by persisted policy artifact models."""

    @property
    def schema_version(self) -> str: ...


class PolicyBrief(ArtifactMinimalityMixin):
    """Policy brief public type."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    brief_id: str = Field(default_factory=lambda: f"brief_{uuid4().hex[:12]}")
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.PROMOTION_GATING,
        )
    )
    title: str = Field(min_length=1)
    audience: str = Field(default="decision_maker", min_length=1)
    executive_summary: str = Field(min_length=1)
    readiness_level: str = Field(min_length=1)
    surfaced_assumptions: list[str] = Field(default_factory=list)
    uncertainty_highlights: list[str] = Field(default_factory=list)
    subgroup_harms: list[str] = Field(default_factory=list)
    hard_constraint_notes: list[str] = Field(default_factory=list)
    tradeoffs: list[TradeoffRow] = Field(default_factory=list)
    risks: list[PolicyRiskNote] = Field(default_factory=list)
    recommended_actions: list[RecommendedAction] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


PolicyBriefTextField = Literal[
    "title",
    "audience",
    "executive_summary",
    "readiness_level",
    "surfaced_assumptions",
    "uncertainty_highlights",
    "subgroup_harms",
    "hard_constraint_notes",
    "tradeoffs",
    "risks",
    "recommended_actions",
]


class TranslatorClaimBasis(BaseModel):
    """A typed report field available to constrain translated policy text.

    This basis describes what the report records. It does not certify that the
    report's underlying evidence is true or independently verified.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[
        "objective", "constraint", "subgroup_impact", "uncertainty", "assumption", "human_review"
    ]
    source_field: str = Field(min_length=1)
    source_schema_version: str = Field(min_length=1)
    source: str | None = None
    subject: str = Field(min_length=1)
    direction: str | None = None
    status: str | None = None
    observed_value: bool | float | str | None = None
    threshold: float | None = None
    group: str | None = None
    unit: str | None = None
    time_scope: str | None = None
    modality: str | None = None
    unresolved_dimensions: list[str] = Field(default_factory=list)
    limitation: str = Field(min_length=1)

    def render_caption(self) -> str:
        """Render a literal caption from the recorded fields and name missing scope."""
        if self.kind == "human_review":
            return (
                "Human review is required by the readiness contract; completion is not established."
            )
        if self.kind == "assumption":
            return f"Required assumption recorded: {self.subject}. Its validity is not established here."
        if self.kind == "constraint":
            parts = [f"{self.subject}: status {self.status or 'unknown'}"]
            if self.observed_value is not None:
                parts.append(f"observed {self.observed_value}")
            if self.threshold is not None:
                parts.append(f"threshold {self.threshold}")
            parts.extend(["unit not established", "time scope not established"])
            return "; ".join(parts) + "."
        if self.kind == "subgroup_impact":
            direction = self.direction or "direction unknown"
            magnitude = (
                f", reported value {self.observed_value}" if self.observed_value is not None else ""
            )
            return (
                f"{self.group or self.subject}: reported {direction} impact{magnitude}; "
                "unit and time scope are not established."
            )
        if self.kind == "uncertainty":
            value = f" {self.observed_value}" if self.observed_value is not None else " unknown"
            return (
                f"{self.subject}: reported uncertainty level{value}; scale and time scope "
                "are not established."
            )
        value = f" {self.observed_value}" if self.observed_value is not None else " unknown"
        return (
            f"{self.subject}: reported objective value{value}; direction, unit, and time scope "
            "are not established."
        )


class TranslatorCandidateSection(BaseModel):
    """Text that remains a candidate or conflicts with its typed report basis."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: PolicyBriefTextField
    item_index: int | None = Field(default=None, ge=0)
    disposition: Literal["candidate", "conflicted"] = "candidate"
    finding_codes: list[str] = Field(default_factory=list)
    candidate_text: str | None = None


class TranslatorComplianceFinding(BaseModel):
    """One bounded contradiction found in candidate PolicyBrief text."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    severity: str = Field(default="blocker", min_length=1)
    candidate_fields: list[PolicyBriefTextField] = Field(default_factory=list)
    candidate_item_index: int | None = Field(default=None, ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ConstraintSatisfactionEntry(BaseModel):
    """One feasibility row showing how a single policy constraint was evaluated."""

    model_config = ConfigDict(extra="forbid")

    constraint_name: str = Field(min_length=1)
    status: str = Field(min_length=1)
    observed_value: float | None = None
    threshold: float | None = None
    margin: float | None = None
    source: str | None = None


class SubgroupImpactEntry(BaseModel):
    """Distributional impact row for one subgroup touched by a candidate policy."""

    model_config = ConfigDict(extra="forbid")

    subgroup_id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    direction: str = Field(min_length=1)
    net_impact: float = 0.0
    vulnerable: bool = False


class PolicyFrontierEntry(BaseModel):
    """One candidate on the shared policy frontier, including objectives and constraint status."""

    model_config = ConfigDict(extra="forbid")

    candidate_hash: str = Field(min_length=1)
    candidate_id: str | None = None
    policy_family: str | None = None
    view_membership: list[str] = Field(default_factory=list)
    primary_objectives: dict[str, float] = Field(default_factory=dict)
    constraint_statuses: dict[str, str] = Field(default_factory=dict)
    readiness_level: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class PolicyFrontierReport(ArtifactMinimalityMixin):
    """Frontier snapshot used to compare candidate families and preserve cross-run search context."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0", "3.0", "3.1"] = "3.1"
    loop_id: str = Field(min_length=1)
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.ROUTING,
            ArtifactFunction.CROSS_RUN_LEARNING,
        )
    )
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    global_frontier: list[PolicyFrontierEntry] = Field(default_factory=list)
    candidate_frontier: list[PolicyFrontierEntry] = Field(default_factory=list)
    source_feasible_candidate_hashes: tuple[str, ...] | None = None
    eligibility_unknown_candidate_hashes: tuple[str, ...] = ()
    view_membership: dict[str, list[str]] = Field(default_factory=dict)
    view_projections: dict[str, ParetoViewProjection] = Field(default_factory=dict)
    candidate_hypervolume_by_view: dict[str, ParetoHypervolumeIndicator] = Field(
        default_factory=dict, exclude_if=lambda indicators: not indicators
    )
    metadata: dict[str, Any] = Field(default_factory=dict)

    def historical_v1_payload(self) -> dict[str, Any]:
        """Project the original persisted report shape for historical replay."""
        if self.schema_version != "1.0":
            raise ValueError("historical v1 serialization requires a v1 report")
        payload = self.model_dump(mode="python", exclude_none=True)
        payload.pop("candidate_frontier", None)
        payload.pop("source_feasible_candidate_hashes", None)
        payload.pop("eligibility_unknown_candidate_hashes", None)
        payload.pop("view_projections", None)
        payload.pop("candidate_hypervolume_by_view", None)
        return payload

    @model_validator(mode="after")
    def _validate_projection_schema(self) -> PolicyFrontierReport:
        """Require the full eligible denominator in new persisted reports."""
        if self.schema_version != "3.1" and (
            self.candidate_hypervolume_by_view
            or any(
                projection.candidate_assessment is not None
                for projection in self.view_projections.values()
            )
        ):
            raise ValueError("candidate Pareto diagnostics require a v3.1 frontier report")
        for key in self.candidate_hypervolume_by_view:
            projection = self.view_projections.get(key)
            if (
                projection is None
                or projection.candidate_assessment is None
                or projection.candidate_assessment.coverage_status != "complete"
            ):
                raise ValueError("candidate hypervolume requires complete numerical coverage")
        if self.schema_version in {"3.0", "3.1"}:
            projection = self.view_projections.get("global_feasible")
            if projection is None:
                raise ValueError("v3 frontier report requires the global_feasible projection")
            if self.source_feasible_candidate_hashes is None:
                raise ValueError("v3 frontier report requires the source feasible denominator")
            source_feasible = set(self.source_feasible_candidate_hashes)
            unknown = set(self.eligibility_unknown_candidate_hashes)
            eligible = set(projection.eligible_candidate_hashes)
            if set(self.view_membership) != set(self.view_projections):
                raise ValueError("v3 frontier report view membership must cover every projection")
            for view_key, view_projection in self.view_projections.items():
                members = self.view_membership[view_key]
                if view_projection.view != view_key:
                    raise ValueError("v3 frontier report projection key and view disagree")
                if len(set(members)) != len(members) or set(members) != set(
                    view_projection.ranked_frontier_hashes
                ):
                    raise ValueError(
                        "v3 frontier report view membership disagrees with ranked identities"
                    )
                if (
                    view_key != "global_feasible"
                    and not set(view_projection.eligible_candidate_hashes) <= source_feasible
                ):
                    raise ValueError(
                        "v3 frontier report view exceeds the source feasible denominator"
                    )
            if len(source_feasible) != len(self.source_feasible_candidate_hashes):
                raise ValueError("frontier report repeats a source feasible candidate")
            if len(unknown) != len(self.eligibility_unknown_candidate_hashes):
                raise ValueError("frontier report repeats an eligibility-unknown candidate")
            if source_feasible & unknown:
                raise ValueError("source feasible and eligibility-unknown identities overlap")
            denominator_limited = source_feasible != eligible or bool(unknown)
            if denominator_limited != (projection.assessment.status == "denominator_limited"):
                raise ValueError("Pareto denominator reconciliation status does not match source")
            ranked = {entry.candidate_hash for entry in self.global_frontier}
            candidate = {entry.candidate_hash for entry in self.candidate_frontier}
            if ranked != set(projection.ranked_frontier_hashes):
                raise ValueError(
                    "global frontier entries do not match ranked projection identities"
                )
            expected_candidate = (
                (
                    set(projection.candidate_frontier_hashes) & source_feasible
                    if projection.assessment.status != "complete"
                    else set()
                )
                | (source_feasible - eligible)
                | unknown
            )
            if candidate != expected_candidate:
                raise ValueError(
                    "candidate frontier entries do not bind eligible and eligibility-unknown identities"
                )
            if len(ranked) != len(self.global_frontier) or len(candidate) != len(
                self.candidate_frontier
            ):
                raise ValueError("frontier report repeats a candidate identity")
        return self


class ChampionPolicyDossier(ArtifactMinimalityMixin):
    """Champion policy dossier public type."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    dossier_id: str = Field(default_factory=lambda: f"dossier_{uuid4().hex[:12]}")
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.PROMOTION_GATING,
            ArtifactFunction.REPLAY_AUDIT,
        )
    )
    candidate_id: str = Field(min_length=1)
    candidate_hash: str = Field(min_length=1)
    readiness_level: str = Field(min_length=1)
    executive_summary: str = Field(min_length=1)
    objective_summary: dict[str, float] = Field(default_factory=dict)
    constraint_summary: list[ConstraintSatisfactionEntry] = Field(default_factory=list)
    subgroup_harms: list[str] = Field(default_factory=list)
    surfaced_assumptions: list[str] = Field(default_factory=list)
    uncertainty_summary: dict[str, float] = Field(default_factory=dict)
    transport_summary: dict[str, Any] = Field(default_factory=dict)
    governance_summary: dict[str, Any] = Field(default_factory=dict)
    stress_summary: dict[str, Any] = Field(default_factory=dict)
    calibration_validation_summary: dict[str, Any] = Field(default_factory=dict)
    accountability_summary: dict[str, Any] = Field(default_factory=dict)
    recommended_actions: list[RecommendedAction] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ConstraintSatisfactionReport(ArtifactMinimalityMixin):
    """Candidate-level feasibility report showing which constraints still block rollout."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    candidate_id: str = Field(min_length=1)
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.PROMOTION_GATING,
        )
    )
    feasible: bool
    blocking_reasons: list[str] = Field(default_factory=list)
    constraints: list[ConstraintSatisfactionEntry] = Field(default_factory=list)
    findings: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SubgroupImpactReport(ArtifactMinimalityMixin):
    """Candidate-level equity summary covering harmed groups, beneficiaries, and inequality shift."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    candidate_id: str = Field(min_length=1)
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.PROMOTION_GATING,
        )
    )
    harmed_subgroups: list[SubgroupImpactEntry] = Field(default_factory=list)
    benefiting_subgroups: list[SubgroupImpactEntry] = Field(default_factory=list)
    inequality_delta: float | None = None
    notes: list[str] = Field(default_factory=list)


class UncertaintyReport(ArtifactMinimalityMixin):
    """Readiness summary with the exact typed envelope used to compute uncertainty levels."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.1", pattern=r"^\d+\.\d+$")
    candidate_id: str = Field(min_length=1)
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.ROUTING,
            ArtifactFunction.PROMOTION_GATING,
        )
    )
    readiness_level: str = Field(min_length=1)
    uncertainties: dict[str, float] = Field(default_factory=dict)
    source_envelope: UncertaintyEnvelope | None = None
    summary_notes: list[str] = Field(default_factory=list)
    binding_types: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_source_envelope_projection(self) -> UncertaintyReport:
        if self.source_envelope is None:
            return self
        expected = {
            uncertainty_type.value: estimate.level
            for uncertainty_type, estimate in self.source_envelope.uncertainties.items()
        }
        expected_binding_types = sorted(
            uncertainty_type.value
            for uncertainty_type, estimate in self.source_envelope.uncertainties.items()
            if estimate.level >= 0.5
        )
        if self.uncertainties != expected or self.binding_types != expected_binding_types:
            raise ValueError("uncertainty_report_projection_mismatch")
        return self


class TranslatorComplianceDiagnosticReport(BaseModel):
    """Persist structured compliance inputs and candidate text without granting authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    run_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1)
    candidate_hash: str = Field(min_length=1)
    candidate: PolicyCandidateSchema
    candidate_audience: str = Field(min_length=1)
    authority_purpose: Literal["translator_compliance_diagnostic_only"] = (
        "translator_compliance_diagnostic_only"
    )
    promotion_effect: Literal["none"] = "none"
    publication_status: Literal["not_published"] = "not_published"
    outcome: Literal["candidate", "blocked"]
    compliance_passed: bool
    candidate_brief: PolicyBrief
    constraint_report: ConstraintSatisfactionReport
    subgroup_report: SubgroupImpactReport
    uncertainty_report: UncertaintyReport
    frontier_report: PolicyFrontierReport | None = None
    claim_basis: list[TranslatorClaimBasis] = Field(default_factory=list)
    candidate_sections: list[TranslatorCandidateSection] = Field(default_factory=list)
    findings: list[TranslatorComplianceFinding] = Field(default_factory=list)
    source_refs: dict[str, ArtifactRef] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_report_bindings(self) -> TranslatorComplianceDiagnosticReport:
        if self.candidate.candidate_id != self.candidate_id:
            raise ValueError("diagnostic candidate id does not match its typed candidate")
        if self.candidate.candidate_hash() != self.candidate_hash:
            raise ValueError("diagnostic candidate hash does not match its typed candidate")
        if self.candidate_audience != self.candidate_brief.audience:
            raise ValueError("diagnostic audience does not match its candidate brief")
        if self.compliance_passed != (self.outcome == "candidate"):
            raise ValueError("diagnostic outcome does not match compliance status")
        for report_name, report in (
            ("constraint", self.constraint_report),
            ("subgroup", self.subgroup_report),
            ("uncertainty", self.uncertainty_report),
        ):
            if report.candidate_id != self.candidate_id:
                raise ValueError(f"diagnostic {report_name} report belongs to another candidate")
        frontier_ref = self.source_refs.get("frontier_report")
        if self.frontier_report is None and frontier_ref is not None:
            raise ValueError("diagnostic frontier ref has no validated report")
        if self.frontier_report is not None and (
            frontier_ref is None or frontier_ref.kind != "scientist.policy_frontier_report"
        ):
            raise ValueError("diagnostic frontier report lacks its validated source ref")
        return self


class TransportabilityReport(ArtifactMinimalityMixin):
    """Assessment of whether supporting evidence transfers to the target deployment context."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    candidate_id: str = Field(min_length=1)
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.PROMOTION_GATING,
        )
    )
    evidence_depth: str = Field(min_length=1)
    transport_status: str = Field(min_length=1)
    unsupported_needs: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)


class GovernanceGatePacket(ArtifactMinimalityMixin):
    """Governance gate packet public type."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    candidate_id: str = Field(min_length=1)
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.PROMOTION_GATING,
            ArtifactFunction.REPLAY_AUDIT,
        )
    )
    judge_composite_decision: str = Field(min_length=1)
    readiness_level: str = Field(min_length=1)
    governance_issues: list[str] = Field(default_factory=list)
    critical_failures: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    translator_compliance_passed: bool | None = None
    translator_compliance_failures: list[str] = Field(default_factory=list)
    translator_claim_basis: list[TranslatorClaimBasis] = Field(default_factory=list)
    translator_candidate_sections: list[TranslatorCandidateSection] = Field(default_factory=list)
    defer_to_human: bool = False
    phase3_gate: Phase3CertificateStatus = Field(default_factory=Phase3CertificateStatus.missing)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ImplementationPlan(ArtifactMinimalityMixin):
    """Rollout plan that turns a candidate into ordered steps, monitors, and fallback actions."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    candidate_id: str = Field(min_length=1)
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.PROMOTION_GATING,
        )
    )
    rollout_steps: list[RolloutStep] = Field(default_factory=list)
    monitoring_plan: list[MonitoringSignalSpec] = Field(default_factory=list)
    fallback_variant_ids: list[str] = Field(default_factory=list)
    recommended_actions: list[RecommendedAction] = Field(default_factory=list)


class RejectedAlternativeEntry(BaseModel):
    """Near-frontier policy alternative annotated with why it lost to the selected candidate."""

    model_config = ConfigDict(extra="forbid")

    candidate_hash: str = Field(min_length=1)
    candidate_id: str | None = None
    policy_family: str | None = None
    reason: str = Field(min_length=1)
    near_frontier: bool = False
    disposition: Literal[
        "dominated", "dominated_near_frontier", "infeasible", "candidate_only", "unassessed"
    ] = "dominated"


class RejectedAlternativesSummary(ArtifactMinimalityMixin):
    """Search-memory summary of rejected alternatives and their dominant failure modes."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0", "3.0"] = "3.0"
    loop_id: str = Field(min_length=1)
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.CROSS_RUN_LEARNING,
        )
    )
    alternatives: list[RejectedAlternativeEntry] = Field(default_factory=list)
    dominant_rejection_reasons: list[str] = Field(default_factory=list)
    view_projection: ParetoViewProjection | None = None

    @model_validator(mode="after")
    def _require_v3_projection(self) -> RejectedAlternativesSummary:
        """Keep every current summary bound to its comparison denominator."""
        if self.schema_version != "3.0":
            return self
        projection = self.view_projection
        if projection is None or projection.view != "global_feasible":
            raise ValueError("v3 rejected alternatives requires a global_feasible view projection")
        if projection.candidate_assessment is not None:
            raise ValueError("candidate Pareto diagnostics belong in the frontier report")
        eligible = set(projection.eligible_candidate_hashes)
        unassessed = set(projection.unassessed_candidate_hashes)
        ranked = set(projection.ranked_frontier_hashes)
        seen: set[str] = set()
        for alternative in self.alternatives:
            candidate_hash = alternative.candidate_hash
            if candidate_hash in seen or candidate_hash in ranked:
                raise ValueError("v3 rejected alternative repeats or ranks a rejected identity")
            seen.add(candidate_hash)
            disposition = alternative.disposition
            if alternative.near_frontier != (disposition == "dominated_near_frontier"):
                raise ValueError(
                    "v3 rejected alternative near-frontier flag disagrees with disposition"
                )
            if disposition in {"dominated", "dominated_near_frontier"}:
                if projection.assessment.status != "complete":
                    raise ValueError("v3 dominated disposition requires complete Pareto assessment")
                if candidate_hash not in eligible:
                    raise ValueError("v3 dominated disposition requires an eligible candidate")
            elif disposition == "unassessed":
                if candidate_hash not in unassessed:
                    raise ValueError("v3 unassessed disposition requires an unassessed candidate")
            elif disposition == "infeasible":
                if candidate_hash in eligible:
                    raise ValueError("v3 infeasible disposition names an eligible candidate")
            elif candidate_hash in unassessed or (
                projection.assessment.status == "complete" and candidate_hash in eligible
            ):
                raise ValueError("v3 candidate-only disposition contradicts Pareto assessment")
        return self

    def historical_v1_payload(self) -> dict[str, Any]:
        """Project the original persisted summary shape for historical replay."""
        if self.schema_version != "1.0":
            raise ValueError("historical v1 serialization requires a v1 summary")
        payload = self.model_dump(mode="json", exclude_none=True)
        payload.pop("view_projection", None)
        for alternative in payload.get("alternatives", []):
            alternative.pop("disposition", None)
        return payload


class ReplayableAuditBundle(ArtifactMinimalityMixin):
    """Replay package that pins runtime inputs, outputs, and reports needed for later audit."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    run_id: str = Field(min_length=1)
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.REPLAY_AUDIT,
        )
    )
    candidate_ref: ArtifactRef | None = None
    evaluation_ref: ArtifactRef | None = None
    readiness_ref: ArtifactRef | None = None
    workflow_id: str | None = None
    execution_profile: str | None = None
    runtime_input_refs: dict[str, ArtifactRef] = Field(default_factory=dict)
    runtime_artifacts_index: dict[str, ArtifactRef] = Field(default_factory=dict)
    runtime_reports_index: dict[str, ArtifactRef] = Field(default_factory=dict)
    runtime_params_snapshot: dict[str, Any] = Field(default_factory=dict)
    upstream_audit_refs: list[ArtifactRef] = Field(default_factory=list)
    actionable_side_information_refs: list[ArtifactRef] = Field(default_factory=list)
    artifact_refs: dict[str, ArtifactRef] = Field(default_factory=dict)
    trace_notes: list[str] = Field(default_factory=list)


_REPLAYABLE_AUDIT_BUNDLE_OWNER_SCHEMA = SchemaInfo(
    name="polisyos.scientist.policy_design.ReplayableAuditBundle",
    version="1.0",
)


class PolicyArtifactBundle(ArtifactMinimalityMixin):
    """Top-level bundle stitching together frontier, governance, rollout, and replay artifacts."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    bundle_id: str = Field(default_factory=lambda: f"policy_bundle_{uuid4().hex[:12]}")
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.PROMOTION_GATING,
            ArtifactFunction.REPLAY_AUDIT,
        )
    )
    candidate_id: str = Field(min_length=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    policy_frontier_report_ref: PolicyFrontierReportRef
    champion_policy_dossier_ref: ChampionPolicyDossierRef
    policy_brief_ref: PolicyBriefRef
    constraint_satisfaction_report_ref: ConstraintSatisfactionReportRef
    subgroup_impact_report_ref: SubgroupImpactReportRef
    uncertainty_report_ref: UncertaintyReportRef
    transportability_report_ref: TransportabilityReportRef
    governance_gate_packet_ref: GovernanceGatePacketRef
    implementation_plan_ref: ImplementationPlanRef
    rejected_alternatives_summary_ref: RejectedAlternativesSummaryRef
    replayable_audit_bundle_ref: ReplayableAuditBundleRef
    decision_readiness_contract_ref: DecisionReadinessContractRef | None = None
    claims_ref: ArtifactRef | None = None
    stress_test_report_ref: StressTestReportRef | None = None
    governance_accountability_artifact_ref: GovernanceAccountabilityArtifactRef | None = None
    phase3_gate: Phase3CertificateStatus = Field(default_factory=Phase3CertificateStatus.missing)
    welfare_bundle_ref: WelfareBundleRef | None = None
    ambiguity_certificate_ref: OptimizationAmbiguityCertificateRef | None = None
    semantic_ic_certificate_ref: ICVerificationCertificateRef | None = None
    mechanism_ic_certificate_ref: IncentiveCompatibilityCertificateRef | None = None
    mechanism_welfare_loss_bound_ref: MechanismWelfareLossBoundRef | None = None
    fiscal_feedback_ref: FiscalFeedbackLinkRef | None = None
    audit_refs: list[ArtifactRef] = Field(default_factory=list)
    actionable_side_information_refs: list[ArtifactRef] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class PolicyArtifactBuildInput(BaseModel):
    """Policy artifact build input public type."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    loop_id: str = Field(default="policy_mode", min_length=1)
    run_id: str = Field(default="policy_mode", min_length=1)
    candidate: PolicyCandidateSchema
    candidate_hash: str = Field(min_length=1)
    candidate_ref: ArtifactRef | None = None
    evaluation_vector: PolicyEvaluationVector | None = None
    evaluation_ref: ArtifactRef | None = None
    pareto_snapshot: ParetoRegistrySnapshot | None = None
    run_local_frontier_report_ref: PolicyFrontierReportRef | None = None
    run_local_frontier_report_loop_id: str | None = None
    promotion_result: PolicyPromotionResult | None = None
    judge_verdict: JudgeVerdict | None = None
    readiness_contract: DecisionReadinessContract | None = None
    readiness_ref: ArtifactRef | None = None
    distributional_report: DistributionalReport | None = None
    cross_graph_profile: CrossGraphEvidenceProfile | None = None
    uncertainty_envelope: UncertaintyEnvelope | None = None
    stress_test_report: StressTestReport | None = None
    stress_test_report_ref: ArtifactRef | None = None
    calibration_validation_bundle: (
        CalibrationValidationBundle | NativePredictionDiagnosticBundle | None
    ) = None
    calibration_validation_bundle_ref: ArtifactRef | None = None
    policy_brief: PolicyBrief | None = None
    translator_compliance: Any | None = None
    phase3_gate: Phase3CertificateStatus | None = None
    constraint_findings: list[str] = Field(default_factory=list)
    mutation_hints: list[str] = Field(default_factory=list)
    audit_refs: list[ArtifactRef] = Field(default_factory=list)
    actionable_side_information_refs: list[ArtifactRef] = Field(default_factory=list)
    runtime_input_refs: dict[str, ArtifactRef] = Field(default_factory=dict)
    runtime_artifacts_index: dict[str, ArtifactRef] = Field(default_factory=dict)
    runtime_reports_index: dict[str, ArtifactRef] = Field(default_factory=dict)
    runtime_params_snapshot: dict[str, Any] = Field(default_factory=dict)
    execution_profile: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class PolicyArtifactBuilder:
    """Build and persist the 12-artifact policy output bundle."""

    def build(
        self,
        store: FileSystemCAS,
        source: PolicyArtifactBuildInput,
        *,
        claim_owner: ClaimLedgerOwnerPort,
    ) -> PolicyArtifactBundleRef:
        self._validate_contract_bound_source(store, source)
        upstream_audit_refs = _dedupe_artifact_refs(source.audit_refs)
        actionable_side_information_refs = _dedupe_artifact_refs(
            source.actionable_side_information_refs
        )
        phase3_gate = source.phase3_gate or (
            source.readiness_contract.phase3_gate
            if source.readiness_contract is not None
            else Phase3CertificateStatus.missing()
        )
        run_local_frontier_ref = None
        if source.run_local_frontier_report_loop_id is not None:
            run_local_frontier_ref, _ = _resolve_run_local_candidate_frontier_report_ref(
                store,
                source.run_local_frontier_report_ref,
                expected_run_id=source.run_id,
                expected_loop_id=source.run_local_frontier_report_loop_id,
            )
            # A registry-local projection is not an independent source denominator.
            # Keep this output-node path candidate-limited even when its source ref
            # is absent or fails run/loop/source-owner binding.
            source = source.model_copy(
                update={
                    "pareto_snapshot": None,
                    "run_local_frontier_report_ref": run_local_frontier_ref,
                }
            )
        if run_local_frontier_ref is not None:
            # Reuse the source owner's already-persisted, candidate-limited artifact.
            # Re-putting identical bytes under a different input profile is invalid.
            frontier_ref = run_local_frontier_ref
        else:
            frontier_report = self._build_frontier_report(source)
            frontier_ref = persist_policy_frontier_report(
                store,
                frontier_report,
                inputs=_bundle_inputs(source),
            )

        constraint_report = self._build_constraint_report(source)
        constraint_ref = persist_constraint_satisfaction_report(
            store,
            constraint_report,
            inputs=_bundle_inputs(source),
        )

        subgroup_report = self._build_subgroup_report(source)
        subgroup_ref = persist_subgroup_impact_report(
            store,
            subgroup_report,
            inputs=_bundle_inputs(source),
        )

        uncertainty_report = self._build_uncertainty_report(source)
        uncertainty_ref = persist_uncertainty_report(
            store,
            uncertainty_report,
            inputs=_bundle_inputs(source),
        )

        transport_report = self._build_transportability_report(source)
        transport_ref = persist_transportability_report(
            store,
            transport_report,
            inputs=_bundle_inputs(source),
        )

        gate_packet = self._build_governance_gate_packet(source)
        gate_ref = persist_governance_gate_packet(
            store,
            gate_packet,
            inputs=_bundle_inputs(source),
        )

        implementation_plan = self._build_implementation_plan(source)
        implementation_ref = persist_implementation_plan(
            store,
            implementation_plan,
            inputs=_bundle_inputs(source),
        )

        rejected_summary = self._build_rejected_alternatives(source)
        rejected_ref = persist_rejected_alternatives_summary(
            store,
            rejected_summary,
            inputs=_bundle_inputs(source),
        )

        dossier = self._build_dossier(
            source=source,
            constraint_report=constraint_report,
            subgroup_report=subgroup_report,
            uncertainty_report=uncertainty_report,
            transport_report=transport_report,
            gate_packet=gate_packet,
            implementation_plan=implementation_plan,
        )
        dossier_ref = persist_champion_policy_dossier(
            store,
            dossier,
            inputs=_bundle_inputs(source),
        )

        brief = source.policy_brief
        if brief is None:
            brief = _brief_from_dossier(dossier)
        brief_ref = persist_policy_brief(
            store,
            brief,
            inputs=_bundle_inputs(source),
        )

        base_refs = {
            "policy_frontier_report_ref": frontier_ref,
            "champion_policy_dossier_ref": dossier_ref,
            "policy_brief_ref": brief_ref,
            "constraint_satisfaction_report_ref": constraint_ref,
            "subgroup_impact_report_ref": subgroup_ref,
            "uncertainty_report_ref": uncertainty_ref,
            "transportability_report_ref": transport_ref,
            "governance_gate_packet_ref": gate_ref,
            "implementation_plan_ref": implementation_ref,
            "rejected_alternatives_summary_ref": rejected_ref,
        }
        candidate_ledger = self._build_claim_ledger(
            source=source,
            refs=base_refs,
            phase3_gate=phase3_gate,
        )
        claims_ref = claim_owner.persist_candidate_ledger(
            ledger=candidate_ledger,
            inputs=tuple(_bundle_inputs(source)),
        )
        projection = claim_owner.project_candidate_ledger(ledger=candidate_ledger)
        claim_summary_metadata = {
            "claim_ledger_summary": projection.ledger_summary,
            "blocked_claim_summary": projection.blocked_summary,
            "claim_ledger_currentness": "not_established",
        }

        audit_bundle = self._build_replayable_audit_bundle(
            source=source,
            refs={**base_refs, "claims_ref": claims_ref},
            upstream_audit_refs=upstream_audit_refs,
            actionable_side_information_refs=actionable_side_information_refs,
        )
        audit_ref = persist_replayable_audit_bundle(
            store,
            audit_bundle,
            inputs=_bundle_inputs(source),
        )

        bundle = PolicyArtifactBundle(
            candidate_id=source.candidate.candidate_id,
            policy_frontier_report_ref=frontier_ref,
            champion_policy_dossier_ref=dossier_ref,
            policy_brief_ref=brief_ref,
            constraint_satisfaction_report_ref=constraint_ref,
            subgroup_impact_report_ref=subgroup_ref,
            uncertainty_report_ref=uncertainty_ref,
            transportability_report_ref=transport_ref,
            governance_gate_packet_ref=gate_ref,
            implementation_plan_ref=implementation_ref,
            rejected_alternatives_summary_ref=rejected_ref,
            replayable_audit_bundle_ref=audit_ref,
            decision_readiness_contract_ref=_maybe_validate_ref(
                source.readiness_ref,
                DecisionReadinessContractRef,
            ),
            claims_ref=claims_ref,
            stress_test_report_ref=_maybe_validate_ref(
                source.stress_test_report_ref,
                StressTestReportRef,
            ),
            governance_accountability_artifact_ref=_maybe_validate_ref(
                (
                    None
                    if source.calibration_validation_bundle is None
                    else source.calibration_validation_bundle.governance_accountability_ref
                ),
                GovernanceAccountabilityArtifactRef,
            ),
            phase3_gate=phase3_gate,
            welfare_bundle_ref=_maybe_validate_ref(
                phase3_gate.welfare_bundle_ref,
                WelfareBundleRef,
            ),
            ambiguity_certificate_ref=_maybe_validate_ref(
                phase3_gate.ambiguity_certificate_ref,
                OptimizationAmbiguityCertificateRef,
            ),
            semantic_ic_certificate_ref=_maybe_validate_ref(
                phase3_gate.semantic_ic_certificate_ref,
                ICVerificationCertificateRef,
            ),
            mechanism_ic_certificate_ref=_maybe_validate_ref(
                phase3_gate.mechanism_ic_certificate_ref,
                IncentiveCompatibilityCertificateRef,
            ),
            mechanism_welfare_loss_bound_ref=_maybe_validate_ref(
                phase3_gate.mechanism_welfare_loss_bound_ref,
                MechanismWelfareLossBoundRef,
            ),
            fiscal_feedback_ref=_maybe_validate_ref(
                phase3_gate.fiscal_feedback_ref,
                FiscalFeedbackLinkRef,
            ),
            audit_refs=upstream_audit_refs,
            actionable_side_information_refs=actionable_side_information_refs,
            metadata={
                "candidate_hash": source.candidate_hash,
                "judge_composite_decision": (
                    source.judge_verdict.composite_decision if source.judge_verdict else None
                ),
                "claims_ref": str(claims_ref.artifact_id),
                **claim_summary_metadata,
            },
        )
        return persist_policy_artifact_bundle(
            store,
            bundle,
            inputs=_bundle_inputs(source),
        )

    def _build_claim_ledger(
        self,
        *,
        source: PolicyArtifactBuildInput,
        refs: Mapping[str, ArtifactRef],
        phase3_gate: Phase3CertificateStatus,
    ) -> ClaimLedger:
        readiness_level = (
            source.readiness_contract.readiness_level
            if source.readiness_contract is not None
            else DecisionReadiness.RESEARCH_ARTIFACT
        )
        projection_payload = {
            "candidate_id": source.candidate.candidate_id,
            "decision_readiness_contract_ref": (
                None
                if source.readiness_ref is None
                else source.readiness_ref.model_dump(mode="json")
            ),
            "phase3_gate": phase3_gate.model_dump(mode="json"),
            **{key: ref.model_dump(mode="json") for key, ref in refs.items()},
        }
        source_refs = _dedupe_artifact_refs(
            [
                *refs.values(),
                *source.audit_refs,
                *source.actionable_side_information_refs,
            ]
        )
        return project_policy_artifact_bundle_claims(
            projection_payload,
            run_id=source.run_id,
            source_artifact_refs=source_refs,
            readiness_level=readiness_level,
        )

    def _validate_contract_bound_source(
        self,
        store: FileSystemCAS,
        source: PolicyArtifactBuildInput,
    ) -> None:
        promoted = bool(
            source.promotion_result is not None
            and source.promotion_result.promotion_decision.promoted
        )
        if source.candidate_ref is not None:
            persisted_candidate = load_policy_candidate_schema(store, source.candidate_ref)
            if (
                source.candidate.candidate_hash() != source.candidate_hash
                or persisted_candidate.candidate_hash() != source.candidate_hash
            ):
                raise ValueError("policy_output_candidate_binding_mismatch")
        readiness = source.readiness_contract
        if promoted:
            raise ValueError("policy_promotion_owner_receipt_not_established")
        phase3_gate = source.phase3_gate or (
            source.readiness_contract.phase3_gate if source.readiness_contract is not None else None
        )
        if phase3_gate is None or not phase3_gate.gate_passed:
            blocking = [] if phase3_gate is None else list(phase3_gate.blocking_reasons)
            raise ValueError(
                "Policy artifact bundles require a complete Phase 3 certificate package before assembly."
                + ("" if not blocking else f" Blocking reasons: {', '.join(blocking)}")
            )
        phase3_ref_blockers = phase3_gate_reference_blockers(store, phase3_gate)
        if phase3_ref_blockers:
            raise ValueError(
                "Policy artifact bundles require loadable Phase 3 certificate refs before assembly."
                + f" Blocking reasons: {', '.join(phase3_ref_blockers)}"
            )
        brief_required = self._brief_required(readiness)
        if brief_required and source.policy_brief is None:
            raise ValueError(
                "Readiness EXTERNAL_BRIEFING and above requires an explicit PolicyBrief."
            )
        if brief_required:
            if source.translator_compliance is None:
                raise ValueError(
                    "Readiness EXTERNAL_BRIEFING and above requires TranslatorCompliance output."
                )
            diagnostic = self._verify_translator_compliance(store, source)
            if not diagnostic.compliance_passed:
                raise ValueError(
                    "PolicyBrief failed TranslatorCompliancePass and cannot be bundled."
                )

    def _verify_translator_compliance(
        self,
        store: FileSystemCAS,
        source: PolicyArtifactBuildInput,
    ) -> TranslatorComplianceDiagnosticReport:
        """Resolve and recheck translator evidence against the current bundle inputs.

        Args:
            store: Artifact store that owns the selected diagnostic view.
            source: Current policy bundle inputs.

        Returns:
            The exact report whose content and producer were verified.

        Raises:
            ValueError: If the result, report, producer, or current source bindings disagree.
        """
        from polisyos.scientist.policy_design.translator import (
            TranslatorCompliancePass,
            TranslatorComplianceResult,
        )

        compliance = source.translator_compliance
        if not isinstance(compliance, TranslatorComplianceResult):
            raise ValueError("PolicyBrief requires a typed TranslatorCompliance result.")
        brief = source.policy_brief
        if not isinstance(brief, PolicyBrief):
            raise ValueError("PolicyBrief compliance input is not a typed brief.")
        diagnostic_ref = compliance.diagnostic_artifact_ref
        if (
            diagnostic_ref is None
            or diagnostic_ref.kind != "scientist.translator_compliance_diagnostic"
        ):
            raise ValueError("PolicyBrief requires a persisted TranslatorCompliance diagnostic.")

        try:
            manifest, _ = read_core_manifest_profile(store, diagnostic_ref)
            report = load_translator_compliance_diagnostic_report(store, diagnostic_ref)
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError(
                "PolicyBrief TranslatorCompliance diagnostic could not be resolved."
            ) from exc
        expected_schema = SchemaInfo(
            name="polisyos.scientist.policy_design.TranslatorComplianceDiagnosticReport",
            version=report.schema_version,
        )
        if (
            artifact_ref_identity_key(artifact_ref_for_manifest(manifest))
            != artifact_ref_identity_key(diagnostic_ref)
            or manifest.kind != "scientist.translator_compliance_diagnostic"
            or manifest.media_type != "application/json"
            or manifest.artifact_schema != expected_schema
            or manifest.producer is None
            or manifest.producer.component != "scientist.node_run_translator_compliance"
        ):
            raise ValueError(
                "PolicyBrief TranslatorCompliance diagnostic owner is not established."
            )
        expected_manifest_inputs = [
            input_ref_from_artifact_ref(ref, role=role) for role, ref in report.source_refs.items()
        ]
        if manifest.inputs != expected_manifest_inputs:
            raise ValueError(
                "PolicyBrief TranslatorCompliance diagnostic inputs do not match its manifest."
            )

        constraint_report = self._build_constraint_report(source)
        subgroup_report = self._build_subgroup_report(source)
        uncertainty_report = self._build_uncertainty_report(source)
        evaluation = source.evaluation_vector
        dossier = ChampionPolicyDossier(
            candidate_id=source.candidate.candidate_id,
            candidate_hash=source.candidate_hash,
            readiness_level=source.readiness_contract.readiness_level.value,
            executive_summary=(
                f"Candidate {source.candidate.candidate_id} compliance input verification."
            ),
            objective_summary={
                name: channel.value
                for name, channel in (evaluation.primary.items() if evaluation else [])
            },
        )
        recomputed = TranslatorCompliancePass().evaluate(
            brief,
            dossier=dossier,
            readiness_contract=source.readiness_contract,
            constraint_report=constraint_report,
            subgroup_report=subgroup_report,
            uncertainty_report=uncertainty_report,
        )
        expected_source_refs = {
            role: ref
            for role, ref in (
                ("candidate", source.candidate_ref),
                ("readiness_contract", source.readiness_ref),
                (
                    "distributional_report",
                    source.runtime_artifacts_index.get("distributional_report_ref"),
                ),
                (
                    "frontier_report",
                    source.runtime_artifacts_index.get("policy_frontier_report_ref"),
                ),
            )
            if ref is not None
        }
        source_bindings_match = report.source_refs == expected_source_refs
        evidence_matches = (
            report.run_id == source.run_id
            and report.candidate_id == source.candidate.candidate_id
            and report.candidate_hash == source.candidate_hash == source.candidate.candidate_hash()
            and report.candidate == source.candidate
            and report.candidate_audience == brief.audience
            and report.candidate_brief == brief
            and report.publication_status == "not_published"
            and report.promotion_effect == "none"
            and report.outcome == ("candidate" if recomputed.passed else "blocked")
            and report.compliance_passed == recomputed.passed
            and report.constraint_report == constraint_report
            and report.subgroup_report == subgroup_report
            and report.uncertainty_report == uncertainty_report
            and report.findings == recomputed.findings
            and report.claim_basis == recomputed.claim_basis
            and report.candidate_sections == recomputed.candidate_sections
            and compliance.passed == recomputed.passed
            and compliance.findings == recomputed.findings
            and compliance.claim_basis == recomputed.claim_basis
            and compliance.candidate_sections == recomputed.candidate_sections
            and source_bindings_match
        )
        if not evidence_matches:
            raise ValueError(
                "PolicyBrief TranslatorCompliance evidence does not match current inputs."
            )
        return report

    def _brief_required(
        self,
        readiness: DecisionReadinessContract | None,
    ) -> bool:
        if readiness is None:
            return False
        ordered_levels = [
            DecisionReadiness.RESEARCH_ARTIFACT,
            DecisionReadiness.ANALYST_ADVISORY,
            DecisionReadiness.EXTERNAL_BRIEFING,
            DecisionReadiness.SIMULATION_READY,
            DecisionReadiness.RECOMMENDATION_READY,
            DecisionReadiness.DEPLOYMENT_READY,
        ]
        return ordered_levels.index(readiness.readiness_level) >= ordered_levels.index(
            DecisionReadiness.EXTERNAL_BRIEFING
        )

    def _build_frontier_report(self, source: PolicyArtifactBuildInput) -> PolicyFrontierReport:
        snapshot = source.pareto_snapshot
        if snapshot is None:
            limited_projection = _limited_pareto_projection("global_feasible")
            view_projections = {limited_projection.view: limited_projection}
            return PolicyFrontierReport(
                loop_id=source.loop_id,
                source_feasible_candidate_hashes=(),
                view_membership={
                    view_key: list(view_projection.ranked_frontier_hashes)
                    for view_key, view_projection in view_projections.items()
                },
                view_projections=view_projections,
            )
        projection = snapshot.project_view(ParetoView.GLOBAL_FEASIBLE)
        projected_hashes = (
            projection.ranked_frontier_hashes
            if projection.assessment.status == "complete"
            else projection.candidate_frontier_hashes
        )
        entries: list[PolicyFrontierEntry] = []
        for candidate_hash in projected_hashes:
            entry = snapshot.entries.get(candidate_hash)
            if entry is None:
                continue
            readiness_level = None
            if candidate_hash == source.candidate_hash and source.readiness_contract is not None:
                readiness_level = source.readiness_contract.readiness_level.value
            entries.append(
                PolicyFrontierEntry(
                    candidate_hash=entry.candidate_hash,
                    candidate_id=entry.candidate_id,
                    policy_family=entry.policy_family,
                    view_membership=list(entry.view_membership),
                    primary_objectives={
                        name: channel.value for name, channel in entry.evaluation.primary.items()
                    },
                    constraint_statuses={
                        name: status.value
                        for name, status in entry.evaluation.constraint_statuses.items()
                    },
                    readiness_level=readiness_level,
                    metadata=dict(entry.metadata),
                )
            )
        all_projections = {
            view.value: snapshot.project_view(view)
            for view in (
                ParetoView.GLOBAL_FEASIBLE,
                ParetoView.EQUITY_AWARE,
                ParetoView.LOW_RISK,
                ParetoView.IMPLEMENTATION_SIMPLE,
            )
        }
        for view_key in snapshot.frontiers:
            if view_key.startswith(f"{ParetoView.POLICY_FAMILY.value}:"):
                family = view_key.split(":", 1)[1]
                all_projections[view_key] = snapshot.project_view(
                    ParetoView.POLICY_FAMILY,
                    policy_family=family,
                )
        return PolicyFrontierReport(
            loop_id=snapshot.loop_id,
            source_feasible_candidate_hashes=projection.eligible_candidate_hashes,
            global_frontier=(entries if projection.assessment.status == "complete" else []),
            candidate_frontier=(entries if projection.assessment.status != "complete" else []),
            view_membership={
                key: list(view_projection.ranked_frontier_hashes)
                for key, view_projection in all_projections.items()
            },
            view_projections=all_projections,
            candidate_hypervolume_by_view={
                key: indicator.model_copy(deep=True)
                for key, indicator in snapshot.candidate_hypervolume_by_view.items()
                if key in all_projections
                and (analysis := all_projections[key].candidate_assessment) is not None
                and analysis.coverage_status == "complete"
            },
            metadata={"hypervolume_by_view": dict(snapshot.hypervolume_by_view)},
        )

    def _build_constraint_report(
        self,
        source: PolicyArtifactBuildInput,
    ) -> ConstraintSatisfactionReport:
        evaluation = source.evaluation_vector
        if evaluation is None:
            return ConstraintSatisfactionReport(
                candidate_id=source.candidate.candidate_id,
                feasible=False,
                findings=["policy_evaluation_missing"],
                metadata={"not_assessed": True},
            )
        entries = [
            ConstraintSatisfactionEntry(
                constraint_name=name,
                status=(channel.status.value if channel.status is not None else "not_assessed"),
                observed_value=channel.value,
                threshold=channel.threshold,
                margin=channel.margin,
                source=channel.source,
            )
            for name, channel in evaluation.hard_constraints.items()
        ]
        return ConstraintSatisfactionReport(
            candidate_id=source.candidate.candidate_id,
            feasible=evaluation.feasible,
            blocking_reasons=list(evaluation.blocking_reasons),
            constraints=entries,
            findings=list(source.constraint_findings),
            metadata={"policy_family": source.metadata.get("policy_family")},
        )

    def _build_subgroup_report(
        self,
        source: PolicyArtifactBuildInput,
    ) -> SubgroupImpactReport:
        report = source.distributional_report
        if report is None:
            return SubgroupImpactReport(
                candidate_id=source.candidate.candidate_id,
                notes=["distributional_report_missing"],
            )
        harmed: list[SubgroupImpactEntry] = []
        benefiting: list[SubgroupImpactEntry] = []
        for breakdown in report.breakdowns:
            for cohort in breakdown.cohorts:
                entry = SubgroupImpactEntry(
                    subgroup_id=cohort.cohort_id,
                    label=cohort.cohort_label,
                    direction=cohort.impact_direction.value,
                    net_impact=float(next(iter(cohort.metric_deltas.values()), 0.0)),
                    vulnerable=bool(cohort.is_vulnerable),
                )
                if cohort.impact_direction is ImpactDirection.NEGATIVE:
                    harmed.append(entry)
                else:
                    benefiting.append(entry)
        inequality_delta = None
        if report.overall_gini_before is not None and report.overall_gini_after is not None:
            inequality_delta = float(report.overall_gini_after - report.overall_gini_before)
        return SubgroupImpactReport(
            candidate_id=source.candidate.candidate_id,
            harmed_subgroups=harmed,
            benefiting_subgroups=benefiting,
            inequality_delta=inequality_delta,
        )

    def _build_uncertainty_report(
        self,
        source: PolicyArtifactBuildInput,
    ) -> UncertaintyReport:
        envelope = source.uncertainty_envelope
        readiness_level = (
            source.readiness_contract.readiness_level.value
            if source.readiness_contract is not None
            else "research_artifact"
        )
        if envelope is None:
            return UncertaintyReport(
                candidate_id=source.candidate.candidate_id,
                readiness_level=readiness_level,
                summary_notes=["uncertainty_envelope_missing"],
            )
        uncertainties = {
            uncertainty_type.value: estimate.level
            for uncertainty_type, estimate in envelope.uncertainties.items()
        }
        binding_types = sorted(
            uncertainty_type.value
            for uncertainty_type, estimate in envelope.uncertainties.items()
            if estimate.level >= 0.5
        )
        return UncertaintyReport(
            schema_version="1.1",
            candidate_id=source.candidate.candidate_id,
            readiness_level=readiness_level,
            uncertainties=uncertainties,
            source_envelope=envelope,
            binding_types=binding_types,
            summary_notes=[f"{key}={value:.3f}" for key, value in sorted(uncertainties.items())],
        )

    def _build_transportability_report(
        self,
        source: PolicyArtifactBuildInput,
    ) -> TransportabilityReport:
        profile = source.cross_graph_profile
        if profile is None:
            return TransportabilityReport(
                candidate_id=source.candidate.candidate_id,
                evidence_depth=str(
                    source.candidate.metadata.get("evidence_depth") or "single_study"
                ),
                transport_status="not_assessed",
                caveats=[
                    assumption.description for assumption in source.candidate.transport_assumptions
                ],
            )
        statuses = {assessment.transport_status for assessment in profile.needs}
        if TransportStatus.UNSUPPORTED in statuses:
            status = TransportStatus.UNSUPPORTED.value
        elif TransportStatus.BOUNDED_NON_IDENTIFIED in statuses:
            status = TransportStatus.BOUNDED_NON_IDENTIFIED.value
        elif TransportStatus.PARTIALLY_IDENTIFIED in statuses:
            status = TransportStatus.PARTIALLY_IDENTIFIED.value
        elif TransportStatus.IDENTIFIED in statuses:
            status = TransportStatus.IDENTIFIED.value
        else:
            status = "not_assessed"
        unsupported = [
            assessment.need.need_id
            for assessment in profile.needs
            if assessment.transport_status
            in {
                TransportStatus.UNSUPPORTED,
                TransportStatus.BOUNDED_NON_IDENTIFIED,
                TransportStatus.PARTIALLY_IDENTIFIED,
            }
        ]
        caveats = [assumption.description for assumption in source.candidate.transport_assumptions]
        for assumption in source.candidate.transport_assumptions:
            caveats.extend(assumption.caveats)
        for source_name, source_status in profile.source_statuses.items():
            if getattr(source_status, "status", None) == "available":
                continue
            status_value = getattr(getattr(source_status, "status", None), "value", None) or str(
                getattr(source_status, "status", "unknown")
            )
            caveats.append(f"Evidence channel unavailable: {source_name} ({status_value}).")
        return TransportabilityReport(
            candidate_id=source.candidate.candidate_id,
            evidence_depth=str(source.candidate.metadata.get("evidence_depth") or "single_study"),
            transport_status=status,
            unsupported_needs=unsupported,
            caveats=_dedupe_text(caveats),
        )

    def _build_governance_gate_packet(
        self,
        source: PolicyArtifactBuildInput,
    ) -> GovernanceGatePacket:
        verdict = source.judge_verdict
        readiness_level = (
            source.readiness_contract.readiness_level.value
            if source.readiness_contract is not None
            else "research_artifact"
        )
        compliance_passed = None
        compliance_failures: list[str] = []
        translator_claim_basis: list[TranslatorClaimBasis] = []
        translator_candidate_sections: list[TranslatorCandidateSection] = []
        if source.translator_compliance is not None:
            compliance_passed = bool(getattr(source.translator_compliance, "passed", False))
            compliance_failures = [
                str(getattr(item, "code", item))
                for item in getattr(source.translator_compliance, "findings", [])
            ]
            translator_claim_basis = [
                item
                if isinstance(item, TranslatorClaimBasis)
                else TranslatorClaimBasis.model_validate(item)
                for item in getattr(source.translator_compliance, "claim_basis", [])
            ]
            translator_candidate_sections = [
                item
                if isinstance(item, TranslatorCandidateSection)
                else TranslatorCandidateSection.model_validate(item)
                for item in getattr(source.translator_compliance, "candidate_sections", [])
            ]
        phase3_gate = source.phase3_gate or (
            source.readiness_contract.phase3_gate
            if source.readiness_contract is not None
            else Phase3CertificateStatus.missing()
        )
        critical_failures = [
            card.description for card in (verdict.blocking_failures if verdict is not None else [])
        ]
        if not phase3_gate.gate_passed:
            critical_failures.extend(phase3_gate.blocking_reasons)
        return GovernanceGatePacket(
            candidate_id=source.candidate.candidate_id,
            judge_composite_decision=(
                verdict.composite_decision if verdict is not None else "not_assessed"
            ),
            readiness_level=readiness_level,
            governance_issues=list(source.constraint_findings),
            critical_failures=_dedupe_text(critical_failures),
            warnings=[
                card.description for card in (verdict.warnings if verdict is not None else [])
            ],
            translator_compliance_passed=compliance_passed,
            translator_compliance_failures=compliance_failures,
            translator_claim_basis=translator_claim_basis,
            translator_candidate_sections=translator_candidate_sections,
            defer_to_human=(
                verdict.composite_decision == "defer_to_human" if verdict is not None else False
            ),
            phase3_gate=phase3_gate,
            metadata={"mutation_hints": list(source.mutation_hints)},
        )

    def _build_implementation_plan(
        self,
        source: PolicyArtifactBuildInput,
    ) -> ImplementationPlan:
        actions = [
            RecommendedAction(
                title="Monitor rollout gates",
                description="Track monitoring signals and rollback triggers during deployment.",
                priority="high",
            )
        ]
        if source.candidate.expected_harm_envelope.rollback_triggers:
            actions.append(
                RecommendedAction(
                    title="Prepare rollback path",
                    description=(
                        "Rollback triggers: "
                        + ", ".join(source.candidate.expected_harm_envelope.rollback_triggers)
                    ),
                    priority="high",
                )
            )
        return ImplementationPlan(
            candidate_id=source.candidate.candidate_id,
            rollout_steps=list(source.candidate.rollout_plan),
            monitoring_plan=list(source.candidate.monitoring_plan),
            fallback_variant_ids=[
                variant.variant_id for variant in source.candidate.fallback_variants
            ],
            recommended_actions=actions,
        )

    def _build_rejected_alternatives(
        self,
        source: PolicyArtifactBuildInput,
    ) -> RejectedAlternativesSummary:
        snapshot = source.pareto_snapshot
        if snapshot is None:
            return RejectedAlternativesSummary(
                loop_id=source.loop_id,
                view_projection=_limited_pareto_projection("global_feasible"),
            )
        projection = snapshot.project_view(ParetoView.GLOBAL_FEASIBLE)
        frontier = set(projection.ranked_frontier_hashes)
        alternatives: list[RejectedAlternativeEntry] = []
        reasons: list[str] = []
        for candidate_hash, entry in snapshot.entries.items():
            if candidate_hash == source.candidate_hash:
                continue
            if candidate_hash in frontier:
                continue
            if not entry.evaluation.feasible:
                reason = "infeasible"
                disposition = "infeasible"
            elif candidate_hash not in projection.eligible_candidate_hashes:
                reason = "candidate_only"
                disposition = "candidate_only"
            elif projection.assessment.status != "complete":
                if candidate_hash in projection.unassessed_candidate_hashes:
                    reason = "unassessed"
                    disposition = "unassessed"
                else:
                    reason = "candidate_only"
                    disposition = "candidate_only"
            else:
                near_frontier = (
                    source.evaluation_vector is not None
                    and self._reporting_distance_from_selected(
                        entry.evaluation,
                        source.evaluation_vector,
                    )
                    <= 5.0
                )
                reason = "dominated_near_frontier" if near_frontier else "dominated"
                disposition = reason
            reasons.append(reason)
            alternatives.append(
                RejectedAlternativeEntry(
                    candidate_hash=candidate_hash,
                    candidate_id=entry.candidate_id,
                    policy_family=entry.policy_family,
                    reason=reason,
                    near_frontier=disposition == "dominated_near_frontier",
                    disposition=disposition,
                )
            )
        return RejectedAlternativesSummary(
            loop_id=source.loop_id,
            alternatives=alternatives[:20],
            dominant_rejection_reasons=sorted(set(reasons)),
            view_projection=projection.model_copy(update={"candidate_assessment": None}),
        )

    def _reporting_distance_from_selected(
        self,
        candidate_evaluation: PolicyEvaluationVector,
        selected_evaluation: PolicyEvaluationVector,
    ) -> float:
        candidate_axes = candidate_evaluation.frontier_objectives("global_feasible")
        selected_axes = selected_evaluation.frontier_objectives("global_feasible")
        shared_axes = sorted(set(candidate_axes) & set(selected_axes))
        if not shared_axes:
            return float("inf")
        gap = sum(
            abs(float(selected_axes[axis]) - float(candidate_axes[axis])) for axis in shared_axes
        )
        return gap / max(len(shared_axes), 1)

    def _build_dossier(
        self,
        *,
        source: PolicyArtifactBuildInput,
        constraint_report: ConstraintSatisfactionReport,
        subgroup_report: SubgroupImpactReport,
        uncertainty_report: UncertaintyReport,
        transport_report: TransportabilityReport,
        gate_packet: GovernanceGatePacket,
        implementation_plan: ImplementationPlan,
    ) -> ChampionPolicyDossier:
        evaluation = source.evaluation_vector
        objective_summary = {
            name: channel.value
            for name, channel in (evaluation.primary.items() if evaluation else [])
        }
        recommended_actions = list(implementation_plan.recommended_actions)
        if gate_packet.defer_to_human:
            recommended_actions.append(
                RecommendedAction(
                    title="Human review required",
                    description="Escalate to a human reviewer before any external deployment.",
                    priority="high",
                )
            )
        readiness_level = (
            source.readiness_contract.readiness_level.value
            if source.readiness_contract is not None
            else "research_artifact"
        )
        return ChampionPolicyDossier(
            candidate_id=source.candidate.candidate_id,
            candidate_hash=source.candidate_hash,
            readiness_level=readiness_level,
            executive_summary=(
                f"Candidate {source.candidate.candidate_id} is assessed at {readiness_level} "
                f"with {len(constraint_report.blocking_reasons)} blocking reasons."
            ),
            objective_summary=objective_summary,
            constraint_summary=list(constraint_report.constraints),
            subgroup_harms=[item.label for item in subgroup_report.harmed_subgroups],
            surfaced_assumptions=(
                list(source.readiness_contract.assumptions_must_be_surfaced)
                if source.readiness_contract is not None
                else []
            ),
            uncertainty_summary=dict(uncertainty_report.uncertainties),
            transport_summary=transport_report.model_dump(mode="json"),
            governance_summary=gate_packet.model_dump(mode="json"),
            stress_summary=(
                source.stress_test_report.model_dump(mode="json")
                if source.stress_test_report is not None
                else {}
            ),
            calibration_validation_summary=(
                source.calibration_validation_bundle.readout_summary()
                if source.calibration_validation_bundle is not None
                else {}
            ),
            accountability_summary=(
                dict(source.calibration_validation_bundle.governance_accountability_summary)
                if source.calibration_validation_bundle is not None
                else {}
            ),
            recommended_actions=recommended_actions,
            metadata={
                "candidate_metadata": dict(source.candidate.metadata),
                "calibration_validation_bundle_ref": (
                    None
                    if source.calibration_validation_bundle_ref is None
                    else str(source.calibration_validation_bundle_ref.artifact_id)
                ),
                "governance_accountability_artifact_ref": (
                    None
                    if source.calibration_validation_bundle is None
                    or source.calibration_validation_bundle.governance_accountability_ref is None
                    else str(
                        source.calibration_validation_bundle.governance_accountability_ref.artifact_id
                    )
                ),
            },
        )

    def _build_replayable_audit_bundle(
        self,
        *,
        source: PolicyArtifactBuildInput,
        refs: dict[str, ArtifactRef],
        upstream_audit_refs: list[ArtifactRef],
        actionable_side_information_refs: list[ArtifactRef],
    ) -> ReplayableAuditBundle:
        trace_notes = list(source.constraint_findings)
        trace_notes.extend(source.mutation_hints)
        if source.stress_test_report is not None:
            trace_notes.append(
                f"stress_vulnerabilities={len(source.stress_test_report.vulnerabilities)}"
            )
        return ReplayableAuditBundle(
            run_id=source.run_id,
            candidate_ref=source.candidate_ref,
            evaluation_ref=source.evaluation_ref,
            readiness_ref=source.readiness_ref,
            workflow_id=str(source.metadata.get("workflow_id") or "") or None,
            execution_profile=source.execution_profile,
            runtime_input_refs=dict(source.runtime_input_refs),
            runtime_artifacts_index=dict(source.runtime_artifacts_index),
            runtime_reports_index=dict(source.runtime_reports_index),
            runtime_params_snapshot=dict(source.runtime_params_snapshot),
            upstream_audit_refs=upstream_audit_refs,
            actionable_side_information_refs=actionable_side_information_refs,
            artifact_refs=refs,
            trace_notes=_dedupe_text(trace_notes),
        )


def persist_policy_frontier_report(
    store: FileSystemCAS,
    payload: PolicyFrontierReport,
    *,
    inputs: list[InputRef] | None = None,
) -> PolicyFrontierReportRef:
    """Persist the policy frontier snapshot and return its typed artifact reference."""
    return _persist_model(
        store,
        payload,
        kind="scientist.policy_frontier_report",
        schema_name="polisyos.scientist.policy_design.PolicyFrontierReport",
        ref_cls=PolicyFrontierReportRef,
        inputs=inputs,
    )


def persist_champion_policy_dossier(
    store: FileSystemCAS,
    payload: ChampionPolicyDossier,
    *,
    inputs: list[InputRef] | None = None,
) -> ChampionPolicyDossierRef:
    """Persist the champion dossier used for promotion and downstream briefing flows."""
    return _persist_model(
        store,
        payload,
        kind="scientist.champion_policy_dossier",
        schema_name="polisyos.scientist.policy_design.ChampionPolicyDossier",
        ref_cls=ChampionPolicyDossierRef,
        inputs=inputs,
    )


def persist_policy_brief(
    store: FileSystemCAS,
    payload: PolicyBrief,
    *,
    inputs: list[InputRef] | None = None,
) -> PolicyBriefRef:
    """Persist the reader-facing policy brief assembled for external or analyst consumption."""
    return _persist_model(
        store,
        payload,
        kind="scientist.policy_brief",
        schema_name="polisyos.scientist.policy_design.PolicyBrief",
        ref_cls=PolicyBriefRef,
        inputs=inputs,
    )


def persist_translator_compliance_diagnostic_report(
    store: ArtifactStore,
    payload: TranslatorComplianceDiagnosticReport,
) -> ArtifactRef:
    """Persist candidate compliance evidence with explicit no-authority semantics."""
    inputs = [
        input_ref_from_artifact_ref(ref, role=role) for role, ref in payload.source_refs.items()
    ]
    return store.put_json(
        payload,
        PutOptions(
            kind="scientist.translator_compliance_diagnostic",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scientist.policy_design.TranslatorComplianceDiagnosticReport",
                version=payload.schema_version,
            ),
            producer=ProducerInfo(
                component="scientist.node_run_translator_compliance",
                version="1.0.0",
            ),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def persist_constraint_satisfaction_report(
    store: FileSystemCAS,
    payload: ConstraintSatisfactionReport,
    *,
    inputs: list[InputRef] | None = None,
) -> ConstraintSatisfactionReportRef:
    """Persist the candidate feasibility report and return its typed artifact reference."""
    return _persist_model(
        store,
        payload,
        kind="scientist.constraint_satisfaction_report",
        schema_name="polisyos.scientist.policy_design.ConstraintSatisfactionReport",
        ref_cls=ConstraintSatisfactionReportRef,
        inputs=inputs,
    )


def persist_subgroup_impact_report(
    store: FileSystemCAS,
    payload: SubgroupImpactReport,
    *,
    inputs: list[InputRef] | None = None,
) -> SubgroupImpactReportRef:
    """Persist the subgroup-impact review used by equity and governance gates."""
    return _persist_model(
        store,
        payload,
        kind="scientist.subgroup_impact_report",
        schema_name="polisyos.scientist.policy_design.SubgroupImpactReport",
        ref_cls=SubgroupImpactReportRef,
        inputs=inputs,
    )


def persist_uncertainty_report(
    store: FileSystemCAS,
    payload: UncertaintyReport,
    *,
    inputs: list[InputRef] | None = None,
) -> UncertaintyReportRef:
    """Persist the uncertainty summary that feeds readiness and promotion decisions."""
    return _persist_model(
        store,
        payload,
        kind="scientist.uncertainty_report",
        schema_name="polisyos.scientist.policy_design.UncertaintyReport",
        ref_cls=UncertaintyReportRef,
        inputs=inputs,
    )


def persist_transportability_report(
    store: FileSystemCAS,
    payload: TransportabilityReport,
    *,
    inputs: list[InputRef] | None = None,
) -> TransportabilityReportRef:
    """Persist the transportability assessment for the candidate's supporting evidence."""
    return _persist_model(
        store,
        payload,
        kind="scientist.transportability_report",
        schema_name="polisyos.scientist.policy_design.TransportabilityReport",
        ref_cls=TransportabilityReportRef,
        inputs=inputs,
    )


def persist_governance_gate_packet(
    store: FileSystemCAS,
    payload: GovernanceGatePacket,
    *,
    inputs: list[InputRef] | None = None,
) -> GovernanceGatePacketRef:
    """Persist the governance packet that captures readiness, warnings, and escalation needs."""
    return _persist_model(
        store,
        payload,
        kind="scientist.governance_gate_packet",
        schema_name="polisyos.scientist.policy_design.GovernanceGatePacket",
        ref_cls=GovernanceGatePacketRef,
        inputs=inputs,
    )


def persist_implementation_plan(
    store: FileSystemCAS,
    payload: ImplementationPlan,
    *,
    inputs: list[InputRef] | None = None,
) -> ImplementationPlanRef:
    """Persist the rollout and monitoring plan for the selected policy candidate."""
    return _persist_model(
        store,
        payload,
        kind="scientist.implementation_plan",
        schema_name="polisyos.scientist.policy_design.ImplementationPlan",
        ref_cls=ImplementationPlanRef,
        inputs=inputs,
    )


def persist_rejected_alternatives_summary(
    store: FileSystemCAS,
    payload: RejectedAlternativesSummary,
    *,
    inputs: list[InputRef] | None = None,
) -> RejectedAlternativesSummaryRef:
    """Persist the rejected-alternatives summary used for learning across future search loops."""
    return _persist_model(
        store,
        payload,
        kind="scientist.rejected_alternatives_summary",
        schema_name="polisyos.scientist.policy_design.RejectedAlternativesSummary",
        ref_cls=RejectedAlternativesSummaryRef,
        inputs=inputs,
    )


def persist_replayable_audit_bundle(
    store: ArtifactStore,
    payload: ReplayableAuditBundle,
    *,
    inputs: list[InputRef] | None = None,
) -> ReplayableAuditBundleRef:
    """Persist the replayable audit bundle that rehydrates a policy decision end to end."""
    if not payload.run_id.strip():
        raise ValueError("replay_bundle_run_id_blank")
    projected_inputs = _replayable_audit_bundle_input_refs(payload)
    persisted_inputs = _merge_replay_bundle_input_refs(projected_inputs, inputs)
    return _persist_model(
        store,
        payload,
        kind="scientist.replayable_audit_bundle",
        schema_name=_REPLAYABLE_AUDIT_BUNDLE_OWNER_SCHEMA.name,
        ref_cls=ReplayableAuditBundleRef,
        inputs=persisted_inputs,
    )


def _replayable_audit_bundle_artifact_refs(
    payload: ReplayableAuditBundle,
) -> list[tuple[str, ArtifactRef]]:
    """Return every artifact reference carried by the replay bundle with its lineage role."""
    references: list[tuple[str, ArtifactRef]] = []
    for role, ref in (
        ("candidate", payload.candidate_ref),
        ("evaluation", payload.evaluation_ref),
        ("readiness", payload.readiness_ref),
    ):
        if ref is not None:
            references.append((role, ref))
    for role_prefix, values in (
        ("runtime_input", payload.runtime_input_refs),
        ("runtime_artifact", payload.runtime_artifacts_index),
        ("runtime_report", payload.runtime_reports_index),
        ("artifact_ref", payload.artifact_refs),
    ):
        references.extend((f"{role_prefix}:{key}", ref) for key, ref in sorted(values.items()))
    references.extend(
        (f"upstream_audit_ref:{index}", ref)
        for index, ref in enumerate(payload.upstream_audit_refs)
    )
    references.extend(
        (f"actionable_side_information_ref:{index}", ref)
        for index, ref in enumerate(payload.actionable_side_information_refs)
    )
    return references


def _replayable_audit_bundle_unselected_input_refs(
    payload: ReplayableAuditBundle,
) -> list[tuple[str, ArtifactRef]]:
    """Return projected bundle inputs that lack a producer-selected manifest profile."""
    return [
        (role, ref)
        for role, ref in _replayable_audit_bundle_artifact_refs(payload)
        if ref.manifest_profile_sha256 is None
    ]


def _replayable_audit_bundle_input_refs(payload: ReplayableAuditBundle) -> list[InputRef]:
    """Project every artifact reference carried by the replay bundle into lineage edges."""
    return [
        input_ref_from_artifact_ref(ref, role=role)
        for role, ref in _replayable_audit_bundle_artifact_refs(payload)
    ]


@dataclass(frozen=True)
class _ReplayableAuditBasisRoot:
    """Record whether the outer replay-bundle selector admits its exact current view."""

    ref: ArtifactRef
    manifest: ArtifactManifest | None
    failure_kind: (
        Literal["profile_missing", "selected_manifest_missing", "owner_mismatch", "integrity"]
        | None
    )
    error_code: str | None
    byte_size: int | None
    integrity_error: str | None


@dataclass(frozen=True)
class _ReplayableAuditBasisReference:
    """Record admission checks for one projected current replay-basis reference."""

    role: str
    ref: ArtifactRef
    lineage_matches: bool
    selected_profile_missing: bool
    integrity_ok: bool | None
    byte_size: int | None
    integrity_error: str | None


@dataclass(frozen=True)
class _ReplayableAuditBasisAdmission:
    """Capture the outer owner and all projected selected-view and lineage checks."""

    root: _ReplayableAuditBasisRoot
    bundle: ReplayableAuditBundle | None
    references: tuple[_ReplayableAuditBasisReference, ...]
    duplicate_input_roles: tuple[str, ...]

    @property
    def input_mismatch_roles(self) -> tuple[str, ...]:
        """Return projected roles whose outer lineage edge differs from the body ref."""
        return tuple(item.role for item in self.references if not item.lineage_matches)


def _admit_replayable_audit_bundle_basis(
    store: ArtifactStore,
    replay_bundle_ref: ArtifactRef,
) -> _ReplayableAuditBasisAdmission:
    """Admit the selected outer bundle and every projected dependency as one current basis."""

    def rejected_root(
        failure_kind: Literal[
            "profile_missing", "selected_manifest_missing", "owner_mismatch", "integrity"
        ],
        error_code: str,
        *,
        manifest: ArtifactManifest | None = None,
        integrity_error: str | None = None,
    ) -> _ReplayableAuditBasisAdmission:
        return _ReplayableAuditBasisAdmission(
            root=_ReplayableAuditBasisRoot(
                ref=replay_bundle_ref,
                manifest=manifest,
                failure_kind=failure_kind,
                error_code=error_code,
                byte_size=None,
                integrity_error=integrity_error,
            ),
            bundle=None,
            references=(),
            duplicate_input_roles=(),
        )

    if (
        replay_bundle_ref.kind != "scientist.replayable_audit_bundle"
        or replay_bundle_ref.media_type != "application/json"
    ):
        return rejected_root("owner_mismatch", "replay_bundle_kind_or_media_type_mismatch")
    if replay_bundle_ref.manifest_profile_sha256 is None:
        return rejected_root("profile_missing", "replay_bundle_selected_profile_required")

    try:
        manifest = store.get_manifest(replay_bundle_ref)
    except Exception:
        return rejected_root(
            "selected_manifest_missing", "replay_bundle_selected_manifest_mismatch"
        )
    if artifact_ref_identity_key(artifact_ref_for_manifest(manifest)) != artifact_ref_identity_key(
        replay_bundle_ref
    ):
        return rejected_root(
            "selected_manifest_missing",
            "replay_bundle_selected_manifest_mismatch",
            manifest=manifest,
        )
    if manifest.artifact_schema != _REPLAYABLE_AUDIT_BUNDLE_OWNER_SCHEMA:
        return rejected_root(
            "owner_mismatch",
            "replay_bundle_owner_schema_mismatch",
            manifest=manifest,
        )

    root_integrity_error: str | None
    try:
        root_verification = store.verify(replay_bundle_ref)
    except Exception as exc:
        root_integrity_error = f"{type(exc).__name__}: {exc}"
    else:
        root_integrity_error = (
            None
            if root_verification.ok
            else root_verification.error or "artifact verification failed"
        )
    if root_integrity_error is not None:
        return rejected_root(
            "integrity",
            "replay_bundle_integrity_failed",
            manifest=manifest,
            integrity_error=root_integrity_error,
        )

    bundle = load_replayable_audit_bundle(store, replay_bundle_ref)
    input_refs_by_role: dict[str, InputRef] = {}
    duplicate_input_roles: set[str] = set()
    for item in manifest.inputs:
        if item.role in input_refs_by_role:
            duplicate_input_roles.add(item.role)
        else:
            input_refs_by_role[item.role] = item

    references: list[_ReplayableAuditBasisReference] = []
    for role, ref in _replayable_audit_bundle_artifact_refs(bundle):
        expected_input = input_ref_from_artifact_ref(ref, role=role)
        lineage_matches = (
            role not in duplicate_input_roles and input_refs_by_role.get(role) == expected_input
        )
        if ref.manifest_profile_sha256 is None:
            references.append(
                _ReplayableAuditBasisReference(
                    role=role,
                    ref=ref,
                    lineage_matches=lineage_matches,
                    selected_profile_missing=True,
                    integrity_ok=None,
                    byte_size=None,
                    integrity_error=None,
                )
            )
            continue

        integrity_error: str | None
        try:
            verification = store.verify(ref)
        except Exception as exc:
            integrity_ok = False
            byte_size = None
            integrity_error = f"{type(exc).__name__}: {exc}"
        else:
            integrity_ok = verification.ok
            byte_size = verification.byte_size if verification.ok else None
            integrity_error = (
                None if verification.ok else verification.error or "artifact verification failed"
            )
        references.append(
            _ReplayableAuditBasisReference(
                role=role,
                ref=ref,
                lineage_matches=lineage_matches,
                selected_profile_missing=False,
                integrity_ok=integrity_ok,
                byte_size=byte_size,
                integrity_error=integrity_error,
            )
        )

    return _ReplayableAuditBasisAdmission(
        root=_ReplayableAuditBasisRoot(
            ref=replay_bundle_ref,
            manifest=manifest,
            failure_kind=None,
            error_code=None,
            byte_size=root_verification.byte_size,
            integrity_error=None,
        ),
        bundle=bundle,
        references=tuple(references),
        duplicate_input_roles=tuple(sorted(duplicate_input_roles)),
    )


def _merge_replay_bundle_input_refs(
    projected_inputs: list[InputRef],
    supplied_inputs: list[InputRef] | None,
) -> list[InputRef]:
    """Retain additional producer edges while requiring exact declared replay references."""
    supplied_by_role: dict[str, InputRef] = {}
    for item in supplied_inputs or []:
        if item.role in supplied_by_role:
            raise ValueError(f"replay_bundle_{item.role}_input_duplicate")
        supplied_by_role[item.role] = item

    for item in projected_inputs:
        supplied = supplied_by_role.get(item.role)
        if supplied is not None and supplied != item:
            raise ValueError(f"replay_bundle_{item.role}_input_mismatch")
        supplied_by_role[item.role] = item
    return list(supplied_by_role.values())


def persist_policy_artifact_bundle(
    store: FileSystemCAS,
    payload: PolicyArtifactBundle,
    *,
    inputs: list[InputRef] | None = None,
) -> PolicyArtifactBundleRef:
    """Persist the final policy artifact bundle that ties all promotion outputs together."""
    return _persist_model(
        store,
        payload,
        kind="scientist.policy_artifact_bundle",
        schema_name="polisyos.scientist.policy_design.PolicyArtifactBundle",
        ref_cls=PolicyArtifactBundleRef,
        inputs=inputs,
    )


def load_policy_frontier_report(
    store: FileSystemCAS,
    ref: ArtifactRef,
) -> PolicyFrontierReport:
    """Reopen a report under its exact schema manifest."""
    manifest, _ = read_core_manifest_profile(store, ref)
    report = _load_model(store, ref, PolicyFrontierReport)
    if (
        manifest.kind != "scientist.policy_frontier_report"
        or manifest.media_type != "application/json"
        or manifest.artifact_schema
        != SchemaInfo(
            name="polisyos.scientist.policy_design.PolicyFrontierReport",
            version=report.schema_version,
        )
    ):
        raise ValueError("policy frontier report manifest schema mismatch")
    return report


def _resolve_run_local_candidate_frontier_report_ref(
    store: FileSystemCAS,
    ref: Any,
    *,
    expected_run_id: str,
    expected_loop_id: str,
) -> tuple[PolicyFrontierReportRef | None, str | None]:
    """Resolve the current run's candidate-only hierarchy report, or return a typed reason."""
    if ref is None:
        return None, "frontier_source_report_absent"
    try:
        artifact_ref = ref if isinstance(ref, ArtifactRef) else ArtifactRef.model_validate(ref)
    except (AttributeError, KeyError, RuntimeError, TypeError, ValidationError, ValueError):
        return None, "frontier_source_report_ref_malformed"
    if artifact_ref.kind != "scientist.policy_frontier_report":
        return None, "frontier_source_report_kind_mismatch"
    try:
        typed_ref = PolicyFrontierReportRef.model_validate(artifact_ref.model_dump(mode="json"))
        report = load_policy_frontier_report(store, typed_ref)
    except (
        AttributeError,
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        ValidationError,
        ValueError,
    ):
        return None, "frontier_source_report_unreadable"

    projection = report.view_projections.get("global_feasible")
    if report.schema_version not in {"3.0", "3.1"}:
        return None, "frontier_source_report_schema_unverified"
    if report.metadata.get("source") != "c6c_hierarchical_policy_search":
        return None, "frontier_source_report_owner_mismatch"
    if report.metadata.get("source_run_id") != expected_run_id:
        return None, "frontier_source_report_run_mismatch"
    if report.loop_id != expected_loop_id:
        return None, "frontier_source_report_loop_mismatch"
    if (
        projection is None
        or projection.assessment.status not in {"basis_limited", "denominator_limited"}
        or projection.assessment.basis_scope.scope != "not_established"
        or projection.ranked_frontier_hashes
        or report.global_frontier
    ):
        return None, "frontier_source_report_not_candidate_limited"
    return typed_ref, None


def load_champion_policy_dossier(
    store: FileSystemCAS,
    ref: ArtifactRef,
) -> ChampionPolicyDossier:
    """Load champion policy dossier."""
    return _load_model(store, ref, ChampionPolicyDossier)


def load_policy_brief(
    store: FileSystemCAS,
    ref: ArtifactRef,
) -> PolicyBrief:
    """Load policy brief."""
    return _load_model(store, ref, PolicyBrief)


def load_translator_compliance_diagnostic_report(
    store: ArtifactStore,
    ref: ArtifactRef,
) -> TranslatorComplianceDiagnosticReport:
    """Read back the exact typed diagnostic report from its selected CAS view."""
    return _load_model(store, ref, TranslatorComplianceDiagnosticReport)


def load_constraint_satisfaction_report(
    store: FileSystemCAS,
    ref: ArtifactRef,
) -> ConstraintSatisfactionReport:
    """Load constraint satisfaction report."""
    return _load_model(store, ref, ConstraintSatisfactionReport)


def load_subgroup_impact_report(
    store: FileSystemCAS,
    ref: ArtifactRef,
) -> SubgroupImpactReport:
    """Load subgroup impact report."""
    return _load_model(store, ref, SubgroupImpactReport)


def load_uncertainty_report(
    store: FileSystemCAS,
    ref: ArtifactRef,
) -> UncertaintyReport:
    """Load uncertainty report."""
    return _load_model(store, ref, UncertaintyReport)


def load_transportability_report(
    store: FileSystemCAS,
    ref: ArtifactRef,
) -> TransportabilityReport:
    """Load transportability report."""
    return _load_model(store, ref, TransportabilityReport)


def load_governance_gate_packet(
    store: FileSystemCAS,
    ref: ArtifactRef,
) -> GovernanceGatePacket:
    """Load governance gate packet."""
    return _load_model(store, ref, GovernanceGatePacket)


def load_implementation_plan(
    store: FileSystemCAS,
    ref: ArtifactRef,
) -> ImplementationPlan:
    """Load implementation plan."""
    return _load_model(store, ref, ImplementationPlan)


def load_rejected_alternatives_summary(
    store: FileSystemCAS,
    ref: ArtifactRef,
) -> RejectedAlternativesSummary:
    """Load rejected alternatives summary."""
    return _load_model(store, ref, RejectedAlternativesSummary)


def load_replayable_audit_bundle(
    store: ArtifactStore,
    ref: ArtifactRef,
) -> ReplayableAuditBundle:
    """Load replayable audit bundle."""
    return _load_model(store, ref, ReplayableAuditBundle)


def load_policy_artifact_bundle(
    store: FileSystemCAS,
    ref: ArtifactRef,
) -> PolicyArtifactBundle:
    """Load policy artifact bundle."""
    return _load_model(store, ref, PolicyArtifactBundle)


def _limited_pareto_projection(
    view: str,
    *,
    candidate_hashes: list[str] | tuple[str, ...] = (),
) -> ParetoViewProjection:
    """Represent an unavailable view as candidate-only with explicit unknowns."""
    hashes = tuple(candidate_hashes)
    return ParetoViewProjection(
        view=view,
        assessment=ParetoViewAssessment(
            status="basis_limited",
            coverage_status="no_usable_inputs",
            basis_scope=ParetoBasisScope(scope="not_established"),
            input_count=len(hashes),
            assessed_count=0,
            unassessed_candidate_hashes=list(hashes),
        ),
        eligible_candidate_hashes=hashes,
        unassessed_candidate_hashes=hashes,
    )


def _persist_model[ArtifactRefT: ArtifactRef](
    store: ArtifactStore,
    payload: _SchemaVersionedModel,
    *,
    kind: str,
    schema_name: str,
    ref_cls: type[ArtifactRefT],
    inputs: list[InputRef] | None,
) -> ArtifactRefT:
    historical_projection = None
    if payload.schema_version == "1.0":
        historical_projection = getattr(
            payload,
            f"historical_v{payload.schema_version[0]}_payload",
            None,
        )
    stored_payload: object = payload
    if callable(historical_projection):
        stored_payload = historical_projection()
    ref = store.put_json(
        stored_payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=schema_name, version=str(payload.schema_version)),
            inputs=list(inputs or []),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return ref_cls.model_validate(ref.model_dump())


def _load_model[ModelT: BaseModel](
    store: ArtifactStore,
    ref: ArtifactRef,
    model_cls: type[ModelT],
) -> ModelT:
    from polisyos.core.artifacts import load_core_json_artifact

    raw = store.get_bytes(ref)
    payload = load_core_json_artifact(store, ref, raw_payload_bytes=raw)
    schema_version = payload.get("schema_version") if isinstance(payload, dict) else None
    model = model_cls.model_validate(payload)
    historical_projection = None
    historical_schema_version: str | None = None
    if schema_version == "1.0":
        historical_schema_version = schema_version[0]
        historical_projection = getattr(
            model,
            f"historical_v{historical_schema_version}_payload",
            None,
        )
    if (
        isinstance(payload, dict)
        and callable(historical_projection)
        and to_canonical_bytes(historical_projection(), CanonSpec(forbid_floats=False)) != raw
    ):
        raise ValueError(
            f"historical v{historical_schema_version} policy artifact does not replay byte-exactly"
        )
    return model


def _bundle_inputs(source: PolicyArtifactBuildInput) -> list[InputRef]:
    inputs: list[InputRef] = []
    if source.candidate_ref is not None:
        inputs.append(input_ref_from_artifact_ref(source.candidate_ref, role="candidate"))
    if source.evaluation_ref is not None:
        inputs.append(input_ref_from_artifact_ref(source.evaluation_ref, role="evaluation"))
    if source.readiness_ref is not None:
        inputs.append(input_ref_from_artifact_ref(source.readiness_ref, role="readiness"))
    if source.stress_test_report_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(source.stress_test_report_ref, role="stress_test_report")
        )
    if source.calibration_validation_bundle_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(
                source.calibration_validation_bundle_ref,
                role="calibration_validation_bundle",
            )
        )
    if (
        source.calibration_validation_bundle is not None
        and source.calibration_validation_bundle.governance_accountability_ref is not None
    ):
        inputs.append(
            input_ref_from_artifact_ref(
                source.calibration_validation_bundle.governance_accountability_ref,
                role="governance_accountability_artifact",
            )
        )
    for index, ref in enumerate(_dedupe_artifact_refs(source.audit_refs)):
        inputs.append(input_ref_from_artifact_ref(ref, role=f"upstream_audit_ref:{index}"))
    for index, ref in enumerate(_dedupe_artifact_refs(source.actionable_side_information_refs)):
        inputs.append(
            input_ref_from_artifact_ref(ref, role=f"actionable_side_information_ref:{index}")
        )
    return inputs


def _brief_from_dossier(dossier: ChampionPolicyDossier) -> PolicyBrief:
    risks = [
        PolicyRiskNote(
            title="Subgroup harm",
            severity="warning",
            description=harm,
            impacted_groups=[harm],
        )
        for harm in dossier.subgroup_harms
    ]
    tradeoffs = [
        TradeoffRow(
            axis=name,
            champion_value=f"{value:.4f}",
            rationale=f"Technical dossier objective {name} = {value:.4f}.",
        )
        for name, value in sorted(dossier.objective_summary.items())
    ]
    hard_constraint_notes = [
        item.constraint_name for item in dossier.constraint_summary if item.status != "feasible"
    ]
    uncertainty_highlights = [
        f"{name}: {value:.3f}" for name, value in sorted(dossier.uncertainty_summary.items())
    ]
    return PolicyBrief(
        title=f"Policy brief for {dossier.candidate_id}",
        executive_summary=dossier.executive_summary,
        readiness_level=dossier.readiness_level,
        surfaced_assumptions=list(dossier.surfaced_assumptions),
        uncertainty_highlights=uncertainty_highlights,
        subgroup_harms=list(dossier.subgroup_harms),
        hard_constraint_notes=hard_constraint_notes,
        tradeoffs=tradeoffs,
        risks=risks,
        recommended_actions=list(dossier.recommended_actions),
        metadata={
            "generated_by": "deterministic_policy_brief",
            "synthesized_from_dossier": True,
            "contract_bound_source": False,
        },
    )


def _dedupe_text(items: list[str]) -> list[str]:
    output: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        output.append(text)
    return output


def _dedupe_artifact_refs(items: list[ArtifactRef]) -> list[ArtifactRef]:
    output: list[ArtifactRef] = []
    seen: set[str] = set()
    for item in items:
        artifact_id = str(item.artifact_id)
        if artifact_id in seen:
            continue
        seen.add(artifact_id)
        output.append(item)
    return output


def _maybe_validate_ref[ModelT: BaseModel](
    ref: BaseModel | None,
    ref_cls: type[ModelT],
) -> ModelT | None:
    if ref is None:
        return None
    return ref_cls.model_validate(ref.model_dump())


__all__ = [
    "ChampionPolicyDossier",
    "ConstraintSatisfactionEntry",
    "ConstraintSatisfactionReport",
    "GovernanceGatePacket",
    "ImplementationPlan",
    "PolicyArtifactBuildInput",
    "PolicyArtifactBuilder",
    "PolicyArtifactBundle",
    "PolicyBrief",
    "PolicyBriefTextField",
    "PolicyFrontierEntry",
    "PolicyFrontierReport",
    "PolicyRiskNote",
    "RecommendedAction",
    "RejectedAlternativeEntry",
    "RejectedAlternativesSummary",
    "ReplayableAuditBundle",
    "SubgroupImpactEntry",
    "SubgroupImpactReport",
    "TradeoffRow",
    "TranslatorCandidateSection",
    "TranslatorClaimBasis",
    "TranslatorComplianceDiagnosticReport",
    "TranslatorComplianceFinding",
    "TransportabilityReport",
    "UncertaintyReport",
    "load_champion_policy_dossier",
    "load_constraint_satisfaction_report",
    "load_governance_gate_packet",
    "load_implementation_plan",
    "load_policy_artifact_bundle",
    "load_policy_brief",
    "load_policy_frontier_report",
    "load_translator_compliance_diagnostic_report",
    "load_rejected_alternatives_summary",
    "load_replayable_audit_bundle",
    "load_subgroup_impact_report",
    "load_transportability_report",
    "load_uncertainty_report",
    "persist_champion_policy_dossier",
    "persist_constraint_satisfaction_report",
    "persist_governance_gate_packet",
    "persist_implementation_plan",
    "persist_policy_artifact_bundle",
    "persist_policy_brief",
    "persist_policy_frontier_report",
    "persist_translator_compliance_diagnostic_report",
    "persist_rejected_alternatives_summary",
    "persist_replayable_audit_bundle",
    "persist_subgroup_impact_report",
    "persist_transportability_report",
    "persist_uncertainty_report",
]
