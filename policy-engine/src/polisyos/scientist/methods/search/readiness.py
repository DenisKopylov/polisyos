"""Decision-readiness contracts for promoted policy artifacts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, Literal, SupportsFloat

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef, SchemaInfo
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.foundry.validation import (
    maybe_load_foundry_phase2_closure_report,
    normalize_phase2_artifact_family,
)
from polisyos.ir import UncertaintyType
from polisyos.ir.analytics.causal import DataReadinessReport, load_data_readiness_report
from polisyos.ir.analytics.cross_graph import CrossGraphEvidenceProfile, EvidenceSourceState
from polisyos.ir.registry import DataReadinessReportRef
from polisyos.scientist.evidence.decision_readiness import DecisionReadiness
from polisyos.scientist.methods.discovery.priors import PriorKnowledgeBundle
from polisyos.scientist.methods.search.artifact_minimality import (
    ArtifactFunction,
    ArtifactMinimalityMixin,
    artifact_functions_field,
)
from polisyos.scientist.methods.search.uncertainty import UncertaintyEnvelope
from polisyos.scientist.policy_design.objectives import ConstraintStatus, PolicyEvaluationVector
from polisyos.scientist.policy_design.phase3 import Phase3CertificateStatus
from polisyos.scientist.policy_design.schema import PolicyCandidateSchema

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.scientist.methods.search.judge_stack import JudgeVerdict

READINESS_CONTRACT_SCHEMA_NAME = "polisyos.scientist.search.DecisionReadinessContract"


class ReadinessRequirement(BaseModel):
    """Versioned operational requirement for one readiness level."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    readiness_level: DecisionReadiness
    required_judges_passed: list[str]
    required_uncertainty_bounds: dict[UncertaintyType, float]
    mandatory_human_gate: bool
    evidence_depth_required: str
    replicated_evidence_required: bool = False
    senior_human_gate_required: bool = False


class ReadinessAssessment(BaseModel):
    """Per-level assessment result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    readiness_level: DecisionReadiness
    passed: bool
    reasons: list[str] = Field(default_factory=list)


class DecisionReadinessContract(ArtifactMinimalityMixin):
    """Persisted readiness payload attached to promotion metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    artifact_functions: set[ArtifactFunction] = Field(
        default_factory=lambda: artifact_functions_field(
            ArtifactFunction.PROMOTION_GATING,
            ArtifactFunction.REPLAY_AUDIT,
        )
    )
    readiness_level: DecisionReadiness
    required_judges_passed: list[str]
    required_uncertainty_bounds: dict[UncertaintyType, float]
    mandatory_human_gate: bool
    assumptions_must_be_surfaced: list[str]
    expiry_conditions: list[str]
    evidence_depth_required: str
    phase3_gate: Phase3CertificateStatus = Field(default_factory=Phase3CertificateStatus.missing)
    assessments: list[ReadinessAssessment] = Field(default_factory=list)
    metadata: dict[str, object] = Field(default_factory=dict)


class DecisionReadinessEvaluator:
    """Top-down readiness evaluator with versioned defaults."""

    def __init__(
        self,
        *,
        requirements: list[ReadinessRequirement] | None = None,
        store: ArtifactStore | None = None,
    ) -> None:
        self._requirements = requirements or self.default_requirements()
        self._store = store

    @staticmethod
    def default_requirements() -> list[ReadinessRequirement]:
        return [
            ReadinessRequirement(
                readiness_level=DecisionReadiness.DEPLOYMENT_READY,
                required_judges_passed=[
                    "structural",
                    "statistical",
                    "robustness",
                    "governance",
                    "reproducibility",
                    "compute",
                ],
                required_uncertainty_bounds=_uncertainty_bounds(0.1, 0.2),
                mandatory_human_gate=True,
                evidence_depth_required="replicated",
                replicated_evidence_required=True,
                senior_human_gate_required=True,
            ),
            ReadinessRequirement(
                readiness_level=DecisionReadiness.RECOMMENDATION_READY,
                required_judges_passed=[
                    "structural",
                    "statistical",
                    "robustness",
                    "governance",
                    "reproducibility",
                    "compute",
                ],
                required_uncertainty_bounds=_uncertainty_bounds(0.2, 0.3),
                mandatory_human_gate=True,
                evidence_depth_required="meta_analytic",
            ),
            ReadinessRequirement(
                readiness_level=DecisionReadiness.SIMULATION_READY,
                required_judges_passed=[
                    "structural",
                    "statistical",
                    "robustness",
                    "reproducibility",
                ],
                required_uncertainty_bounds=_uncertainty_bounds(0.3, 0.4),
                mandatory_human_gate=False,
                evidence_depth_required="single_study",
            ),
            ReadinessRequirement(
                readiness_level=DecisionReadiness.EXTERNAL_BRIEFING,
                required_judges_passed=[
                    "structural",
                    "statistical",
                    "robustness",
                    "governance",
                    "reproducibility",
                ],
                required_uncertainty_bounds=_uncertainty_bounds(0.3, 0.5),
                mandatory_human_gate=True,
                evidence_depth_required="single_study",
            ),
            ReadinessRequirement(
                readiness_level=DecisionReadiness.ANALYST_ADVISORY,
                required_judges_passed=[
                    "structural",
                    "statistical",
                    "reproducibility",
                ],
                required_uncertainty_bounds=_uncertainty_bounds(0.5, 0.7),
                mandatory_human_gate=False,
                evidence_depth_required="single_study",
            ),
            ReadinessRequirement(
                readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
                required_judges_passed=["structural", "reproducibility"],
                required_uncertainty_bounds=_uncertainty_bounds(1.0, 1.0),
                mandatory_human_gate=False,
                evidence_depth_required="single_study",
            ),
        ]

    def evaluate(
        self,
        *,
        candidate: PolicyCandidateSchema,
        judge_verdict: JudgeVerdict,
        uncertainty_envelope: UncertaintyEnvelope,
        evaluation_vector: PolicyEvaluationVector | None = None,
        cross_graph_profile: CrossGraphEvidenceProfile | None = None,
        prior_knowledge_bundle: PriorKnowledgeBundle | None = None,
        evidence_support_summary: dict[str, object] | None = None,
        evidence_metadata: dict[str, object] | None = None,
        data_readiness_report: DataReadinessReport | None = None,
        data_readiness_report_ref: ArtifactRef | None = None,
        claim_mode: Literal["proof_only", "bounds", "estimation"] = "estimation",
        phase3_gate: Phase3CertificateStatus | None = None,
    ) -> DecisionReadinessContract:
        pending_human_gate = judge_verdict.composite_decision == "defer_to_human"
        support_summary = _resolve_evidence_support_summary(
            prior_knowledge_bundle,
            explicit_summary=evidence_support_summary,
        )
        actual_evidence_depth = _resolve_evidence_depth(
            candidate,
            evaluation_vector,
            prior_knowledge_bundle=prior_knowledge_bundle,
            evidence_support_summary=support_summary,
        )
        runtime_metadata = dict(evidence_metadata or {})
        resolved_phase3_gate = (
            phase3_gate
            or _resolve_phase3_gate(runtime_metadata)
            or Phase3CertificateStatus.missing()
        )
        resolved_artifact_family = normalize_phase2_artifact_family(
            str(runtime_metadata.get("artifact_family") or ""),
            estimator_name=(
                None
                if runtime_metadata.get("estimator_name") is None
                else str(runtime_metadata.get("estimator_name"))
            ),
            query_type=(
                None
                if runtime_metadata.get("query_type") is None
                else str(runtime_metadata.get("query_type"))
            ),
        )
        runtime_metadata["artifact_family"] = resolved_artifact_family
        latent_governance = _resolve_latent_governance(runtime_metadata)
        latent_resolution_error = _resolve_latent_discovery_resolution_error(runtime_metadata)
        phase2_closure = _resolve_phase2_closure(runtime_metadata, store=self._store)
        phase2_family_summary = _resolve_relevant_phase2_closure_family(
            phase2_closure,
            artifact_family=resolved_artifact_family,
        )
        resolved_data_readiness = data_readiness_report
        if (
            resolved_data_readiness is None
            and data_readiness_report_ref is not None
            and self._store is not None
        ):
            try:
                resolved_data_readiness = load_data_readiness_report(
                    _ensure_ir_artifact_store(self._store),
                    DataReadinessReportRef.model_validate(
                        data_readiness_report_ref.model_dump(mode="json")
                    ),
                )
            except Exception:
                resolved_data_readiness = None
        resolved_dp_robustness = _resolve_dp_robustness_summary(
            runtime_metadata,
            data_readiness_report=resolved_data_readiness,
        )
        readiness_cap_reason = None
        promotable_source = bool(runtime_metadata.get("promotable_source", True))
        degradation_mode = str(runtime_metadata.get("degradation_mode") or "").strip().lower()
        latent_readiness_cap = _resolve_latent_governance_readiness_cap(latent_governance)
        fabric_cap, fabric_cap_reason = _resolve_fabric_readiness_cap(runtime_metadata)
        if latent_resolution_error is not None:
            readiness_cap_reason = "latent_discovery_bundle_unreadable"
        elif latent_readiness_cap == "proof_only":
            readiness_cap_reason = "latent_discovery_proof_only"
        elif latent_readiness_cap == "bounds_ready" and claim_mode == "estimation":
            readiness_cap_reason = "latent_discovery_bounds_only"
        elif not promotable_source:
            readiness_cap_reason = "evaluation_source_not_promotable"
        elif degradation_mode in {"research_only", "no_promotion"}:
            readiness_cap_reason = "evaluation_degradation_mode"
        elif resolved_phase3_gate is not None and not resolved_phase3_gate.gate_passed:
            readiness_cap_reason = "phase3_gate_blocked"
        elif _phase2_closure_blocks_readiness(phase2_family_summary):
            readiness_cap_reason = _phase2_readiness_cap_reason(phase2_family_summary)
        elif fabric_cap is not None:
            readiness_cap_reason = fabric_cap_reason
        elif claim_mode != "proof_only" and resolved_data_readiness is not None:
            if resolved_data_readiness.decision in {"block", "unknown"}:
                readiness_cap_reason = _dp_readiness_cap_reason(
                    resolved_dp_robustness,
                    default="data_readiness_blocked",
                )
            elif resolved_data_readiness.decision == "warn":
                readiness_cap_reason = _dp_readiness_cap_reason(
                    resolved_dp_robustness,
                    default="data_readiness_warn",
                )
        readiness_cap = _resolve_readiness_cap(
            runtime_metadata,
            data_readiness_report=resolved_data_readiness,
            claim_mode=claim_mode,
        )
        if resolved_phase3_gate is not None and not resolved_phase3_gate.gate_passed:
            readiness_cap = DecisionReadiness.RESEARCH_ARTIFACT
        elif fabric_cap is not None and (
            readiness_cap is None or _readiness_rank(fabric_cap) < _readiness_rank(readiness_cap)
        ):
            readiness_cap = fabric_cap

        assessments: list[ReadinessAssessment] = []
        selected = self._requirements[-1]
        for requirement in self._requirements:
            reasons = _assessment_failures(
                requirement=requirement,
                judge_verdict=judge_verdict,
                uncertainty_envelope=uncertainty_envelope,
                actual_evidence_depth=actual_evidence_depth,
                pending_human_gate=pending_human_gate,
                phase3_gate=resolved_phase3_gate,
            )
            if readiness_cap is not None and _readiness_rank(
                requirement.readiness_level
            ) > _readiness_rank(readiness_cap):
                reasons = [*reasons, f"readiness_capped:{readiness_cap.value}"]
            passed = not reasons
            assessments.append(
                ReadinessAssessment(
                    readiness_level=requirement.readiness_level,
                    passed=passed,
                    reasons=reasons,
                )
            )
            if passed:
                selected = requirement
                break

        surfaced = _surface_assumptions(
            candidate=candidate,
            evaluation_vector=evaluation_vector,
            judge_verdict=judge_verdict,
            cross_graph_profile=cross_graph_profile,
            prior_knowledge_bundle=prior_knowledge_bundle,
            evidence_support_summary=support_summary,
            actual_evidence_depth=actual_evidence_depth,
        )
        if latent_governance is not None:
            surfaced = _dedupe_strings(
                [
                    *surfaced,
                    *(
                        str(value)
                        for value in _iterable_values(
                            latent_governance.get("surfaced_assumptions", [])
                        )
                    ),
                    *(
                        f"latent_falsification:{value}"
                        for value in _iterable_values(
                            latent_governance.get("surfaced_falsification_tests", [])
                        )
                    ),
                    *(
                        f"latent_no_promotion:{value}"
                        for value in _iterable_values(
                            latent_governance.get("no_promotion_reasons", [])
                        )
                    ),
                ]
            )
        expiry = _expiry_conditions(candidate)
        metadata = {
            "pending_human_gate": pending_human_gate,
            "actual_evidence_depth": actual_evidence_depth,
            "prior_evidence_invalidated": any(
                card.failure_type == "platform_meta_evaluation_failed"
                for card in judge_verdict.blocking_failures
            ),
            "evaluation_backend_kind": runtime_metadata.get("backend_kind"),
            "evaluation_fidelity_mode": runtime_metadata.get("fidelity_mode"),
            "evaluation_promotable_source": runtime_metadata.get("promotable_source", True),
            "evaluation_degradation_mode": runtime_metadata.get("degradation_mode"),
            "evaluation_provenance_notes": list(
                _iterable_values(runtime_metadata.get("notes", []) or [])
            ),
            "artifact_family": resolved_artifact_family,
            "claim_mode": claim_mode,
            "prior_knowledge_status": (
                prior_knowledge_bundle.status if prior_knowledge_bundle is not None else "missing"
            ),
            "evidence_support_summary": support_summary,
            "cross_graph_source_statuses": (
                {
                    key: value.status.value
                    for key, value in (
                        cross_graph_profile.source_statuses.items()
                        if cross_graph_profile is not None
                        else []
                    )
                }
            ),
            "phase3_gate_passed": (
                resolved_phase3_gate.gate_passed if resolved_phase3_gate is not None else False
            ),
            "phase3_blocking_reasons": (
                list(resolved_phase3_gate.blocking_reasons)
                if resolved_phase3_gate is not None
                else list(Phase3CertificateStatus.missing().blocking_reasons)
            ),
        }
        if resolved_phase3_gate is not None:
            metadata["phase3_gate"] = resolved_phase3_gate.model_dump(mode="json")
        if phase2_closure is not None:
            metadata["phase2_closure"] = dict(phase2_closure)
        if phase2_family_summary is not None:
            metadata["phase2_closure_family"] = str(
                phase2_family_summary.get("artifact_family")
                or phase2_family_summary.get("family")
                or runtime_metadata.get("artifact_family")
                or ""
            )
            metadata["phase2_closure_status"] = str(
                phase2_family_summary.get("status")
                or ("pass" if phase2_family_summary.get("passes_all", False) else "fail")
            )
        if latent_governance is not None:
            metadata["latent_governance"] = dict(latent_governance)
            metadata["latent_falsification_tests"] = list(
                _iterable_values(latent_governance.get("surfaced_falsification_tests", []))
            )
            metadata["latent_no_promotion_reasons"] = list(
                _iterable_values(latent_governance.get("no_promotion_reasons", []))
            )
            metadata["not_for_decision_support"] = bool(
                latent_governance.get("not_for_decision_support", True)
            )
            latent_metadata = latent_governance.get("metadata")
            if isinstance(latent_metadata, dict):
                trust_level = latent_metadata.get("trust_level")
                if trust_level is not None:
                    metadata["latent_trust_level"] = str(trust_level)
                resolution_label = latent_metadata.get("resolution_label")
                if resolution_label is not None:
                    metadata["latent_resolution_label"] = str(resolution_label)
                separated_pairs = latent_metadata.get("separated_pairs")
                if isinstance(separated_pairs, list):
                    metadata["latent_separated_pairs"] = [str(value) for value in separated_pairs]
        if latent_resolution_error is not None:
            metadata["latent_discovery_resolution_error"] = dict(latent_resolution_error)
        if readiness_cap is not None:
            metadata["readiness_cap"] = readiness_cap.value
            metadata["readiness_cap_reason"] = readiness_cap_reason or "unspecified"
        if fabric_cap is not None:
            metadata["fabric_readiness_cap"] = fabric_cap.value
            metadata["fabric_readiness_cap_reason"] = fabric_cap_reason or "fabric_trust_gate"
        if resolved_data_readiness is not None:
            metadata["data_readiness_decision"] = resolved_data_readiness.decision
            metadata["data_readiness_can_run_estimation"] = (
                resolved_data_readiness.can_run_estimation
            )
        if resolved_dp_robustness is not None:
            metadata["dp_effective_status"] = resolved_dp_robustness["effective_status"]
            metadata["dp_block_reason"] = resolved_dp_robustness.get("block_reason")
            if resolved_dp_robustness.get("distortion_radius") is not None:
                metadata["dp_distortion_radius"] = resolved_dp_robustness["distortion_radius"]
            if resolved_dp_robustness.get("mechanism_family") is not None:
                metadata["dp_mechanism_family"] = resolved_dp_robustness["mechanism_family"]
            if resolved_dp_robustness.get("effect_interval") is not None:
                metadata["dp_effect_interval"] = resolved_dp_robustness["effect_interval"]
            metadata["dp_robustness"] = dict(resolved_dp_robustness)
        if data_readiness_report_ref is not None:
            metadata["data_readiness_report_ref"] = data_readiness_report_ref.model_dump(
                mode="json"
            )

        return DecisionReadinessContract(
            readiness_level=selected.readiness_level,
            required_judges_passed=list(selected.required_judges_passed),
            required_uncertainty_bounds=dict(selected.required_uncertainty_bounds),
            mandatory_human_gate=selected.mandatory_human_gate,
            assumptions_must_be_surfaced=surfaced,
            expiry_conditions=expiry,
            evidence_depth_required=selected.evidence_depth_required,
            phase3_gate=resolved_phase3_gate or Phase3CertificateStatus.missing(),
            assessments=assessments,
            metadata=metadata,
        )


def persist_decision_readiness_contract(
    store: ArtifactStore,
    contract: DecisionReadinessContract,
    *,
    inputs: list[InputRef] | None = None,
) -> ArtifactRef:
    """Persist decision readiness contract helper."""
    return store.put_json(
        contract,
        PutOptions(
            kind="scientist.decision_readiness_contract",
            media_type="application/json",
            schema=SchemaInfo(
                name=READINESS_CONTRACT_SCHEMA_NAME,
                version=contract.schema_version,
            ),
            inputs=list(inputs or []),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )


def load_decision_readiness_contract(
    store: ArtifactStore,
    ref: ArtifactRef,
) -> DecisionReadinessContract:
    """Load decision readiness contract."""
    from polisyos.core.artifacts import load_core_json_artifact

    payload = load_core_json_artifact(store, ref)
    return DecisionReadinessContract.model_validate(payload)


def _uncertainty_bounds(
    statistical: float,
    structural: float,
) -> dict[UncertaintyType, float]:
    return {
        UncertaintyType.STATISTICAL: statistical,
        UncertaintyType.STRUCTURAL: structural,
        UncertaintyType.TRANSPORT: structural,
        UncertaintyType.MEASUREMENT: statistical,
        UncertaintyType.MODEL: structural,
        UncertaintyType.OPTIMIZATION: structural,
    }


def _assessment_failures(
    *,
    requirement: ReadinessRequirement,
    judge_verdict: JudgeVerdict,
    uncertainty_envelope: UncertaintyEnvelope,
    actual_evidence_depth: str,
    pending_human_gate: bool,
    phase3_gate: Phase3CertificateStatus | None = None,
) -> list[str]:
    reasons: list[str] = []
    for judge_name in requirement.required_judges_passed:
        judge = judge_verdict.per_judge.get(judge_name)
        if judge is None or not judge.passed:
            reasons.append(f"judge_failed:{judge_name}")

    for uncertainty_type, threshold in requirement.required_uncertainty_bounds.items():
        observed = uncertainty_envelope.uncertainties[uncertainty_type].level
        if observed > threshold:
            reasons.append(
                f"uncertainty_exceeded:{uncertainty_type.value}:{observed:.3f}>{threshold:.3f}"
            )

    if requirement.mandatory_human_gate and pending_human_gate:
        reasons.append("mandatory_human_gate_pending")

    depth_rank = {"single_study": 1, "meta_analytic": 2, "replicated": 3}
    if depth_rank.get(actual_evidence_depth, 0) < depth_rank.get(
        requirement.evidence_depth_required,
        0,
    ):
        reasons.append(
            f"evidence_depth:{actual_evidence_depth}<{requirement.evidence_depth_required}"
        )

    if requirement.replicated_evidence_required and actual_evidence_depth != "replicated":
        reasons.append("replicated_evidence_required")

    if (
        phase3_gate is not None
        and not phase3_gate.gate_passed
        and requirement.readiness_level is not DecisionReadiness.RESEARCH_ARTIFACT
    ):
        reasons.extend(list(phase3_gate.blocking_reasons))

    return reasons


def _resolve_phase3_gate(
    evidence_metadata: dict[str, object],
) -> Phase3CertificateStatus | None:
    payload = evidence_metadata.get("phase3_gate")
    if payload is None:
        return None
    if isinstance(payload, Phase3CertificateStatus):
        return payload
    if isinstance(payload, dict):
        try:
            return Phase3CertificateStatus.model_validate(payload)
        except (TypeError, ValueError):
            return None
    return None


def _resolve_readiness_cap(
    evidence_metadata: dict[str, object],
    *,
    data_readiness_report: DataReadinessReport | None = None,
    claim_mode: Literal["proof_only", "bounds", "estimation"] = "estimation",
) -> DecisionReadiness | None:
    fabric_cap, _fabric_reason = _resolve_fabric_readiness_cap(evidence_metadata)
    if _resolve_latent_discovery_resolution_error(evidence_metadata) is not None:
        return DecisionReadiness.RESEARCH_ARTIFACT
    latent_governance = _resolve_latent_governance(evidence_metadata)
    latent_readiness_cap = _resolve_latent_governance_readiness_cap(latent_governance)
    if latent_readiness_cap == "proof_only":
        return DecisionReadiness.RESEARCH_ARTIFACT
    if latent_readiness_cap == "bounds_ready" and claim_mode == "estimation":
        return DecisionReadiness.ANALYST_ADVISORY
    promotable_source = bool(evidence_metadata.get("promotable_source", True))
    degradation_mode = str(evidence_metadata.get("degradation_mode") or "").strip().lower()
    if not promotable_source:
        return DecisionReadiness.RESEARCH_ARTIFACT
    if degradation_mode in {"research_only", "no_promotion"}:
        return DecisionReadiness.RESEARCH_ARTIFACT
    artifact_family = normalize_phase2_artifact_family(
        str(evidence_metadata.get("artifact_family") or ""),
        estimator_name=(
            None
            if evidence_metadata.get("estimator_name") is None
            else str(evidence_metadata.get("estimator_name"))
        ),
        query_type=(
            None
            if evidence_metadata.get("query_type") is None
            else str(evidence_metadata.get("query_type"))
        ),
    )
    phase2_closure = _resolve_phase2_closure(evidence_metadata)
    phase2_family_summary = _resolve_relevant_phase2_closure_family(
        phase2_closure,
        artifact_family=artifact_family,
    )
    if _phase2_closure_blocks_readiness(phase2_family_summary):
        return DecisionReadiness.RESEARCH_ARTIFACT
    if claim_mode == "proof_only":
        return None
    if data_readiness_report is not None:
        if data_readiness_report.decision in {"block", "unknown"}:
            return DecisionReadiness.RESEARCH_ARTIFACT
        if data_readiness_report.decision == "warn":
            return _most_restrictive_cap(DecisionReadiness.ANALYST_ADVISORY, fabric_cap)
    return fabric_cap


_READINESS_ORDER = {
    DecisionReadiness.RESEARCH_ARTIFACT: 0,
    DecisionReadiness.ANALYST_ADVISORY: 1,
    DecisionReadiness.EXTERNAL_BRIEFING: 2,
    DecisionReadiness.SIMULATION_READY: 3,
    DecisionReadiness.RECOMMENDATION_READY: 4,
    DecisionReadiness.DEPLOYMENT_READY: 5,
}


def _readiness_rank(level: DecisionReadiness) -> int:
    return _READINESS_ORDER[level]


def _most_restrictive_cap(
    lhs: DecisionReadiness,
    rhs: DecisionReadiness | None,
) -> DecisionReadiness:
    if rhs is not None and _readiness_rank(rhs) < _readiness_rank(lhs):
        return rhs
    return lhs


def _resolve_fabric_readiness_cap(
    evidence_metadata: dict[str, object],
) -> tuple[DecisionReadiness | None, str | None]:
    explicit = evidence_metadata.get("fabric_readiness_cap")
    explicit_cap, explicit_reason = _coerce_fabric_cap(explicit)
    if explicit_cap is not None:
        return explicit_cap, explicit_reason

    trust_issues = evidence_metadata.get("fabric_trust_issues")
    if isinstance(trust_issues, list) and trust_issues:
        reason = str(trust_issues[0])
        blocker_codes = {
            "FABRIC_QUALITY_FAILED",
            "FABRIC_QUALITY_UNKNOWN",
            "FABRIC_LINEAGE_MISSING",
            "FABRIC_ACCESS_RESTRICTED",
            "FABRIC_SOURCE_TRUST_LOW",
        }
        if any(str(issue) in blocker_codes for issue in trust_issues):
            return DecisionReadiness.RESEARCH_ARTIFACT, reason
        return DecisionReadiness.ANALYST_ADVISORY, reason

    rows = _fabric_decision_rows(evidence_metadata)
    for row in rows:
        quality = _mapping(row.get("quality"))
        lineage = _mapping(row.get("lineage"))
        access = _mapping(row.get("access"))
        quality_status = str(quality.get("status") or "").strip().lower()
        lineage_status = str(lineage.get("status") or "").strip().lower()
        classification = str(access.get("classification") or "").strip().lower()
        freshness = str(lineage.get("freshness") or "").strip().lower()
        if not freshness:
            trust_metadata = _mapping(lineage.get("trust_metadata"))
            freshness = str(trust_metadata.get("freshness") or "").strip().lower()
        if quality_status in {"failed", "unknown_quality"}:
            return DecisionReadiness.RESEARCH_ARTIFACT, f"fabric_quality_{quality_status}"
        if lineage_status in {"untraced", "disputed"}:
            return DecisionReadiness.RESEARCH_ARTIFACT, f"fabric_lineage_{lineage_status}"
        if classification == "restricted":
            return DecisionReadiness.RESEARCH_ARTIFACT, "fabric_access_restricted"
        if freshness == "stale":
            return DecisionReadiness.ANALYST_ADVISORY, "fabric_evidence_stale"

    source_trust = _fabric_source_trust_tier(evidence_metadata)
    if source_trust in {"low", "unknown"}:
        return DecisionReadiness.RESEARCH_ARTIFACT, "fabric_source_trust_low"
    freshness = str(evidence_metadata.get("fabric_evidence_freshness") or "").strip().lower()
    if freshness == "stale":
        return DecisionReadiness.ANALYST_ADVISORY, "fabric_evidence_stale"
    return None, None


def _fabric_source_trust_tier(evidence_metadata: Mapping[str, object]) -> str:
    direct = str(evidence_metadata.get("fabric_source_trust_tier") or "").strip().lower()
    if direct:
        return direct
    payload = evidence_metadata.get("fabric_source_scorecards")
    if not isinstance(payload, Mapping):
        return ""
    scorecards = payload.get("scorecards")
    if isinstance(scorecards, Mapping):
        payload = scorecards
    for scorecard in payload.values():
        row = _mapping(scorecard)
        metrics = row.get("metrics")
        if not isinstance(metrics, list):
            continue
        for metric in metrics:
            metric_row = _mapping(metric)
            if metric_row.get("name") != "source_trust":
                continue
            reason = str(metric_row.get("reason") or "").strip().lower()
            if "source_trust=" in reason:
                return reason.split("source_trust=", 1)[1].split()[0]
            score = metric_row.get("score")
            if isinstance(score, (int, float)) and float(score) < 0.5:
                return "low"
    return ""


def _coerce_fabric_cap(value: object) -> tuple[DecisionReadiness | None, str | None]:
    if isinstance(value, DecisionReadiness):
        return value, "fabric_trust_gate"
    if isinstance(value, str):
        try:
            return DecisionReadiness(value), "fabric_trust_gate"
        except ValueError:
            return None, None
    if isinstance(value, dict):
        raw_level = value.get("level") or value.get("readiness_level") or value.get("cap")
        try:
            return DecisionReadiness(str(raw_level)), str(
                value.get("reason") or "fabric_trust_gate"
            )
        except (TypeError, ValueError):
            return None, None
    return None, None


def _fabric_decision_rows(evidence_metadata: dict[str, object]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    decision_data = evidence_metadata.get("fabric_decision_data")
    if isinstance(decision_data, list):
        rows.extend(_mapping(row) for row in decision_data)
    trust_refs = evidence_metadata.get("fabric_trust_refs")
    if isinstance(trust_refs, dict):
        rows.extend(_mapping(row) for row in trust_refs.values())
    return [row for row in rows if row]


def _mapping(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "model_dump"):
        payload = value.model_dump(mode="json")
        return dict(payload) if isinstance(payload, dict) else {}
    return {}


def _iterable_values(value: object) -> Iterable[object]:
    if isinstance(value, Iterable):
        return value
    raise TypeError(f"Expected an iterable value, got {type(value).__name__}")


def _resolve_latent_governance(
    evidence_metadata: dict[str, object],
) -> dict[str, object] | None:
    payload = evidence_metadata.get("latent_governance")
    if not isinstance(payload, dict) or not payload.get("active", False):
        return None
    return payload


def _resolve_latent_governance_readiness_cap(
    payload: dict[str, object] | None,
) -> Literal["proof_only", "bounds_ready", "estimation_ready"] | None:
    if not isinstance(payload, dict):
        return None
    cap = str(payload.get("readiness_cap") or "").strip().lower()
    if cap == "proof_only":
        return "proof_only"
    if cap == "bounds_ready":
        return "bounds_ready"
    if cap == "estimation_ready":
        return "estimation_ready"
    return None


def _resolve_latent_discovery_resolution_error(
    evidence_metadata: dict[str, object],
) -> dict[str, object] | None:
    payload = evidence_metadata.get("latent_discovery_resolution_error")
    if not isinstance(payload, dict):
        return None
    return payload


def _resolve_phase2_closure(
    evidence_metadata: dict[str, object],
    *,
    store: ArtifactStore | None = None,
) -> dict[str, Any] | None:
    payload = evidence_metadata.get("phase2_closure")
    if isinstance(payload, dict):
        return {str(key): value for key, value in payload.items()}

    ref_payload = evidence_metadata.get("phase2_closure_report_ref")
    if ref_payload is not None and store is not None:
        try:
            ref = (
                ref_payload
                if isinstance(ref_payload, ArtifactRef)
                else ArtifactRef.model_validate(ref_payload)
            )
            from polisyos.foundry.validation.phase2_closure import (
                load_foundry_phase2_closure_report,
            )

            artifact_report = load_foundry_phase2_closure_report(store, ref)
            return {
                "phase": artifact_report.phase_id,
                "artifact_families": {
                    key: value.model_dump(mode="json")
                    for key, value in artifact_report.artifact_families.items()
                },
            }
        except Exception:
            return None

    report_path = evidence_metadata.get("phase2_closure_report_path")
    path_report = maybe_load_foundry_phase2_closure_report(
        explicit_path=None if report_path is None else str(report_path),
    )
    if path_report is None:
        return None
    return {
        "phase": path_report.phase_id,
        "artifact_families": {
            key: value.model_dump(mode="json")
            for key, value in path_report.artifact_families.items()
        },
    }


def _resolve_relevant_phase2_closure_family(
    phase2_closure: dict[str, Any] | None,
    *,
    artifact_family: str,
) -> dict[str, Any] | None:
    if not isinstance(phase2_closure, dict):
        return None
    families = phase2_closure.get("artifact_families")
    if not isinstance(families, dict):
        return None
    normalized_family = artifact_family.strip()
    exact = families.get(normalized_family)
    if isinstance(exact, dict):
        return {"artifact_family": normalized_family, **exact}
    for family_name, payload in families.items():
        if not isinstance(payload, dict):
            continue
        applies_to = payload.get("applies_to")
        if isinstance(applies_to, list) and normalized_family in {
            str(item).strip() for item in applies_to
        }:
            return {"artifact_family": str(family_name), **payload}
    return None


def _phase2_closure_blocks_readiness(
    family_summary: dict[str, Any] | None,
) -> bool:
    if not isinstance(family_summary, dict):
        return False
    status = str(family_summary.get("status") or "").strip().lower()
    if status in {"missing", "fail", "failed", "incomplete", "blocked"}:
        return True
    if "passes_all" in family_summary:
        return not bool(family_summary.get("passes_all"))
    deliverables = family_summary.get("deliverables")
    if isinstance(deliverables, list) and deliverables:
        return any(
            str(item.get("status") or "").strip().lower() not in {"pass", "passed", "green"}
            for item in deliverables
            if isinstance(item, dict)
        )
    return False


def _phase2_readiness_cap_reason(
    family_summary: dict[str, Any] | None,
) -> str:
    if not isinstance(family_summary, dict):
        return "phase2_closure_incomplete"
    family = str(
        family_summary.get("artifact_family") or family_summary.get("family") or "phase2"
    ).strip()
    return f"phase2_closure_incomplete:{family}"


def _resolve_dp_robustness_summary(
    evidence_metadata: dict[str, object],
    *,
    data_readiness_report: DataReadinessReport | None = None,
) -> dict[str, object] | None:
    if data_readiness_report is not None:
        dp_distortion = data_readiness_report.dp_distortion
        if isinstance(dp_distortion, dict):
            return dict(dp_distortion)
    payload = evidence_metadata.get("dp_robustness")
    if not isinstance(payload, dict):
        return None
    effective_status = payload.get("effective_status") or payload.get("dp_effective_status")
    if effective_status is None:
        return None
    return dict(payload)


def _dp_readiness_cap_reason(
    dp_robustness: dict[str, object] | None,
    *,
    default: str,
) -> str:
    if not isinstance(dp_robustness, dict):
        return default
    status = str(dp_robustness.get("effective_status") or "").strip().lower()
    if status == "bounded":
        return "dp_bounds_only"
    if status == "unidentifiable":
        return "dp_release_unidentifiable"
    if status == "blocked":
        block_reason = dp_robustness.get("block_reason")
        if block_reason is not None:
            return f"dp_release_blocked:{block_reason}"
        return "dp_release_blocked"
    return default


def _dedupe_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        normalized = str(value).strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        output.append(normalized)
    return output


def _resolve_evidence_depth(
    candidate: PolicyCandidateSchema,
    evaluation_vector: PolicyEvaluationVector | None,
    *,
    prior_knowledge_bundle: PriorKnowledgeBundle | None,
    evidence_support_summary: dict[str, object],
) -> str:
    raw = str(candidate.metadata.get("evidence_depth", "")).strip().lower()
    if raw in {"single_study", "meta_analytic", "replicated"}:
        requested = raw
    elif bool(candidate.metadata.get("replicated_evidence")):
        requested = "replicated"
    else:
        requested = ""
    if evaluation_vector is not None:
        score = evaluation_vector.secondary.get("evidence_depth")
        if not requested and score is not None and score.value >= 0.8:
            requested = "meta_analytic"
    if requested in {"meta_analytic", "replicated"} and not _supports_advanced_evidence_depth(
        prior_knowledge_bundle,
        evidence_support_summary=evidence_support_summary,
    ):
        return "single_study"
    return requested or "single_study"


def _surface_assumptions(
    *,
    candidate: PolicyCandidateSchema,
    evaluation_vector: PolicyEvaluationVector | None,
    judge_verdict: JudgeVerdict,
    cross_graph_profile: CrossGraphEvidenceProfile | None,
    prior_knowledge_bundle: PriorKnowledgeBundle | None,
    evidence_support_summary: dict[str, object],
    actual_evidence_depth: str,
) -> list[str]:
    surfaced: list[str] = []
    for assumption in candidate.evidence_assumptions:
        surfaced.append(assumption.description)
    for transport_assumption in candidate.transport_assumptions:
        surfaced.append(transport_assumption.description)
        surfaced.extend(transport_assumption.caveats)
    for model_assumption in candidate.trinity_bundle.model_spec.assumptions:
        surfaced.append(model_assumption.description)
    if evaluation_vector is not None:
        for name, status in evaluation_vector.constraint_statuses.items():
            if status is ConstraintStatus.NEAR_BINDING:
                surfaced.append(f"Hard constraint near binding: {name}")
    surfaced.extend(_evidence_channel_notes(cross_graph_profile, prior_knowledge_bundle))
    requested_depth = str(candidate.metadata.get("evidence_depth", "")).strip().lower()
    if (
        requested_depth in {"meta_analytic", "replicated"}
        and actual_evidence_depth == "single_study"
    ):
        surfaced.append(
            "Evidence depth remains single_study because academic prior support coverage is unavailable or incomplete."
        )
    if not evidence_support_summary.get("available", False):
        surfaced.append("Academic prior support channel is unavailable for this run.")
    surfaced.extend(card.description for card in judge_verdict.blocking_failures)
    surfaced.extend(card.description for card in judge_verdict.warnings if card.is_blocker)
    deduped: list[str] = []
    seen: set[str] = set()
    for item in surfaced:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        deduped.append(text)
    return deduped


def _resolve_evidence_support_summary(
    prior_knowledge_bundle: PriorKnowledgeBundle | None,
    *,
    explicit_summary: dict[str, object] | None,
) -> dict[str, object]:
    if explicit_summary:
        return dict(explicit_summary)
    if prior_knowledge_bundle is None:
        return {
            "available": False,
            "status": "missing",
            "resolved_edges": 0,
            "total_edges": 0,
            "coverage_ratio": 0.0,
        }
    total_edges = len(prior_knowledge_bundle.query_edge_keys)
    unresolved_edges = len(prior_knowledge_bundle.unresolved_edges)
    resolved_edges = max(total_edges - unresolved_edges, 0)
    coverage_ratio = (
        float(resolved_edges / total_edges)
        if total_edges > 0
        else (1.0 if prior_knowledge_bundle.status == "ok" else 0.0)
    )
    return {
        "available": prior_knowledge_bundle.status == "ok",
        "status": prior_knowledge_bundle.status,
        "resolved_edges": resolved_edges,
        "total_edges": total_edges,
        "coverage_ratio": coverage_ratio,
    }


def _supports_advanced_evidence_depth(
    prior_knowledge_bundle: PriorKnowledgeBundle | None,
    *,
    evidence_support_summary: dict[str, object],
) -> bool:
    if prior_knowledge_bundle is None or prior_knowledge_bundle.status != "ok":
        return False
    if prior_knowledge_bundle.warnings or not prior_knowledge_bundle.support_rows:
        return False
    if not bool(evidence_support_summary.get("available", False)):
        return False
    for support in prior_knowledge_bundle.support_rows:
        if support.support_scope == "hnsw_selected_subset_unreconciled":
            if (
                support.independence_status != "independently_reconciled"
                or support.n_articles < 2
                or len(set(support.article_refs)) < 2
            ):
                return False
        if (
            support.confidence is None
            or support.confidence_status.value != "candidate"
            or support.evidence_strength is None
            or support.evidence_strength_status.value != "candidate"
        ):
            return False
    coverage_ratio = evidence_support_summary.get("coverage_ratio", 0.0) or 0.0
    if isinstance(coverage_ratio, str | SupportsFloat):
        return float(coverage_ratio) >= 0.8
    raise TypeError(f"Expected a numeric coverage ratio, got {type(coverage_ratio).__name__}")


def _evidence_channel_notes(
    cross_graph_profile: CrossGraphEvidenceProfile | None,
    prior_knowledge_bundle: PriorKnowledgeBundle | None,
) -> list[str]:
    notes: list[str] = []
    if cross_graph_profile is not None:
        for source_name, status in cross_graph_profile.source_statuses.items():
            if status.status is EvidenceSourceState.AVAILABLE:
                continue
            notes.append(f"Evidence channel unavailable: {source_name} ({status.status.value}).")
    if prior_knowledge_bundle is not None:
        for source_name, status in prior_knowledge_bundle.source_statuses.items():
            if status.status is EvidenceSourceState.AVAILABLE:
                continue
            notes.append(
                f"Prior knowledge source unavailable: {source_name} ({status.status.value})."
            )
    return notes


def _expiry_conditions(candidate: PolicyCandidateSchema) -> list[str]:
    return [
        "upstream_CAS_inputs_changed",
        "freshness_violation_detected",
        "hidden_holdout_or_calibration_rotation_invalidated_prior_evidence",
        "governance_or_legal_regime_changed",
        f"trinity_bundle_changed:{candidate.trinity_bundle.problem_frame.problem_id}",
    ]


__all__ = [
    "DecisionReadiness",
    "DecisionReadinessContract",
    "DecisionReadinessEvaluator",
    "ReadinessAssessment",
    "ReadinessRequirement",
    "load_decision_readiness_contract",
    "persist_decision_readiness_contract",
]
