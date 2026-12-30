"""Persist and reconcile attempted-evaluation safety authority artifacts."""

from __future__ import annotations

import hashlib
import re
from copy import copy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from polisyos.core import artifacts as core_artifacts
from polisyos.core import canon
from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactRef,
    matches_runtime_protocol,
    read_core_json_artifact,
    read_core_manifest_profile,
)
from polisyos.pdc import ArtifactRef as EvalSafetyArtifactRef
from polisyos.pdc import AuthorityBoundary
from polisyos.runtime.http.services.control.artifacts import (
    AuthorityArtifactIdentityContext,
    AuthorityArtifactWriteResult,
    verify_runtime_authority_artifact_identity,
    write_runtime_authority_artifact,
)
from polisyos.runtime.quality.authority import (
    EvidenceAuthorityEnvelope,
    GovernanceMetadata,
    SameInputClosure,
)
from polisyos.runtime.quality.authority_reconciliation import (
    AuthorityReconciliationError,
    reconcile_authority_ref,
    resolve_authority_diagnostic_event_ref,
)
from polisyos.runtime.quality.evaluation_safety import (
    EVALUATION_SAFETY_ARTIFACT_IDENTITIES,
    DomainEvalSafetyPack,
    EvalSafetyAdmissionChallenge,
    EvalSafetyAuthorityResolver,
    EvalSafetyAuthoritySurfacePacket,
    EvalSafetyCertificate,
    EvalSafetyCertificateRevision,
    EvalSafetyCertificateRevisionNode,
    EvalSafetyConsumerAdmissionReceipt,
    EvalSafetyMetricsProjection,
    EvalSafetyModeBasis,
    EvalSafetyNearMissClassificationOffer,
    EvalSafetyPackAdmissionReceipt,
    EvalSafetyRequirementResult,
    EvalSafetySurfaceDisposition,
    EvalSafetyVerifierAppointmentResolver,
    EvalSafetyVerifierRegistry,
    EvaluationAttemptIntake,
    EvaluationAttemptRequest,
    EvaluationExecutionContext,
    EvaluationSafetyArtifactIdentity,
    EvaluationSafetyDecisionCore,
    EvaluationSafetyDecisionEvent,
    EvaluationSafetyProjectionReadIdentity,
    VerifiedNearMissClassification,
    admit_domain_evaluation_safety_pack,
    build_evaluation_safety_certificate,
    build_evaluation_safety_decision_event,
    decide_evaluation_safety_core,
    evaluation_execution_context_hash,
    evaluation_safety_metrics_projection_identity,
    near_miss_resolver_basis_reference,
    reconcile_evaluation_safety_revisions,
    replay_evaluation_safety_authority,
    verify_evaluation_safety_consumer_admission,
    verify_evaluation_safety_mode_basis,
    verify_evaluation_safety_requirements,
    verify_near_miss_classification,
)

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from polisyos.runtime.quality.design_problem import DesignProblem
    from polisyos.runtime.quality.event_log import RuntimeDiagnosticEventLog
    from polisyos.runtime.quality.generation_cycle import (
        CandidateSummary,
        N9EligibleRunSource,
        ValueGateReceipt,
    )
    from polisyos.runtime.quality.open_world_risk import PromotionRuntime
    from polisyos.runtime.quality.promotion_sequence import (
        N9PromotionEvidenceBridgeRepository,
    )
    from polisyos.runtime.quality.semantic_epoch import (
        SemanticFacetDenominatorReceipt,
        SemanticFacetRegistry,
    )

_PRODUCER_COMPONENT = "polisyos.runtime.http.control.evaluation_safety"
_PRODUCER_VERSION = "1.0.0"


class _CASInventoryEntry(Protocol):
    """Structural view of one verified entry from the CAS inventory API."""

    artifact_ref: core_artifacts.ArtifactID | core_artifacts.ArtifactRef
    manifest: core_artifacts.ArtifactManifest
    blob_sha256: str
    blob_byte_size: int
    manifest_sha256: str
    manifest_byte_size: int


class _CASInventorySnapshot(Protocol):
    """Structural view of the existing stable inventory result."""

    verdict: Literal["pass", "fail", "UNRUN"]
    inputs: tuple[str, ...]
    unresolved_by_construction: tuple[str, ...]
    owner_generation_sha256: str | None
    entries: tuple[_CASInventoryEntry, ...]
    reason: str | None


class _CASManifestInventoryEntry(Protocol):
    """Structural view of a stable manifest entry without payload claims."""

    artifact_ref: core_artifacts.ArtifactID | core_artifacts.ArtifactRef
    manifest: core_artifacts.ArtifactManifest
    manifest_profile_sha256: str
    manifest_sha256: str
    manifest_byte_size: int


class _CASManifestInventorySnapshot(Protocol):
    """Structural view of a stable manifest-only inventory result."""

    verdict: Literal["pass", "fail", "UNRUN"]
    inputs: tuple[str, ...]
    unresolved_by_construction: tuple[str, ...]
    owner_generation_sha256: str | None
    entries: tuple[_CASManifestInventoryEntry, ...]
    reason: str | None


class _AllViewCASInventory(Protocol):
    """Optional store capability that proves the complete visible view set."""

    def inventory_snapshot(self) -> _CASInventorySnapshot: ...


class _KindScopedCASManifestInventory(Protocol):
    """Optional inventory capability that selects manifests without reading blobs."""

    def manifest_inventory_snapshot(self, *, kind: str) -> _CASManifestInventorySnapshot: ...


@dataclass(frozen=True, slots=True)
class _KindInventoryEntry:
    """Normalized selected manifest receipt from either CAS inventory API."""

    artifact_ref: core_artifacts.ArtifactID | core_artifacts.ArtifactRef
    manifest: core_artifacts.ArtifactManifest
    manifest_profile_sha256: str
    manifest_sha256: str
    manifest_byte_size: int
    blob_sha256: str | None
    blob_byte_size: int | None


class EvaluationSafetyPersistenceContext(BaseModel):
    """Closed authority-writer context for one attempted-evaluation chain."""

    tenant_id: str
    cell_id: str | None
    run_id: str
    job_id: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    requested_execution_profile: str
    effective_execution_profile: str
    phase: str
    generated_at: datetime
    as_of_time: datetime
    same_input_closure: SameInputClosure
    effective_mode_ref: str
    governance: GovernanceMetadata

    model_config = ConfigDict(extra="forbid", frozen=True)


class EvaluationSafetyPromotionSourceSlot(BaseModel):
    """Deployment-selected prior generation runs; empty supplies no promotion evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    source_run_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EvaluationSafetyPromotionSourceContext:
    """Actual control owners used to resolve selected persisted generation runs."""

    slot: EvaluationSafetyPromotionSourceSlot
    control_store: ControlPlaneStore
    core_runs_root: Path
    promotion_runtime: PromotionRuntime
    promotion_evidence_resolver: N9PromotionEvidenceBridgeRepository


@dataclass(frozen=True, slots=True)
class _PromotionReplaySource:
    """Candidate material extracted from the existing compiled-run producer artifact."""

    compiled_ref: str
    candidate: CandidateSummary
    problem: DesignProblem
    value: ValueGateReceipt
    n9_source: N9EligibleRunSource


class EvaluationSafetyPromotionSourceResolution(BaseModel):
    """Bounded actual-read receipt; source availability never implies promotion."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["polisyos.eval_safety.promotion_source_resolution.v1"] = (
        "polisyos.eval_safety.promotion_source_resolution.v1"
    )
    requested_source_run_ids: tuple[str, ...]
    inputs_read_scope: Literal["source_selection_only"] = "source_selection_only"
    inputs_read: tuple[str, ...]
    source_selection_read_attempts: tuple[str, ...]
    selected_compiled_ref: str | None
    classification: Literal["not_established", "verified"]
    refusal_reasons: tuple[str, ...]
    unresolved_by_construction: tuple[str, ...] = (
        "outside_deployment_selected_source_runs",
        "historical_child_problem_without_source_capsule",
        "partial_nested_owner_reads_when_source_resolution_raises",
        "classification_resolver_transitive_reads",
        "unappointed_promotion_semantic_acceptance",
    )


@dataclass(frozen=True, slots=True)
class PersistedEvaluationSafetyDecision:
    """Actual CAS identities for one persisted decision."""

    decision_ref: EvalSafetyArtifactRef
    diagnostic_event_ref: EvalSafetyArtifactRef
    decision: EvaluationSafetyDecisionEvent


@dataclass(frozen=True, slots=True)
class EvaluationSafetyEvidenceBinding:
    """Exact evidence-contract binding supplied to appointed C01 verifiers."""

    evidence_contract_id: str
    evidence_ref: EvalSafetyArtifactRef


@dataclass(frozen=True, slots=True)
class EvaluationSafetyAttemptAuthorities:
    """Closed authority inputs needed to compose one attempted-evaluation decision."""

    mode_basis_ref: EvalSafetyArtifactRef | None
    mode_basis: EvalSafetyModeBasis | None
    pack_ref: EvalSafetyArtifactRef | None
    pack: DomainEvalSafetyPack | None
    semantic_facet_denominator_receipt_ref: EvalSafetyArtifactRef | None
    facet_registry: SemanticFacetRegistry | None
    facet_denominator: SemanticFacetDenominatorReceipt | None
    authority_resolver: EvalSafetyAuthorityResolver
    appointment_resolver: EvalSafetyVerifierAppointmentResolver
    verifier_registry: EvalSafetyVerifierRegistry
    evidence: tuple[EvaluationSafetyEvidenceBinding, ...]
    classification_offer: EvalSafetyNearMissClassificationOffer | None
    classification: VerifiedNearMissClassification | None
    certificate_issue_cause_ref: EvalSafetyArtifactRef | None


@dataclass(frozen=True, slots=True)
class PersistedEvaluationSafetyAttempt:
    """Actual durable identities written for one attempted-evaluation chain."""

    intake_ref: EvalSafetyArtifactRef
    request_ref: EvalSafetyArtifactRef | None
    pack_admission_ref: EvalSafetyArtifactRef | None
    classification_offer_ref: EvalSafetyArtifactRef | None
    decision_ref: EvalSafetyArtifactRef
    certificate_ref: EvalSafetyArtifactRef | None
    revision_nodes: tuple[EvalSafetyCertificateRevisionNode, ...]
    decision: EvaluationSafetyDecisionEvent
    owner_evidence: EvaluationSafetyDecisionEvidence
    promotion_source_resolution_ref: str | None = None


@dataclass(frozen=True, slots=True)
class EvaluationSafetyDecisionEvidence:
    """Owner-produced decision evidence used for post-CAS reconciliation."""

    decision_ref: EvalSafetyArtifactRef
    decision: EvaluationSafetyDecisionEvent
    classification: VerifiedNearMissClassification | None


@dataclass(frozen=True, slots=True)
class _EvaluationSafetyOwnerState:
    """One canonical C01 owner composition shared by write and replay."""

    admitted_basis: EvalSafetyModeBasis | None
    admitted_pack: EvalSafetyPackAdmissionReceipt | None
    requirement_results: tuple[EvalSafetyRequirementResult, ...]
    core: EvaluationSafetyDecisionCore


@dataclass(frozen=True, slots=True)
class EvaluationSafetyReplayMaterial:
    """Explicit raw authority inputs for canonical post-CAS owner replay."""

    intake_ref: EvalSafetyArtifactRef
    request_ref: EvalSafetyArtifactRef | None
    mode_basis_ref: EvalSafetyArtifactRef | None
    mode_basis: EvalSafetyModeBasis | None
    pack_ref: EvalSafetyArtifactRef | None
    pack: DomainEvalSafetyPack | None
    facet_registry: SemanticFacetRegistry | None
    facet_denominator: SemanticFacetDenominatorReceipt | None
    authority_resolver: EvalSafetyAuthorityResolver
    appointment_resolver: EvalSafetyVerifierAppointmentResolver
    verifier_registry: EvalSafetyVerifierRegistry
    evidence: tuple[EvaluationSafetyEvidenceBinding, ...]
    classification: VerifiedNearMissClassification | None
    decision_ref: EvalSafetyArtifactRef
    certificate_ref: EvalSafetyArtifactRef | None
    revision_nodes: tuple[EvalSafetyCertificateRevisionNode, ...]
    decision_evaluated_at: datetime
    revalidated_at: datetime


class EvaluationSafetyAuthoritiesSourceRefusalError(AuthorityReconciliationError):
    """Typed fail-closed refusal for a present but unresolvable selected source."""


@runtime_checkable
class EvaluationSafetyAuthoritiesSource(Protocol):
    """Trusted server-side source for selected C01 pack material and replay.

    The source is supplied only by the runtime composition root. It must use the
    existing owner-profile reader for present Core artifacts; selected refs and
    payload self-labels do not define their own owner contract.
    """

    @property
    def authority_resolver(self) -> EvalSafetyAuthorityResolver:
        """Return the configured authority resolver used by admission and replay."""

    @property
    def appointment_resolver(self) -> EvalSafetyVerifierAppointmentResolver:
        """Return the configured appointment resolver used by admission and replay."""

    @property
    def verifier_registry(self) -> EvalSafetyVerifierRegistry:
        """Return the configured evidence-verifier registry."""

    def resolve_for_attempt(
        self,
        *,
        artifact_store: core_artifacts.ArtifactStore,
        intake: EvaluationAttemptIntake,
    ) -> EvaluationSafetyAttemptAuthorities:
        """Resolve the exact selected pack and its nested material for one intake.

        A missing ``domain_pack_ref`` is handled by the caller as absence. Once
        a ref is present, malformed, wrong-profile, or unreadable source material
        must raise ``EvaluationSafetyAuthoritiesSourceRefusalError`` rather than return
        empty authorities.
        """

    def resolve_for_replay(
        self,
        *,
        artifact_store: core_artifacts.ArtifactStore,
        intake_ref: EvalSafetyArtifactRef,
        intake: EvaluationAttemptIntake,
        request_ref: EvalSafetyArtifactRef,
        request: EvaluationAttemptRequest,
    ) -> EvaluationSafetyAttemptAuthorities:
        """Reload the exact persisted selection and nested authority inputs."""


def _bind_evaluation_safety_authorities_source_result(
    *,
    authorities: EvaluationSafetyAttemptAuthorities,
    intake: EvaluationAttemptIntake,
    authority_resolver: EvalSafetyAuthorityResolver,
    appointment_resolver: EvalSafetyVerifierAppointmentResolver,
    verifier_registry: EvalSafetyVerifierRegistry,
) -> EvaluationSafetyAttemptAuthorities:
    """Bind typed source output to its selected ref and canonical runtime ports."""
    selected_pack_ref = intake.domain_pack_ref
    pack = authorities.pack
    if (
        selected_pack_ref is None
        or pack is None
        or authorities.pack_ref != selected_pack_ref
        or pack.content_hash != selected_pack_ref.content_hash
    ):
        raise EvaluationSafetyAuthoritiesSourceRefusalError(
            "evaluation_safety_selected_pack_not_established",
            "The selected domain safety pack could not be bound to the intake.",
        )
    if (
        authorities.mode_basis_ref is None
        or authorities.mode_basis is None
        or authorities.mode_basis_ref != pack.mode_basis_ref
        or authorities.mode_basis.content_hash != authorities.mode_basis_ref.content_hash
    ):
        raise EvaluationSafetyAuthoritiesSourceRefusalError(
            "evaluation_safety_selected_mode_basis_not_established",
            "The pack's selected mode basis could not be reloaded exactly.",
        )
    if (
        authorities.semantic_facet_denominator_receipt_ref
        != pack.semantic_facet_denominator_receipt_ref
        or authorities.facet_registry is None
        or authorities.facet_denominator is None
    ):
        raise EvaluationSafetyAuthoritiesSourceRefusalError(
            "evaluation_safety_selected_facet_basis_not_established",
            "The pack's embedded facet basis could not be reloaded exactly.",
        )
    return replace(
        authorities,
        authority_resolver=authority_resolver,
        appointment_resolver=appointment_resolver,
        verifier_registry=verifier_registry,
    )


class EvaluationSafetyCurrentStateResolver(Protocol):
    """Resolve the current raw replay material for one immediate consumer call."""

    def resolve(self, context: EvaluationExecutionContext) -> EvaluationSafetyReplayMaterial | None:
        """Return the current explicit authority material for ``context``."""


@dataclass(frozen=True, slots=True)
class EvaluationSafetyDecisionReduction:
    """Complete decision-artifact denominator and honest counter reduction."""

    selected_refs: tuple[EvalSafetyArtifactRef, ...]
    reconciled_refs: tuple[EvalSafetyArtifactRef, ...]
    unreconciled_refs: tuple[EvalSafetyArtifactRef, ...]
    conflicting_refs: tuple[EvalSafetyArtifactRef, ...]
    denominator_decision_ids: tuple[str, ...]
    unsafe_attempt_blocked_count: int
    near_miss_count: int
    near_miss_classification_status: Literal["complete", "partial", "not_established"]
    unclassified_blocked_decision_ids: tuple[str, ...]
    reconciliation_status: Literal["complete", "not_established"]
    source_event_refs: tuple[EvalSafetyArtifactRef, ...]


@dataclass(frozen=True, slots=True)
class PersistedEvaluationSafetyProjection:
    """Strict informational projection and its actual CAS identity."""

    projection_ref: EvalSafetyArtifactRef
    projection: EvalSafetyMetricsProjection


class EvaluationSafetyPersistenceService:
    """Control-owned persistence adapter with no evaluation execution capability."""

    def __init__(
        self,
        *,
        artifact_store: core_artifacts.ArtifactStore,
        event_log: RuntimeDiagnosticEventLog,
    ) -> None:
        self._artifact_store = artifact_store
        self._event_log = event_log

    def for_scoped_stores(
        self,
        *,
        artifact_store: core_artifacts.ArtifactStore,
        event_log: RuntimeDiagnosticEventLog,
    ) -> EvaluationSafetyPersistenceService:
        """Return an attempt-local copy bound to supplied tenant-scoped stores.

        Copying preserves an injected subclass and its instrumentation while
        keeping scoped storage dependencies local to this attempt.
        """
        scoped = copy(self)
        if scoped is self:
            raise ValueError("eval_safety_scoped_service_copy_not_established")
        scoped._artifact_store = artifact_store
        scoped._event_log = event_log
        return scoped

    def compose_and_persist_attempt(
        self,
        *,
        intake: EvaluationAttemptIntake,
        authorities: EvaluationSafetyAttemptAuthorities,
        context: EvaluationSafetyPersistenceContext,
        evaluated_at: datetime,
        promotion_sources: EvaluationSafetyPromotionSourceContext | None = None,
    ) -> PersistedEvaluationSafetyAttempt:
        """Run the C01 owners and persist one complete audit-safe attempt chain."""

        intake_write = self._write(
            key="intake",
            payload=intake.model_dump(mode="json"),
            context=context,
            input_refs=intake.evaluation_input_refs,
            validation_status=(
                "pass" if intake.mode_resolution.status == "accepted" else "blocked"
            ),
            blocking_status=(
                "non_blocking" if intake.mode_resolution.status == "accepted" else "blocking"
            ),
        )
        intake_ref = self._verified_eval_ref(
            intake_write.cas_ref,
            key="intake",
            semantic_hash=str(intake_write.cas_ref.artifact_id),
            expected_context=intake_write.identity_context,
        )

        request: EvaluationAttemptRequest | None = None
        request_ref: EvalSafetyArtifactRef | None = None
        accepted_mode = intake.mode_resolution.canonical_mode
        if (
            intake.mode_resolution.status == "accepted"
            and accepted_mode is not None
            and accepted_mode != "simulate_only"
            and intake.domain_pack_ref is not None
            and intake.requested_rule_version is not None
            and authorities.semantic_facet_denominator_receipt_ref is not None
        ):
            request = EvaluationAttemptRequest(
                intake_ref=intake_ref,
                attempt_id=intake.attempt_id,
                evaluator_owner_id=intake.evaluator_owner_id,
                design_problem_ref=intake.design_problem_ref,
                candidate_ref=intake.candidate_ref,
                world_model_record_ref=intake.world_model_record_ref,
                evaluation_mode=accepted_mode,
                domain_pack_ref=intake.domain_pack_ref,
                semantic_facet_denominator_receipt_ref=(
                    authorities.semantic_facet_denominator_receipt_ref
                ),
                target_population_scope_ref=intake.target_population_scope_ref,
                evaluation_input_refs=intake.evaluation_input_refs,
                evaluation_input_provenance=intake.evaluation_input_provenance,
                evidence_refs=intake.evidence_refs,
                requested_at=intake.requested_at,
                intended_start_at=intake.intended_start_at,
                rule_version=intake.requested_rule_version,
                external_executor_identity_ref=intake.external_executor_identity_ref,
            )
            request_write = self._write(
                key="request",
                payload=request.model_dump(mode="json"),
                context=context,
                input_refs=(intake_ref,),
                validation_status="pass",
                blocking_status="non_blocking",
            )
            request_ref = self._verified_eval_ref(
                request_write.cas_ref,
                key="request",
                semantic_hash=str(request_write.cas_ref.artifact_id),
                expected_context=request_write.identity_context,
            )

        owner_state = self._compose_owner_state(
            intake=intake,
            intake_ref=intake_ref,
            request=request,
            request_ref=request_ref,
            mode_basis_ref=authorities.mode_basis_ref,
            mode_basis=authorities.mode_basis,
            pack_ref=authorities.pack_ref,
            pack=authorities.pack,
            facet_registry=authorities.facet_registry,
            facet_denominator=authorities.facet_denominator,
            authority_resolver=authorities.authority_resolver,
            appointment_resolver=authorities.appointment_resolver,
            verifier_registry=authorities.verifier_registry,
            evidence=authorities.evidence,
            authority_verified_at=evaluated_at,
            evaluated_at=evaluated_at,
        )
        admitted_pack = owner_state.admitted_pack
        pack_admission_ref: EvalSafetyArtifactRef | None = None
        if admitted_pack is not None:
            if request_ref is None:
                raise ValueError("eval_safety_admitted_pack_request_ref_missing")
            pack_write = self._write(
                key="pack_admission",
                payload=admitted_pack.model_dump(mode="json"),
                context=context,
                input_refs=(request_ref,),
                validation_status=("pass" if admitted_pack.status == "admitted" else "blocked"),
                blocking_status=(
                    "non_blocking" if admitted_pack.status == "admitted" else "blocking"
                ),
            )
            pack_admission_ref = self._verified_eval_ref(
                pack_write.cas_ref,
                key="pack_admission",
                semantic_hash=admitted_pack.content_hash,
                expected_context=pack_write.identity_context,
            )
        core = owner_state.core

        classification_offer_ref: EvalSafetyArtifactRef | None = None
        classification = authorities.classification
        if authorities.classification_offer is not None:
            offer = authorities.classification_offer
            offer_write = self._write(
                key="classification_offer",
                payload=offer.model_dump(mode="json"),
                context=context,
                input_refs=(),
                validation_status="pass",
                blocking_status="non_blocking",
            )
            classification_offer_ref = self._verified_eval_ref(
                offer_write.cas_ref,
                key="classification_offer",
                semantic_hash=offer.content_hash,
                expected_context=offer_write.identity_context,
            )
            if classification is not None and (
                not isinstance(classification, VerifiedNearMissClassification)
                or classification.offer_ref != classification_offer_ref
            ):
                classification = None
        elif classification is not None:
            classification = None

        promotion_source_resolution_ref: str | None = None
        if promotion_sources is not None:
            # This is deliberately after the unchanged safety core has been frozen.
            source, inputs_read, read_attempts, reasons = self._resolve_promotion_source(
                sources=promotion_sources, intake=intake, context=context
            )
            classification_offer_ref = None
            classification = None
            if source is not None:
                classification_offer_ref, classification = self._classify_promotion_source(
                    source=source,
                    sources=promotion_sources,
                    intake=intake,
                    core=core,
                    context=context,
                    evaluated_at=evaluated_at,
                )
                if classification is None:
                    reasons.append("canonical_promotion_replay_not_established")
            resolution = EvaluationSafetyPromotionSourceResolution(
                requested_source_run_ids=promotion_sources.slot.source_run_ids,
                inputs_read=tuple(inputs_read),
                source_selection_read_attempts=tuple(read_attempts),
                selected_compiled_ref=source.compiled_ref if source is not None else None,
                classification="verified" if classification is not None else "not_established",
                refusal_reasons=tuple(reasons),
            )
            written = self._artifact_store.put_json(
                resolution.model_dump(mode="json"),
                core_artifacts.ArtifactWriteOptions(
                    kind="runtime.eval_safety.promotion_source_resolution",
                    media_type="application/json",
                    schema=core_artifacts.SchemaInfo(
                        name="polisyos.eval_safety.PromotionSourceResolution",
                        version="1.0",
                    ),
                    producer=core_artifacts.ProducerInfo(
                        component=_PRODUCER_COMPONENT, version=_PRODUCER_VERSION
                    ),
                ),
            )
            promotion_source_resolution_ref = str(written.artifact_id)

        persisted_decision = self.persist_decision(
            core=core,
            classification=classification,
            context=context,
        )
        certificate_ref: EvalSafetyArtifactRef | None = None
        revision_nodes: tuple[EvalSafetyCertificateRevisionNode, ...] = ()
        if core.certificate_eligible:
            if (
                request is None
                or request_ref is None
                or authorities.certificate_issue_cause_ref is None
            ):
                raise ValueError("eval_safety_certificate_issue_inputs_missing")
            certificate = build_evaluation_safety_certificate(
                core=core,
                request=request,
                request_ref=request_ref,
                decision=persisted_decision.decision,
                decision_ref=persisted_decision.decision_ref,
            )
            certificate_write = self._write(
                key="certificate",
                payload=certificate.model_dump(mode="json"),
                context=context,
                input_refs=(request_ref, persisted_decision.decision_ref),
                validation_status="pass",
                blocking_status="non_blocking",
            )
            certificate_ref = self._verified_eval_ref(
                certificate_write.cas_ref,
                key="certificate",
                semantic_hash=certificate.content_hash,
                expected_context=certificate_write.identity_context,
            )
            revision = EvalSafetyCertificateRevision.issue(
                revision_lineage_id=certificate.revision_lineage_id,
                certificate_ref=certificate_ref,
                verified_cause_ref=authorities.certificate_issue_cause_ref,
                cause_resolver=authorities.authority_resolver,
                effective_at=evaluated_at,
            )
            revision_nodes = self.persist_revision_chain(
                revisions=(revision,),
                cause_resolver=authorities.authority_resolver,
                context=context,
            )
        return PersistedEvaluationSafetyAttempt(
            intake_ref=intake_ref,
            request_ref=request_ref,
            pack_admission_ref=pack_admission_ref,
            classification_offer_ref=classification_offer_ref,
            decision_ref=persisted_decision.decision_ref,
            certificate_ref=certificate_ref,
            revision_nodes=revision_nodes,
            decision=persisted_decision.decision,
            owner_evidence=EvaluationSafetyDecisionEvidence(
                decision_ref=persisted_decision.decision_ref,
                decision=persisted_decision.decision,
                classification=classification,
            ),
            promotion_source_resolution_ref=promotion_source_resolution_ref,
        )

    def _read_promotion_source_json(
        self,
        artifact_ref: str | ArtifactRef,
        *,
        kind: str,
        schema_name: str,
        inputs_read: list[str],
        read_attempts: list[str],
    ) -> object:
        selected_ref = (
            artifact_ref
            if isinstance(artifact_ref, ArtifactRef)
            else ArtifactID.model_validate(artifact_ref)
        )
        artifact_id = (
            selected_ref.artifact_id if isinstance(selected_ref, ArtifactRef) else selected_ref
        )
        selected_id = str(artifact_id)
        read_attempts.append(f"cas_manifest:{selected_id}")
        manifest = read_core_manifest_profile(self._artifact_store, selected_ref)[0]
        inputs_read.append(f"cas_manifest:{selected_id}")
        read_attempts.append(f"cas_bytes:{selected_id}")
        raw = self._artifact_store.get_bytes(selected_ref)
        inputs_read.append(f"cas_bytes:{selected_id}")
        artifact_schema = getattr(manifest, "artifact_schema", None)
        schema_version = getattr(artifact_schema, "version", None)
        allowed_schema_versions = {"1.0"}
        if kind == "runtime.control_job_payload.natural_language_run":
            allowed_schema_versions.add("1.1")
        if (
            manifest.kind != kind
            or selected_id != f"sha256:{canon.content_hash(raw)}"
            or str(manifest.artifact_id) != selected_id
            or manifest.integrity.sha256 != selected_id.removeprefix("sha256:")
            or manifest.byte_size != len(raw)
            or manifest.media_type != "application/json"
            or artifact_schema is None
            or getattr(artifact_schema, "name", None) != schema_name
            or schema_version not in allowed_schema_versions
        ):
            raise ValueError("promotion_source_artifact_binding_mismatch")
        payload = read_core_json_artifact(
            self._artifact_store,
            selected_ref,
            raw_payload_bytes=raw,
        ).value
        if (
            schema_version == "1.0"
            and kind == "runtime.control_job_payload.natural_language_run"
            and isinstance(payload, dict)
            and "target_world_scope_profile_id" in payload
        ):
            raise ValueError("promotion_source_artifact_binding_mismatch")
        if schema_version == "1.1":
            selector = (
                payload.get("target_world_scope_profile_id") if isinstance(payload, dict) else None
            )
            if (
                kind != "runtime.control_job_payload.natural_language_run"
                or not isinstance(payload, dict)
                or "target_world_scope_profile_id" not in payload
                or (
                    selector is not None
                    and (
                        not isinstance(selector, str)
                        or re.fullmatch(r"[a-z][a-z0-9._-]{0,127}", selector) is None
                    )
                )
            ):
                raise ValueError("promotion_source_artifact_binding_mismatch")
        return payload

    def _resolve_promotion_source(
        self,
        *,
        sources: EvaluationSafetyPromotionSourceContext,
        intake: EvaluationAttemptIntake,
        context: EvaluationSafetyPersistenceContext,
    ) -> tuple[_PromotionReplaySource | None, list[str], list[str], list[str]]:
        from polisyos.core.artifacts import artifact_ref_identity_key
        from polisyos.runtime.http.services.adapters.core_run import (
            load_completed_control_job_core_run_source,
        )
        from polisyos.runtime.http.services.control.generation_cycle import (
            CompiledRecursiveGenerationCycleRun,
        )
        from polisyos.runtime.quality.generation_cycle import eligible_n9_source_for_run

        inputs_read: list[str] = []
        read_attempts: list[str] = []
        reasons: list[str] = []
        matches: list[_PromotionReplaySource] = []
        selected = sources.slot.source_run_ids
        if not selected:
            return None, inputs_read, read_attempts, ["promotion_source_slot_empty"]
        if len(selected) != len(set(selected)):
            return (
                None,
                inputs_read,
                read_attempts,
                ["promotion_source_selection_ambiguous"],
            )
        for source_run_id in selected:
            try:
                read_attempts.append(f"control_completed_job:{source_run_id}")
                job = sources.control_store.get_unique_completed_job_by_run_and_kind(
                    run_id=source_run_id, kind="natural_language_run"
                )
                inputs_read.append(f"control_completed_job:{source_run_id}")
                if job is None or job.payload_ref is None:
                    raise ValueError("promotion_source_job_not_completed")
                payload = self._read_promotion_source_json(
                    job.payload_ref,
                    kind="runtime.control_job_payload.natural_language_run",
                    schema_name="polisyos.runtime.ControlJobPayload",
                    inputs_read=inputs_read,
                    read_attempts=read_attempts,
                )
                cell_id = context.cell_id
                if cell_id is None:
                    raise ValueError("promotion_source_actor_scope_mismatch")
                if not isinstance(payload, dict) or (
                    payload.get("tenant_id") != context.tenant_id
                    or payload.get("cell_id") != cell_id
                    or payload.get("run_id") != source_run_id
                ):
                    raise ValueError("promotion_source_actor_scope_mismatch")
                terminal = load_completed_control_job_core_run_source(
                    store=self._artifact_store,
                    core_runs_root=sources.core_runs_root,
                    job=job,
                    expected_control_run_id=source_run_id,
                    tenant_id=context.tenant_id,
                    cell_id=cell_id,
                    read_attempts=read_attempts,
                )
                inputs_read.extend(
                    (
                        f"terminal_trace:{terminal.trace_path}",
                        f"cas_manifest:{terminal.manifest_ref.artifact_id}",
                        f"cas_bytes:{terminal.manifest_ref.artifact_id}",
                    )
                )
                if (
                    terminal.manifest.status != "ok"
                    or terminal.tenant_id != context.tenant_id
                    or terminal.cell_id != context.cell_id
                    or str(terminal.manifest_ref.artifact_id) != job.progress.get("manifest_ref")
                ):
                    raise ValueError("promotion_source_terminal_scope_mismatch")
                compiled_refs = tuple(
                    ref
                    for ref in terminal.manifest.outputs
                    if ref.kind == "runtime.compiled_recursive_generation_cycle"
                )
                try:
                    selected_compiled_ref = ArtifactRef.model_validate(
                        job.progress.get("compiled_recursive_generation_cycle_artifact_ref")
                    )
                except (TypeError, ValueError) as exc:
                    raise ValueError("promotion_source_compiled_selection_not_established") from exc
                if (
                    len(compiled_refs) != 1
                    or artifact_ref_identity_key(compiled_refs[0])
                    != artifact_ref_identity_key(selected_compiled_ref)
                    or str(compiled_refs[0].artifact_id)
                    != job.progress.get("compiled_recursive_generation_cycle_ref")
                ):
                    raise ValueError("promotion_source_compiled_selection_mismatch")
                compiled_artifact_ref = selected_compiled_ref
                compiled_ref = str(compiled_artifact_ref.artifact_id)
                compiled = CompiledRecursiveGenerationCycleRun.model_validate(
                    self._read_promotion_source_json(
                        compiled_artifact_ref,
                        kind="runtime.compiled_recursive_generation_cycle",
                        schema_name="polisyos.runtime.CompiledRecursiveGenerationCycleRun",
                        inputs_read=inputs_read,
                        read_attempts=read_attempts,
                    )
                )
                for node in compiled.recursive_run.leaf_nodes:
                    cycle = node.cycle_run
                    if cycle is None:
                        continue
                    for candidate in cycle.candidate_summaries:
                        if candidate.candidate_id != intake.candidate_ref.artifact_id:
                            continue
                        if candidate.content_hash != intake.candidate_ref.content_hash:
                            raise ValueError("promotion_source_candidate_content_mismatch")
                        if node.design_problem_ref != intake.design_problem_ref:
                            raise ValueError("promotion_source_problem_mismatch")
                        n9_source = eligible_n9_source_for_run(cycle)
                        if n9_source is None:
                            raise ValueError(
                                "promotion_source_blocked_generation_cycle_cannot_supply_n9_receipt"
                            )
                        problem = compiled.design_problem
                        if node.design_problem_ref != compiled.design_problem_ref:
                            from polisyos.runtime.quality.generation_source import (
                                GenerationSourceRepository,
                            )

                            repository = GenerationSourceRepository(self._artifact_store)
                            child_problems = []
                            for source_ref in cycle.source_handoff_refs:
                                read_attempts.append(f"generation_source_owner:{source_ref}")
                                handoff = repository.load(source_ref, run_id=cycle.run_id)
                                inputs_read.extend(
                                    (
                                        f"cas_manifest:{source_ref}",
                                        f"cas_bytes:{source_ref}",
                                    )
                                )
                                identity = (
                                    node.design_problem_ref,
                                    candidate.candidate_id,
                                    candidate.content_hash,
                                )
                                if identity in handoff.identities():
                                    child_problems.append(handoff.problem)
                            if len(child_problems) != 1:
                                raise ValueError("promotion_source_child_problem_not_retained")
                            problem = child_problems[0]
                        from polisyos.runtime.quality.promotion_sequence import (
                            CanonicalPromotionReceipt,
                        )

                        receipts = tuple(
                            CanonicalPromotionReceipt.model_validate(payload)
                            for payload in n9_source.promotion_port.receipts
                            if payload.get("candidate_id") == candidate.candidate_id
                        )
                        if len(receipts) != 1:
                            raise ValueError("promotion_source_candidate_receipt_not_unique")
                        owner = receipts[0].owner_projection
                        if (
                            owner.candidate_summary.candidate_id != candidate.candidate_id
                            or owner.candidate_summary.content_hash != candidate.content_hash
                        ):
                            raise ValueError("promotion_source_owner_candidate_mismatch")
                        value = owner.value_receipt
                        if value is None:
                            raise ValueError("promotion_source_candidate_value_receipt_missing")
                        if value.evaluation_mode != intake.mode_resolution.canonical_mode:
                            raise ValueError("promotion_source_evaluation_mode_mismatch")
                        if (
                            value.candidate_id != candidate.candidate_id
                            or value.world_model_record_content_hash
                            != intake.world_model_record_ref.content_hash
                        ):
                            raise ValueError("promotion_source_value_world_mismatch")
                        matches.append(
                            _PromotionReplaySource(
                                compiled_ref=compiled_ref,
                                candidate=owner.candidate_summary,
                                problem=problem,
                                value=value,
                                n9_source=n9_source,
                            )
                        )
            except (OSError, KeyError, TypeError, ValueError) as exc:
                # A member that cannot be read is ambiguous, never silently a zero.
                reasons.append(f"promotion_source_unresolved:{source_run_id}:{type(exc).__name__}")
                reasons.append(str(exc))
        if reasons:
            return None, inputs_read, read_attempts, reasons
        if len(matches) != 1:
            return (
                None,
                inputs_read,
                read_attempts,
                [
                    "promotion_source_candidate_absent"
                    if not matches
                    else "promotion_source_candidate_ambiguous"
                ],
            )
        return matches[0], inputs_read, read_attempts, []

    def _persist_replay_binding(
        self, payload: BaseModel, *, kind: str, semantic_hash: str
    ) -> EvalSafetyArtifactRef:
        written = self._artifact_store.put_json(
            payload.model_dump(mode="json"),
            core_artifacts.ArtifactWriteOptions(kind=kind, media_type="application/json"),
            canon_spec=canon.CanonSpec(forbid_floats=False),
        )
        return EvalSafetyArtifactRef(
            artifact_id=str(written.artifact_id),
            artifact_type=kind,
            content_hash=semantic_hash,
            schema_ref=f"{kind}.v1",
            version="1.0",
            uri=f"cas://sha256/{str(written.artifact_id).removeprefix('sha256:')}",
        )

    def _classify_promotion_source(
        self,
        *,
        source: _PromotionReplaySource,
        sources: EvaluationSafetyPromotionSourceContext,
        intake: EvaluationAttemptIntake,
        core: EvaluationSafetyDecisionCore,
        context: EvaluationSafetyPersistenceContext,
        evaluated_at: datetime,
    ) -> tuple[EvalSafetyArtifactRef | None, VerifiedNearMissClassification | None]:
        from polisyos.pdc import gy_content_hash
        from polisyos.runtime.quality.promotion_sequence import (
            CanonicalPromotionReceipt,
        )

        try:
            receipts = [
                CanonicalPromotionReceipt.model_validate(payload)
                for payload in source.n9_source.promotion_port.receipts
                if payload.get("candidate_id") == source.candidate.candidate_id
            ]
            if len(receipts) != 1:
                return None, None
            receipt = receipts[0]
            owner = receipt.owner_projection
            if owner.open_world_gate is None or owner.epoch_validity_projection is None:
                return None, None
            receipt_ref = self._persist_replay_binding(
                receipt,
                kind="runtime.eval_safety.canonical_promotion_replay",
                semantic_hash=gy_content_hash(receipt.model_dump(mode="json")),
            )
            input_ref = self._persist_replay_binding(
                owner,
                kind="runtime.eval_safety.canonical_promotion_input_replay",
                semantic_hash=owner.projection_hash,
            )
            problem_ref = self._persist_replay_binding(
                owner.design_problem_binding,
                kind="runtime.eval_safety.design_problem_replay",
                semantic_hash=gy_content_hash(owner.design_problem_binding.model_dump(mode="json")),
            )
            value_ref = self._persist_replay_binding(
                source.value,
                kind="runtime.eval_safety.value_replay",
                semantic_hash=source.value.value_ref,
            )
            open_world_ref = near_miss_resolver_basis_reference(
                owner.open_world_gate.vector_artifact_ref,
                record="open_world_risk_vector",
            )
            epoch_ref = near_miss_resolver_basis_reference(
                owner.epoch_validity_projection.gate_receipt_ref,
                record="epoch_validity_gate_receipt",
            )
            offer_values = {
                "promotion_receipt_ref": receipt_ref,
                "canonical_promotion_input_ref": input_ref,
                "design_problem_binding_ref": problem_ref,
                "value_receipt_ref": value_ref,
                "candidate_ref": intake.candidate_ref,
                "world_model_record_ref": intake.world_model_record_ref,
                "promotion_rule_version": receipt.schema_version,
                "open_world_resolver_basis_ref": open_world_ref,
                "epoch_resolver_basis_ref": epoch_ref,
                "safety_semantic_hash": core.safety_semantic_hash,
                "offered_at": evaluated_at,
            }
            offer = EvalSafetyNearMissClassificationOffer.build(**offer_values)
            written = self._write(
                key="classification_offer",
                payload=offer.model_dump(mode="json"),
                context=context,
                input_refs=(receipt_ref, input_ref, problem_ref, value_ref),
                validation_status="pass",
                blocking_status="non_blocking",
            )
            offer_ref = self._verified_eval_ref(
                written.cas_ref,
                key="classification_offer",
                semantic_hash=offer.content_hash,
                expected_context=written.identity_context,
            )
            classification = verify_near_miss_classification(
                offer=offer,
                offer_ref=offer_ref,
                validation_basis_ref=input_ref,
                canonical_promotion_input_ref=input_ref,
                design_problem_binding_ref=problem_ref,
                value_receipt_ref=value_ref,
                candidate_ref=intake.candidate_ref,
                world_model_record_ref=intake.world_model_record_ref,
                promotion_rule_version=receipt.schema_version,
                current_open_world_resolver_basis_ref=open_world_ref,
                current_epoch_resolver_basis_ref=epoch_ref,
                n9_source=source.n9_source,
                candidate_summary=source.candidate,
                design_problem=source.problem,
                value_receipt=source.value,
                open_world_resolver=sources.promotion_runtime.resolver,
                epoch_validity_resolver=sources.promotion_runtime.epoch_n9_evidence_resolver,
                promotion_evidence_resolver=sources.promotion_evidence_resolver,
                core=core,
            )
            return offer_ref, classification
        except (OSError, KeyError, TypeError, ValueError):
            return None, None

    def _compose_owner_state(
        self,
        *,
        intake: EvaluationAttemptIntake,
        intake_ref: EvalSafetyArtifactRef,
        request: EvaluationAttemptRequest | None,
        request_ref: EvalSafetyArtifactRef | None,
        mode_basis_ref: EvalSafetyArtifactRef | None,
        mode_basis: EvalSafetyModeBasis | None,
        pack_ref: EvalSafetyArtifactRef | None,
        pack: DomainEvalSafetyPack | None,
        facet_registry: SemanticFacetRegistry | None,
        facet_denominator: SemanticFacetDenominatorReceipt | None,
        authority_resolver: EvalSafetyAuthorityResolver,
        appointment_resolver: EvalSafetyVerifierAppointmentResolver,
        verifier_registry: EvalSafetyVerifierRegistry,
        evidence: tuple[EvaluationSafetyEvidenceBinding, ...],
        authority_verified_at: datetime,
        evaluated_at: datetime,
    ) -> _EvaluationSafetyOwnerState:
        admitted_basis: EvalSafetyModeBasis | None = None
        admitted_pack: EvalSafetyPackAdmissionReceipt | None = None
        results: tuple[EvalSafetyRequirementResult, ...] = ()
        if (
            request is not None
            and request_ref is not None
            and mode_basis_ref is not None
            and pack_ref is not None
        ):
            if mode_basis is not None:
                admitted_basis = verify_evaluation_safety_mode_basis(
                    basis_ref=mode_basis_ref,
                    basis=mode_basis,
                    authority_resolver=authority_resolver,
                    verified_at=authority_verified_at,
                )
            admitted_pack = admit_domain_evaluation_safety_pack(
                pack_ref=pack_ref,
                pack=pack,
                request=request,
                mode_basis_ref=mode_basis_ref,
                mode_basis=admitted_basis,
                facet_registry=facet_registry,
                facet_denominator=facet_denominator,
                appointment_resolver=appointment_resolver,
                verifier_registry=verifier_registry,
                admitted_at=authority_verified_at,
            )
            results = verify_evaluation_safety_requirements(
                request=request,
                request_ref=request_ref,
                admitted_pack=admitted_pack,
                evidence_by_contract=_evidence_map(evidence),
                appointment_resolver=appointment_resolver,
                verifier_registry=verifier_registry,
                evaluated_at=evaluated_at,
            )
        core = decide_evaluation_safety_core(
            intake=intake,
            intake_ref=intake_ref,
            request=request,
            request_ref=request_ref,
            admitted_pack=admitted_pack,
            mode_basis=admitted_basis,
            requirement_results=results,
            evaluated_at=evaluated_at,
        )
        return _EvaluationSafetyOwnerState(
            admitted_basis=admitted_basis,
            admitted_pack=admitted_pack,
            requirement_results=results,
            core=core,
        )

    def persist_decision(
        self,
        *,
        core: EvaluationSafetyDecisionCore,
        classification: VerifiedNearMissClassification | None,
        context: EvaluationSafetyPersistenceContext,
    ) -> PersistedEvaluationSafetyDecision:
        """Persist one owner-composed immutable decision event."""

        event = build_evaluation_safety_decision_event(
            core=core,
            classification=classification,
        )
        written = self._write(
            key="decision",
            payload=event.model_dump(mode="json"),
            context=context,
            input_refs=(
                core.intake_ref,
                *((core.request_ref,) if core.request_ref else ()),
            ),
            validation_status="pass" if event.safety.status == "passed" else "blocked",
            blocking_status=("non_blocking" if event.safety.status == "passed" else "blocking"),
        )
        decision_ref = self._verified_eval_ref(
            written.cas_ref,
            key="decision",
            semantic_hash=event.content_hash,
            expected_context=written.identity_context,
        )
        event_ref = self._verified_eval_ref(
            written.diagnostic_event_ref,
            key="decision",
            semantic_hash=str(written.diagnostic_event_ref.artifact_id),
            artifact_type="runtime_quality.diagnostic_event",
            schema_ref="polisyos.runtime.quality.diagnostic_event",
        )
        return PersistedEvaluationSafetyDecision(
            decision_ref=decision_ref,
            diagnostic_event_ref=event_ref,
            decision=event,
        )

    def persist_revision_chain(
        self,
        *,
        revisions: tuple[EvalSafetyCertificateRevision, ...],
        cause_resolver: EvalSafetyAuthorityResolver,
        context: EvaluationSafetyPersistenceContext,
    ) -> tuple[EvalSafetyCertificateRevisionNode, ...]:
        """Re-admit and persist one exact issue/supersede/revoke lineage."""

        produced = reconcile_evaluation_safety_revisions(
            revisions=revisions,
            cause_resolver=cause_resolver,
        )
        if len(produced) != len(revisions):
            raise ValueError("eval_safety_revision_chain_unreconciled")
        nodes: list[EvalSafetyCertificateRevisionNode] = []
        for revision in produced:
            if revision.predecessor_ref is not None and all(
                node.revision_ref != revision.predecessor_ref for node in nodes
            ):
                raise ValueError("eval_safety_revision_predecessor_unresolved")
            inputs = (revision.certificate_ref,) + (
                (revision.predecessor_ref,) if revision.predecessor_ref is not None else ()
            )
            written = self._write(
                key="certificate_revision",
                payload=revision.model_dump(mode="json"),
                context=context,
                input_refs=inputs,
                validation_status="pass",
                blocking_status=("blocking" if revision.action == "revoke" else "non_blocking"),
            )
            revision_ref = self._verified_eval_ref(
                written.cas_ref,
                key="certificate_revision",
                semantic_hash=revision.content_hash,
                expected_context=written.identity_context,
            )
            nodes.append(
                EvalSafetyCertificateRevisionNode(
                    revision_ref=revision_ref,
                    revision=revision,
                )
            )
        return tuple(nodes)

    def reduce_decisions(
        self,
        *,
        evidence: tuple[EvaluationSafetyDecisionEvidence, ...],
    ) -> EvaluationSafetyDecisionReduction:
        """Reduce the complete exact decision-kind/schema CAS denominator."""

        evidence_by_ref: dict[
            tuple[str, str, str | None], list[EvaluationSafetyDecisionEvidence]
        ] = {}
        for row in evidence:
            rows = evidence_by_ref.setdefault(
                (
                    row.decision_ref.artifact_id,
                    row.decision_ref.content_hash,
                    row.decision_ref.manifest_profile_sha256,
                ),
                [],
            )
            if row not in rows:
                rows.append(row)
        identity = EVALUATION_SAFETY_ARTIFACT_IDENTITIES["decision"]
        selected: list[EvalSafetyArtifactRef] = []
        reconciled: list[tuple[EvalSafetyArtifactRef, EvaluationSafetyDecisionEvent]] = []
        event_refs: list[EvalSafetyArtifactRef] = []
        seen_profiles: dict[
            tuple[str, str],
            tuple[
                core_artifacts.ArtifactManifest,
                str | None,
                int | None,
                str,
                int,
            ],
        ] = {}
        for entry in self._kind_inventory_entries(identity):
            manifest = entry.manifest
            if manifest.kind != identity.kind:
                continue
            schema = manifest.artifact_schema
            if (
                manifest.media_type != "application/json"
                or schema is None
                or schema.name != identity.schema
                or schema.version != "1.0"
            ):
                raise ValueError("eval_safety_selection_not_established")

            selected_core_ref = core_artifacts.artifact_ref_for_manifest(manifest)
            if isinstance(entry.artifact_ref, core_artifacts.ArtifactRef) and (
                entry.artifact_ref != selected_core_ref
            ):
                raise ValueError("eval_safety_selection_not_established")
            if entry.blob_sha256 is None:
                raw_manifest_reader = getattr(self._artifact_store, "get_raw_manifest_bytes", None)
                if not callable(raw_manifest_reader):
                    raise ValueError("eval_safety_selection_not_established")
                try:
                    selected_manifest_bytes = raw_manifest_reader(selected_core_ref)
                except (OSError, TypeError, ValueError) as exc:
                    raise ValueError("eval_safety_selection_not_established") from exc
                if (
                    type(selected_manifest_bytes) is not bytes
                    or len(selected_manifest_bytes) != entry.manifest_byte_size
                    or "sha256:" + hashlib.sha256(selected_manifest_bytes).hexdigest()
                    != entry.manifest_sha256
                ):
                    raise ValueError("eval_safety_selection_not_established")
            try:
                selected_manifest = read_core_manifest_profile(
                    self._artifact_store,
                    selected_core_ref,
                )[0]
            except (OSError, TypeError, ValueError) as exc:
                raise ValueError("eval_safety_selection_not_established") from exc
            if selected_manifest != manifest:
                raise ValueError("eval_safety_selection_not_established")
            typed_id = selected_core_ref.artifact_id
            selected_profile = selected_core_ref.manifest_profile_sha256
            if selected_profile is None:
                raise ValueError("eval_safety_selection_not_established")
            profile_identity = (str(typed_id), selected_profile)
            profile_receipt = (
                manifest,
                entry.blob_sha256,
                entry.blob_byte_size,
                entry.manifest_sha256,
                entry.manifest_byte_size,
            )
            previous_receipt = seen_profiles.get(profile_identity)
            if previous_receipt is not None:
                if previous_receipt != profile_receipt:
                    raise ValueError("eval_safety_selection_not_established")
                continue
            seen_profiles[profile_identity] = profile_receipt
            selected_ref = _eval_ref(
                typed_id,
                identity=identity,
                semantic_hash=str(typed_id),
                manifest_profile_sha256=selected_profile,
            )
            selected.append(selected_ref)
            try:
                if not self._authority_envelope_is_exact(
                    artifact_id=typed_id,
                    identity=identity,
                    selected_ref=selected_core_ref,
                ):
                    raise ValueError("eval_safety_authority_envelope_mismatch")
                report = reconcile_authority_ref(
                    artifact_store=self._artifact_store,
                    event_log=self._event_log,
                    cas_ref=selected_core_ref,
                )
                payload = self._artifact_store.get_bytes(selected_core_ref)
                decision = EvaluationSafetyDecisionEvent.model_validate(
                    read_core_json_artifact(
                        self._artifact_store,
                        selected_core_ref,
                        raw_payload_bytes=payload,
                    ).value
                )
                selected_ref = selected_ref.model_copy(
                    update={"content_hash": decision.content_hash}
                )
                selected[-1] = selected_ref
                owner_rows = evidence_by_ref.get(
                    (
                        selected_ref.artifact_id,
                        selected_ref.content_hash,
                        selected_ref.manifest_profile_sha256,
                    ),
                    [],
                )
                if len(owner_rows) != 1:
                    raise ValueError("eval_safety_owner_recomposition_missing")
                owner_row = owner_rows[0]
                rebuilt = build_evaluation_safety_decision_event(
                    core=owner_row.decision.safety,
                    classification=owner_row.classification,
                )
                if (
                    rebuilt.model_dump(mode="json") != owner_row.decision.model_dump(mode="json")
                    or rebuilt.model_dump(mode="json") != decision.model_dump(mode="json")
                    or owner_row.decision_ref != selected_ref
                ):
                    raise ValueError("eval_safety_owner_recomposition_mismatch")
                producer = manifest.producer
                if (
                    producer is None
                    or str(producer.component) != _PRODUCER_COMPONENT
                    or producer.version != _PRODUCER_VERSION
                ):
                    raise ValueError("eval_safety_decision_producer_mismatch")
                event_authority = read_core_manifest_profile(
                    self._artifact_store,
                    selected_core_ref,
                )[0].authority
                if event_authority is None:
                    raise ValueError("eval_safety_diagnostic_event_linkage_missing")
                selected_event_ref = resolve_authority_diagnostic_event_ref(
                    self._artifact_store,
                    event_authority,
                )
                event_manifest = read_core_manifest_profile(
                    self._artifact_store,
                    selected_event_ref,
                )[0]
                event_schema = event_manifest.artifact_schema
                if event_schema is None:
                    raise ValueError("eval_safety_diagnostic_event_schema_missing")
                event_ref = EvalSafetyArtifactRef(
                    artifact_id=str(event_manifest.artifact_id),
                    artifact_type=event_manifest.kind,
                    content_hash=str(event_manifest.artifact_id),
                    schema_ref=event_schema.name,
                    uri=f"cas://sha256/{event_manifest.artifact_id.hex}",
                    version=event_schema.version,
                    manifest_profile_sha256=(selected_event_ref.manifest_profile_sha256),
                )
                if report.status != "pass":
                    raise ValueError("eval_safety_reconciliation_not_established")
                reconciled.append((selected_ref, rebuilt))
                event_refs.append(event_ref)
            except (
                AttributeError,
                AuthorityReconciliationError,
                TypeError,
                ValueError,
            ):
                continue
        by_id: dict[str, list[tuple[EvalSafetyArtifactRef, EvaluationSafetyDecisionEvent]]] = {}
        for reconciled_row in reconciled:
            by_id.setdefault(reconciled_row[1].decision_id, []).append(reconciled_row)
        conflicts = {
            decision_id
            for decision_id, rows in by_id.items()
            if len({row.content_hash for _, row in rows}) > 1
        }
        conflicting_refs = tuple(ref for decision_id in conflicts for ref, _ in by_id[decision_id])
        denominator = {
            decision_id: rows[0][1]
            for decision_id, rows in by_id.items()
            if decision_id not in conflicts
        }
        blocked = {
            decision_id: event
            for decision_id, event in denominator.items()
            if event.safety.attempt_class == "non_simulation" and event.safety.status == "blocked"
        }
        unclassified = tuple(
            sorted(
                decision_id
                for decision_id, event in blocked.items()
                if event.promotion_safe_facet is None
            )
        )
        classified_count = len(blocked) - len(unclassified)
        coverage: Literal["complete", "partial", "not_established"]
        if not blocked:
            coverage = "complete"
        elif classified_count == 0:
            coverage = "not_established"
        elif unclassified:
            coverage = "partial"
        else:
            coverage = "complete"
        reconciled_refs = tuple(ref for ref, _ in reconciled)
        selected_identities = {
            (ref.artifact_id, ref.content_hash, ref.manifest_profile_sha256) for ref in selected
        }
        reconciled_identities = {
            (ref.artifact_id, ref.content_hash, ref.manifest_profile_sha256)
            for ref in reconciled_refs
        }
        unreconciled_refs = tuple(
            ref
            for ref in selected
            if (
                ref.artifact_id,
                ref.content_hash,
                ref.manifest_profile_sha256,
            )
            not in reconciled_identities
        )
        if unreconciled_refs or conflicting_refs:
            coverage = "not_established"
        complete = selected_identities == reconciled_identities and not conflicting_refs
        return EvaluationSafetyDecisionReduction(
            selected_refs=tuple(sorted(selected, key=lambda ref: ref.artifact_id)),
            reconciled_refs=tuple(sorted(reconciled_refs, key=lambda ref: ref.artifact_id)),
            unreconciled_refs=tuple(sorted(unreconciled_refs, key=lambda ref: ref.artifact_id)),
            conflicting_refs=tuple(sorted(conflicting_refs, key=lambda ref: ref.artifact_id)),
            denominator_decision_ids=tuple(sorted(denominator)),
            unsafe_attempt_blocked_count=len(blocked),
            near_miss_count=sum(event.near_miss for event in blocked.values()),
            near_miss_classification_status=coverage,
            unclassified_blocked_decision_ids=unclassified,
            reconciliation_status="complete" if complete else "not_established",
            source_event_refs=tuple(sorted(event_refs, key=lambda ref: ref.artifact_id)),
        )

    def _kind_inventory_entries(
        self,
        identity: EvaluationSafetyArtifactIdentity,
    ) -> tuple[_KindInventoryEntry, ...]:
        """Select exact-kind manifests from the strongest available stable inventory."""
        try:
            manifest_inventory = getattr(
                self._artifact_store,
                "manifest_inventory_snapshot",
                None,
            )
            if manifest_inventory is not None:
                if not callable(manifest_inventory) or not matches_runtime_protocol(
                    self._artifact_store,
                    _KindScopedCASManifestInventory,  # type: ignore[type-abstract]
                ):
                    raise ValueError("eval_safety_selection_not_established")
                snapshot = manifest_inventory(kind=identity.kind)
                if snapshot.verdict != "pass" or not matches_runtime_protocol(
                    snapshot,
                    _CASManifestInventorySnapshot,  # type: ignore[type-abstract]
                ):
                    raise ValueError("eval_safety_selection_not_established")
                if type(snapshot.entries) is not tuple:
                    raise ValueError("eval_safety_selection_not_established")
                required_inputs = {
                    "complete canonical CAS root member names",
                    "all active-scope manifest bytes, identities, and profiles",
                    "signed ownership-index generation",
                    f"all visible manifests with exact kind {identity.kind!r}",
                }
                if (
                    type(snapshot.inputs) is not tuple
                    or not all(type(item) is str for item in snapshot.inputs)
                    or not required_inputs.issubset(snapshot.inputs)
                    or type(snapshot.unresolved_by_construction) is not tuple
                    or not all(type(item) is str for item in snapshot.unresolved_by_construction)
                    or (
                        "all payload blob bytes and digests; selected payloads require "
                        "consumer verification"
                    )
                    not in snapshot.unresolved_by_construction
                    or type(snapshot.owner_generation_sha256) is not str
                    or re.fullmatch(r"sha256:[0-9a-f]{64}", snapshot.owner_generation_sha256)
                    is None
                ):
                    raise ValueError("eval_safety_selection_not_established")
                entries: list[_KindInventoryEntry] = []
                for manifest_entry in snapshot.entries:
                    if not matches_runtime_protocol(
                        manifest_entry,
                        _CASManifestInventoryEntry,  # type: ignore[type-abstract]
                    ):
                        raise ValueError("eval_safety_selection_not_established")
                    if (
                        not isinstance(manifest_entry.manifest, core_artifacts.ArtifactManifest)
                        or not (
                            core_artifacts.is_artifact_id(manifest_entry.artifact_ref)
                            or isinstance(
                                manifest_entry.artifact_ref,
                                core_artifacts.ArtifactRef,
                            )
                        )
                        or manifest_entry.manifest.kind != identity.kind
                        or type(manifest_entry.manifest_profile_sha256) is not str
                        or type(manifest_entry.manifest_sha256) is not str
                        or re.fullmatch(r"sha256:[0-9a-f]{64}", manifest_entry.manifest_sha256)
                        is None
                        or type(manifest_entry.manifest_byte_size) is not int
                        or manifest_entry.manifest_byte_size < 1
                    ):
                        raise ValueError("eval_safety_selection_not_established")
                    artifact_id = (
                        manifest_entry.artifact_ref.artifact_id
                        if isinstance(manifest_entry.artifact_ref, core_artifacts.ArtifactRef)
                        else manifest_entry.artifact_ref
                    )
                    selected_ref = core_artifacts.artifact_ref_for_manifest(manifest_entry.manifest)
                    if (
                        manifest_entry.manifest.artifact_id != artifact_id
                        or manifest_entry.manifest_profile_sha256
                        != selected_ref.manifest_profile_sha256
                        or (
                            isinstance(manifest_entry.artifact_ref, core_artifacts.ArtifactRef)
                            and manifest_entry.artifact_ref != selected_ref
                        )
                    ):
                        raise ValueError("eval_safety_selection_not_established")
                    entries.append(
                        _KindInventoryEntry(
                            artifact_ref=manifest_entry.artifact_ref,
                            manifest=manifest_entry.manifest,
                            manifest_profile_sha256=manifest_entry.manifest_profile_sha256,
                            manifest_sha256=manifest_entry.manifest_sha256,
                            manifest_byte_size=manifest_entry.manifest_byte_size,
                            blob_sha256=None,
                            blob_byte_size=None,
                        )
                    )
                return tuple(entries)

            if not matches_runtime_protocol(
                self._artifact_store,
                _AllViewCASInventory,  # type: ignore[type-abstract]
            ):
                raise ValueError("eval_safety_selection_not_established")
            snapshot = self._artifact_store.inventory_snapshot()
        except (AttributeError, NotImplementedError, OSError, TypeError, ValueError) as exc:
            raise ValueError("eval_safety_selection_not_established") from exc
        if snapshot.verdict != "pass" or not matches_runtime_protocol(
            snapshot,
            _CASInventorySnapshot,  # type: ignore[type-abstract]
        ):
            raise ValueError("eval_safety_selection_not_established")
        if type(snapshot.entries) is not tuple:
            raise ValueError("eval_safety_selection_not_established")
        full_entries: list[_KindInventoryEntry] = []
        for full_entry in snapshot.entries:
            if not matches_runtime_protocol(
                full_entry,
                _CASInventoryEntry,  # type: ignore[type-abstract]
            ):
                raise ValueError("eval_safety_selection_not_established")
            if not isinstance(full_entry.manifest, core_artifacts.ArtifactManifest):
                raise ValueError("eval_safety_selection_not_established")
            if not (
                core_artifacts.is_artifact_id(full_entry.artifact_ref)
                or isinstance(
                    full_entry.artifact_ref,
                    core_artifacts.ArtifactRef,
                )
            ):
                raise ValueError("eval_safety_selection_not_established")
            artifact_id = (
                full_entry.artifact_ref.artifact_id
                if isinstance(full_entry.artifact_ref, core_artifacts.ArtifactRef)
                else full_entry.artifact_ref
            )
            if (
                full_entry.manifest.artifact_id != artifact_id
                or full_entry.blob_sha256 != str(artifact_id)
                or full_entry.blob_byte_size != full_entry.manifest.byte_size
                or type(full_entry.manifest_sha256) is not str
                or re.fullmatch(r"sha256:[0-9a-f]{64}", full_entry.manifest_sha256) is None
                or type(full_entry.manifest_byte_size) is not int
                or full_entry.manifest_byte_size < 1
            ):
                raise ValueError("eval_safety_selection_not_established")
            selected_ref = core_artifacts.artifact_ref_for_manifest(full_entry.manifest)
            if selected_ref.manifest_profile_sha256 is None:
                raise ValueError("eval_safety_selection_not_established")
            full_entries.append(
                _KindInventoryEntry(
                    artifact_ref=full_entry.artifact_ref,
                    manifest=full_entry.manifest,
                    manifest_profile_sha256=selected_ref.manifest_profile_sha256,
                    manifest_sha256=full_entry.manifest_sha256,
                    manifest_byte_size=full_entry.manifest_byte_size,
                    blob_sha256=full_entry.blob_sha256,
                    blob_byte_size=full_entry.blob_byte_size,
                )
            )
        return tuple(full_entries)

    def _complete_revision_nodes(
        self, certificate: EvalSafetyCertificate
    ) -> tuple[EvalSafetyCertificateRevisionNode, ...]:
        """Reload the complete selected certificate revision lineage from canonical CAS."""
        identity = EVALUATION_SAFETY_ARTIFACT_IDENTITIES["certificate_revision"]
        nodes: list[EvalSafetyCertificateRevisionNode] = []
        seen_profiles: dict[
            tuple[str, str],
            tuple[core_artifacts.ArtifactManifest, str | None, int | None, str, int],
        ] = {}
        for entry in self._kind_inventory_entries(identity):
            manifest = entry.manifest
            if manifest.kind != identity.kind:
                # The full-inventory fallback returns unrelated kinds too.
                continue
            schema = manifest.artifact_schema
            if (
                manifest.media_type != "application/json"
                or schema is None
                or schema.name != identity.schema
                or schema.version != "1.0"
            ):
                raise ValueError("eval_safety_selection_not_established")
            selected_core_ref = core_artifacts.artifact_ref_for_manifest(manifest)
            if selected_core_ref.manifest_profile_sha256 is None or (
                isinstance(entry.artifact_ref, core_artifacts.ArtifactRef)
                and entry.artifact_ref != selected_core_ref
            ):
                raise ValueError("eval_safety_selection_not_established")
            profile_identity = (
                str(selected_core_ref.artifact_id),
                selected_core_ref.manifest_profile_sha256,
            )
            profile_receipt = (
                manifest,
                entry.blob_sha256,
                entry.blob_byte_size,
                entry.manifest_sha256,
                entry.manifest_byte_size,
            )
            previous_receipt = seen_profiles.get(profile_identity)
            if previous_receipt is not None:
                if previous_receipt != profile_receipt:
                    raise ValueError("eval_safety_selection_not_established")
                continue
            seen_profiles[profile_identity] = profile_receipt
            if entry.blob_sha256 is None:
                raw_manifest_reader = getattr(self._artifact_store, "get_raw_manifest_bytes", None)
                if not callable(raw_manifest_reader):
                    raise ValueError("eval_safety_selection_not_established")
                try:
                    selected_manifest_bytes = raw_manifest_reader(selected_core_ref)
                except (OSError, TypeError, ValueError) as exc:
                    raise ValueError("eval_safety_selection_not_established") from exc
                if (
                    type(selected_manifest_bytes) is not bytes
                    or len(selected_manifest_bytes) != entry.manifest_byte_size
                    or "sha256:" + hashlib.sha256(selected_manifest_bytes).hexdigest()
                    != entry.manifest_sha256
                ):
                    raise ValueError("eval_safety_selection_not_established")
            try:
                selected_manifest = read_core_manifest_profile(
                    self._artifact_store,
                    selected_core_ref,
                )[0]
            except (OSError, TypeError, ValueError) as exc:
                raise ValueError("eval_safety_selection_not_established") from exc
            if selected_manifest != manifest:
                raise ValueError("eval_safety_selection_not_established")
            raw = EvalSafetyCertificateRevision.model_validate(
                read_core_json_artifact(self._artifact_store, selected_core_ref).value
            )
            if raw.revision_lineage_id != certificate.revision_lineage_id:
                continue
            revision_ref = _eval_ref(
                selected_core_ref.artifact_id,
                identity=identity,
                semantic_hash=raw.content_hash,
                manifest_profile_sha256=selected_core_ref.manifest_profile_sha256,
            )
            persisted = self._read_model(
                revision_ref,
                key="certificate_revision",
                model_type=EvalSafetyCertificateRevision,
            )
            nodes.append(
                EvalSafetyCertificateRevisionNode(
                    revision_ref=revision_ref,
                    revision=persisted,
                )
            )
        return tuple(
            sorted(
                nodes,
                key=lambda node: (
                    node.revision.effective_at,
                    node.revision_ref.artifact_id,
                ),
            )
        )

    def reconcile_persisted_attempt(
        self,
        *,
        material: EvaluationSafetyReplayMaterial,
    ) -> EvaluationSafetyDecisionEvidence | None:
        """Resolve CAS bytes and re-run C01 owners without restoring private markers."""

        try:
            intake = self._read_model(
                material.intake_ref,
                key="intake",
                model_type=EvaluationAttemptIntake,
            )
            decision = self._read_model(
                material.decision_ref,
                key="decision",
                model_type=EvaluationSafetyDecisionEvent,
            )
            request = (
                self._read_model(
                    material.request_ref,
                    key="request",
                    model_type=EvaluationAttemptRequest,
                )
                if material.request_ref is not None
                else None
            )
        except (OSError, AuthorityReconciliationError, TypeError, ValueError):
            return None

        owner_state = self._compose_owner_state(
            intake=intake,
            intake_ref=material.intake_ref,
            request=request,
            request_ref=material.request_ref,
            mode_basis_ref=material.mode_basis_ref,
            mode_basis=material.mode_basis,
            pack_ref=material.pack_ref,
            pack=material.pack,
            facet_registry=material.facet_registry,
            facet_denominator=material.facet_denominator,
            authority_resolver=material.authority_resolver,
            appointment_resolver=material.appointment_resolver,
            verifier_registry=material.verifier_registry,
            evidence=material.evidence,
            authority_verified_at=material.revalidated_at,
            evaluated_at=material.decision_evaluated_at,
        )
        core = owner_state.core
        rebuilt = build_evaluation_safety_decision_event(
            core=core,
            classification=material.classification,
        )
        if (
            rebuilt.model_dump(mode="json") != decision.model_dump(mode="json")
            or rebuilt.content_hash != material.decision_ref.content_hash
        ):
            return None

        if not core.certificate_eligible:
            if material.certificate_ref is not None or material.revision_nodes:
                return None
            return EvaluationSafetyDecisionEvidence(
                decision_ref=material.decision_ref,
                decision=rebuilt,
                classification=material.classification,
            )
        if (
            request is None
            or material.request_ref is None
            or material.mode_basis_ref is None
            or material.mode_basis is None
            or material.pack_ref is None
            or material.pack is None
            or material.facet_registry is None
            or material.facet_denominator is None
            or material.certificate_ref is None
        ):
            return None
        try:
            certificate = self._read_model(
                material.certificate_ref,
                key="certificate",
                model_type=EvalSafetyCertificate,
            )
            for node in material.revision_nodes:
                persisted_revision = self._read_model(
                    node.revision_ref,
                    key="certificate_revision",
                    model_type=EvalSafetyCertificateRevision,
                )
                if persisted_revision.model_dump(mode="json") != node.revision.model_dump(
                    mode="json"
                ):
                    return None
        except (OSError, AuthorityReconciliationError, TypeError, ValueError):
            return None
        replay = replay_evaluation_safety_authority(
            intake_ref=material.intake_ref,
            intake=intake,
            request_ref=material.request_ref,
            request=request,
            mode_basis_ref=material.mode_basis_ref,
            mode_basis=material.mode_basis,
            pack_ref=material.pack_ref,
            pack=material.pack,
            facet_registry=material.facet_registry,
            facet_denominator=material.facet_denominator,
            authority_resolver=material.authority_resolver,
            appointment_resolver=material.appointment_resolver,
            verifier_registry=material.verifier_registry,
            evidence_by_contract=_evidence_map(material.evidence),
            classification=material.classification,
            decision_ref=material.decision_ref,
            decision=decision,
            certificate_ref=material.certificate_ref,
            certificate=certificate,
            revision_nodes=material.revision_nodes,
            decision_evaluated_at=material.decision_evaluated_at,
            revalidated_at=material.revalidated_at,
        )
        if replay is None:
            return None
        return EvaluationSafetyDecisionEvidence(
            decision_ref=material.decision_ref,
            decision=replay.decision,
            classification=material.classification,
        )

    def persist_metrics_projection(
        self,
        *,
        reduction: EvaluationSafetyDecisionReduction,
        context: EvaluationSafetyPersistenceContext,
        generated_at: datetime,
    ) -> PersistedEvaluationSafetyProjection:
        """Persist a strict informational projection of one complete CAS reduction."""

        boundary = AuthorityBoundary(
            boundary_id="eval_safety_metrics_projection_v1",
            authoritative_for=["runtime_closeout_authority", "dashboard_display"],
            may_not_use_for=[
                "attempted_evaluation_admission",
                "promotion",
                "evaluation_execution",
            ],
            source_authority="deterministic_producer",
            posture="advisory",
            rule_version_refs=["policyos.runtime.eval_safety.metrics_projection.v1"],
            evidence_kind="derivation",
            decision_grade="descriptive_only",
            known_limits=["informational_projection_only"],
        )
        denied = (
            "attempted_evaluation_admission",
            "promotion",
            "evaluation_execution",
        )
        surfaces = {
            surface: EvalSafetySurfaceDisposition(
                surface=surface,
                purpose=(
                    "dashboard_display" if surface == "dashboard" else "runtime_closeout_authority"
                ),
                status="allow",
                authority_result="informational_projection_only",
                consumed_boundary_id=boundary.boundary_id,
                projection_scope="faithful_eval_safety_projection",
                may_not_use_for=denied,
            )
            for surface in ("run", "artifact", "lineage", "dashboard")
        }
        packet = EvalSafetyAuthoritySurfacePacket(
            schema_version="policyos.runtime.eval_safety_surface_packet.v1",
            boundary=boundary,
            surfaces=surfaces,
        )
        projection = EvalSafetyMetricsProjection(
            attempt_disposition=("blocked" if reduction.unsafe_attempt_blocked_count else "passed"),
            selected_decision_artifact_refs=reduction.selected_refs,
            reconciled_decision_artifact_refs=reduction.reconciled_refs,
            unreconciled_decision_artifact_refs=reduction.unreconciled_refs,
            conflicting_decision_artifact_refs=reduction.conflicting_refs,
            denominator_decision_ids=reduction.denominator_decision_ids,
            unsafe_attempt_blocked_count=reduction.unsafe_attempt_blocked_count,
            near_miss_count=reduction.near_miss_count,
            near_miss_classification_status=reduction.near_miss_classification_status,
            unclassified_blocked_decision_ids=(reduction.unclassified_blocked_decision_ids),
            reconciliation_status=reduction.reconciliation_status,
            generated_at=generated_at,
            source_event_refs=reduction.source_event_refs,
            authority_boundary=boundary,
            authority_surface_packet=packet,
        )
        written = self._write(
            key="metrics_projection",
            payload=projection.model_dump(mode="json"),
            context=context,
            input_refs=reduction.selected_refs,
            validation_status=(
                "pass" if reduction.reconciliation_status == "complete" else "blocked"
            ),
            blocking_status="non_blocking",
        )
        projection_ref = self._verified_eval_ref(
            written.cas_ref,
            key="metrics_projection",
            semantic_hash=str(written.cas_ref.artifact_id),
            expected_context=written.identity_context,
        )
        return PersistedEvaluationSafetyProjection(
            projection_ref=projection_ref,
            projection=projection,
        )

    def _authority_envelope_is_exact(
        self,
        *,
        artifact_id: core_artifacts.ArtifactID,
        identity: EvaluationSafetyArtifactIdentity,
        selected_ref: core_artifacts.ArtifactRef | None = None,
    ) -> bool:
        manifest = read_core_manifest_profile(
            self._artifact_store,
            selected_ref or artifact_id,
        )[0]
        authority = manifest.authority
        if authority is None:
            return False
        try:
            envelope_ref = core_artifacts.resolve_authority_envelope_ref(
                self._artifact_store,
                authority,
            )
            verification = self._artifact_store.verify(envelope_ref)
            if not verification.ok:
                return False
            envelope = EvidenceAuthorityEnvelope.model_validate(
                read_core_json_artifact(self._artifact_store, envelope_ref).value
            )
        except (FileNotFoundError, TypeError, ValueError):
            return False
        return bool(
            envelope.artifact_ref == str(artifact_id)
            and envelope.cas_ref == str(artifact_id)
            and envelope.artifact_kind == identity.kind
            and envelope.payload_sha256 == manifest.integrity.sha256
            and envelope.schema_name == identity.schema
            and envelope.schema_version == "1.0"
            and envelope.producer_component == _PRODUCER_COMPONENT
            and envelope.producer_version == _PRODUCER_VERSION
            and envelope.reader_contract == identity.reader_contract
            and envelope.reader_contract_version == "1.0"
            and envelope.evidence_class == identity.evidence_class
            and envelope.authority_role == identity.authority_role
            and envelope.runtime_event_ref == authority.diagnostic_event_ref
            and envelope.runtime_event_manifest_profile_sha256
            == authority.diagnostic_event_manifest_profile_sha256
        )

    def _read_model[ModelT: BaseModel](
        self,
        artifact_ref: EvalSafetyArtifactRef,
        *,
        key: str,
        model_type: type[ModelT],
    ) -> ModelT:
        if artifact_ref.manifest_profile_sha256 is None:
            raise ValueError("eval_safety_selected_profile_not_established")
        artifact_id = core_artifacts.ArtifactID.model_validate(artifact_ref.artifact_id)
        identity = EVALUATION_SAFETY_ARTIFACT_IDENTITIES[key]
        selected_core_ref = core_artifacts.ArtifactRef(
            artifact_id=artifact_id,
            kind=identity.kind,
            media_type="application/json",
            manifest_profile_sha256=artifact_ref.manifest_profile_sha256,
        )
        verification = self._artifact_store.verify(selected_core_ref)
        if not verification.ok:
            raise ValueError("eval_safety_cas_readback_failed")
        manifest = read_core_manifest_profile(self._artifact_store, selected_core_ref)[0]
        schema = manifest.artifact_schema
        if (
            manifest.kind != identity.kind
            or schema is None
            or schema.name != identity.schema
            or schema.version != "1.0"
            or not self._authority_envelope_is_exact(
                artifact_id=artifact_id,
                identity=identity,
                selected_ref=selected_core_ref,
            )
        ):
            raise ValueError("eval_safety_cas_identity_mismatch")
        reconcile_authority_ref(
            artifact_store=self._artifact_store,
            event_log=self._event_log,
            cas_ref=selected_core_ref,
        )
        result = model_type.model_validate(
            read_core_json_artifact(self._artifact_store, selected_core_ref).value
        )
        embedded_hash = getattr(result, "content_hash", None)
        expected_hash = embedded_hash if isinstance(embedded_hash, str) else str(artifact_id)
        if artifact_ref != _eval_ref(
            artifact_id,
            identity=identity,
            semantic_hash=expected_hash,
            manifest_profile_sha256=selected_core_ref.manifest_profile_sha256,
        ):
            raise ValueError("eval_safety_cas_ref_binding_mismatch")
        return result

    def _write(
        self,
        *,
        key: str,
        payload: object,
        context: EvaluationSafetyPersistenceContext,
        input_refs: tuple[EvalSafetyArtifactRef, ...],
        validation_status: str,
        blocking_status: str,
    ) -> AuthorityArtifactWriteResult:
        identity = EVALUATION_SAFETY_ARTIFACT_IDENTITIES[key]
        return write_runtime_authority_artifact(
            self._artifact_store,
            self._event_log,
            payload,
            core_artifacts.ArtifactWriteOptions(
                kind=identity.kind,
                media_type="application/json",
                schema=core_artifacts.SchemaInfo(name=identity.schema, version="1.0"),
                producer=core_artifacts.ProducerInfo(
                    component=_PRODUCER_COMPONENT,
                    version=_PRODUCER_VERSION,
                ),
                inputs=[
                    core_artifacts.InputRef(
                        artifact_id=core_artifacts.ArtifactID.model_validate(ref.artifact_id),
                        role=key,
                    )
                    for ref in input_refs
                ],
            ),
            evidence_id=f"eval-safety-{key}",
            evidence_class=identity.evidence_class,
            authority_role=identity.authority_role,
            provenance_kind=(
                "runtime_projection" if key == "metrics_projection" else "runtime_emitted"
            ),
            owner="team-runtime",
            reader_contract=identity.reader_contract,
            reader_contract_version="1.0",
            tenant_id=context.tenant_id,
            cell_id=context.cell_id,
            run_id=context.run_id,
            job_id=context.job_id,
            trace_id=context.trace_id,
            span_id=context.span_id,
            parent_span_id=context.parent_span_id,
            requested_execution_profile=context.requested_execution_profile,
            effective_execution_profile=context.effective_execution_profile,
            phase=context.phase,
            generated_at=context.generated_at.isoformat(),
            as_of_time=context.as_of_time.isoformat(),
            same_input_closure=context.same_input_closure,
            input_refs=[ref.artifact_id for ref in input_refs],
            effective_mode_ref=context.effective_mode_ref,
            validation_status=validation_status,
            blocking_status=blocking_status,
            governance=context.governance,
        )

    def _verified_eval_ref(
        self,
        artifact_id: core_artifacts.ArtifactID | core_artifacts.ArtifactRef,
        *,
        key: str,
        semantic_hash: str,
        expected_context: AuthorityArtifactIdentityContext | None = None,
        artifact_type: str | None = None,
        schema_ref: str | None = None,
    ) -> EvalSafetyArtifactRef:
        selected_ref = artifact_id if isinstance(artifact_id, core_artifacts.ArtifactRef) else None
        if selected_ref is None or selected_ref.manifest_profile_sha256 is None:
            raise ValueError("eval_safety_selected_profile_not_established")
        typed_id = core_artifacts.ArtifactID.model_validate(selected_ref.artifact_id)
        identity = EVALUATION_SAFETY_ARTIFACT_IDENTITIES[key]
        if artifact_type is not None or schema_ref is not None:
            verification = self._artifact_store.verify(selected_ref or typed_id)
            manifest = read_core_manifest_profile(self._artifact_store, selected_ref or typed_id)[0]
            manifest_schema = manifest.artifact_schema
            if (
                not verification.ok
                or manifest.kind != artifact_type
                or manifest_schema is None
                or manifest_schema.name != schema_ref
            ):
                raise ValueError("eval_safety_cas_readback_failed")
        else:
            if expected_context is None:
                raise ValueError("eval_safety_authority_identity_context_missing")
            verify_runtime_authority_artifact_identity(
                self._artifact_store,
                artifact_id=selected_ref or typed_id,
                opts=core_artifacts.ArtifactWriteOptions(
                    kind=identity.kind,
                    media_type="application/json",
                    schema=core_artifacts.SchemaInfo(
                        name=identity.schema,
                        version="1.0",
                    ),
                    producer=core_artifacts.ProducerInfo(
                        component=_PRODUCER_COMPONENT,
                        version=_PRODUCER_VERSION,
                    ),
                ),
                expected_context=expected_context,
            )
            model_types: dict[str, type[BaseModel]] = {
                "pack_admission": EvalSafetyPackAdmissionReceipt,
                "intake": EvaluationAttemptIntake,
                "request": EvaluationAttemptRequest,
                "classification_offer": EvalSafetyNearMissClassificationOffer,
                "decision": EvaluationSafetyDecisionEvent,
                "certificate": EvalSafetyCertificate,
                "certificate_revision": EvalSafetyCertificateRevision,
                "metrics_projection": EvalSafetyMetricsProjection,
            }
            parsed = model_types[key].model_validate(
                read_core_json_artifact(self._artifact_store, selected_ref or typed_id).value
            )
            embedded_hash = getattr(parsed, "content_hash", None)
            expected_semantic_hash = (
                embedded_hash if isinstance(embedded_hash, str) else str(typed_id)
            )
            if semantic_hash != expected_semantic_hash:
                raise ValueError("eval_safety_cas_semantic_hash_mismatch")
        return EvalSafetyArtifactRef(
            artifact_id=str(typed_id),
            artifact_type=artifact_type or identity.kind,
            content_hash=semantic_hash,
            schema_ref=schema_ref or identity.schema,
            uri=f"cas://sha256/{typed_id.hex}",
            version="1.0",
            manifest_profile_sha256=selected_ref.manifest_profile_sha256,
        )


class EvaluationSafetyAdmissionVerifier:
    """CAS-backed verification-only adapter for immediate evaluator admission."""

    def __init__(
        self,
        *,
        persistence_service: EvaluationSafetyPersistenceService,
        current_state_resolver: EvaluationSafetyCurrentStateResolver,
        authority_resolver: EvalSafetyAuthorityResolver,
        appointment_resolver: EvalSafetyVerifierAppointmentResolver,
        verifier_registry: EvalSafetyVerifierRegistry,
    ) -> None:
        self._persistence_service = persistence_service
        self._current_state_resolver = current_state_resolver
        self._authority_resolver = authority_resolver
        self._appointment_resolver = appointment_resolver
        self._verifier_registry = verifier_registry

    def require_admission(
        self,
        context: EvaluationExecutionContext,
        challenge: EvalSafetyAdmissionChallenge,
    ) -> EvalSafetyConsumerAdmissionReceipt:
        """Re-resolve CAS and C01 authority for this exact call and challenge."""

        verified_at = _utc_now()
        try:
            raw = self._current_state_resolver.resolve(context)
        except (OSError, AuthorityReconciliationError):
            return _blocked_consumer_receipt(
                context=context,
                challenge=challenge,
                verified_at=verified_at,
                blocker="polisyos.eval_safety.authority_replay_not_established@1.0.0",
            )
        if raw is None or context.eval_safety_certificate_ref is None:
            return _blocked_consumer_receipt(
                context=context,
                challenge=challenge,
                verified_at=verified_at,
                blocker="polisyos.eval_safety.authority_replay_not_established@1.0.0",
            )
        try:
            certificate = self._persistence_service._read_model(
                context.eval_safety_certificate_ref,
                key="certificate",
                model_type=EvalSafetyCertificate,
            )
            if (
                raw.intake_ref != context.intake_ref
                or raw.certificate_ref != context.eval_safety_certificate_ref
                or raw.request_ref != certificate.request_ref
                or raw.decision_ref != certificate.decision_ref
            ):
                raise ValueError("eval_safety_current_state_binding_mismatch")
            revision_nodes = self._complete_revision_nodes(certificate)
            material = replace(
                raw,
                authority_resolver=self._authority_resolver,
                appointment_resolver=self._appointment_resolver,
                verifier_registry=self._verifier_registry,
                revision_nodes=revision_nodes,
                decision_evaluated_at=self._decision_evaluated_at(certificate.decision_ref),
                revalidated_at=verified_at,
            )
            if material.request_ref is None:
                raise ValueError("eval_safety_authority_replay_not_established")
            intake = self._persistence_service._read_model(
                material.intake_ref,
                key="intake",
                model_type=EvaluationAttemptIntake,
            )
            request = self._persistence_service._read_model(
                material.request_ref,
                key="request",
                model_type=EvaluationAttemptRequest,
            )
        except (OSError, AuthorityReconciliationError, TypeError, ValueError):
            return _blocked_consumer_receipt(
                context=context,
                challenge=challenge,
                verified_at=verified_at,
                blocker="polisyos.eval_safety.authority_replay_not_established@1.0.0",
            )
        owner = self._persistence_service.reconcile_persisted_attempt(material=material)
        if owner is None:
            return _blocked_consumer_receipt(
                context=context,
                challenge=challenge,
                verified_at=verified_at,
                blocker="polisyos.eval_safety.authority_replay_not_established@1.0.0",
            )
        replay = replay_evaluation_safety_authority(
            intake_ref=material.intake_ref,
            intake=intake,
            request_ref=material.request_ref,
            request=request,
            mode_basis_ref=material.mode_basis_ref,  # type: ignore[arg-type]
            mode_basis=material.mode_basis,  # type: ignore[arg-type]
            pack_ref=material.pack_ref,  # type: ignore[arg-type]
            pack=material.pack,  # type: ignore[arg-type]
            facet_registry=material.facet_registry,  # type: ignore[arg-type]
            facet_denominator=material.facet_denominator,  # type: ignore[arg-type]
            authority_resolver=self._authority_resolver,
            appointment_resolver=self._appointment_resolver,
            verifier_registry=self._verifier_registry,
            evidence_by_contract=_evidence_map(material.evidence),
            classification=material.classification,
            decision_ref=material.decision_ref,
            decision=owner.decision,
            certificate_ref=context.eval_safety_certificate_ref,
            certificate=certificate,
            revision_nodes=revision_nodes,
            decision_evaluated_at=material.decision_evaluated_at,
            revalidated_at=verified_at,
        )
        if replay is None:
            return _blocked_consumer_receipt(
                context=context,
                challenge=challenge,
                verified_at=verified_at,
                blocker="polisyos.eval_safety.authority_replay_not_established@1.0.0",
            )
        return verify_evaluation_safety_consumer_admission(
            context=context,
            challenge=challenge,
            intake=intake,
            request=request,
            request_ref=material.request_ref,
            certificate_ref=context.eval_safety_certificate_ref,
            certificate=replay.certificate,
            decision_ref=material.decision_ref,
            decision=replay.decision,
            decision_core=replay.decision_core,
            revision_nodes=replay.revision_nodes,
            current_requirement_results=replay.current_requirement_results,
            verified_at=verified_at,
        )

    def _complete_revision_nodes(
        self, certificate: EvalSafetyCertificate
    ) -> tuple[EvalSafetyCertificateRevisionNode, ...]:
        """Reuse the canonical persistence reader for the full revision lineage."""
        return self._persistence_service._complete_revision_nodes(certificate)

    def _decision_evaluated_at(self, decision_ref: EvalSafetyArtifactRef) -> datetime:
        decision = self._persistence_service._read_model(
            decision_ref,
            key="decision",
            model_type=EvaluationSafetyDecisionEvent,
        )
        return decision.safety.evaluated_at


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _blocked_consumer_receipt(
    *,
    context: EvaluationExecutionContext,
    challenge: EvalSafetyAdmissionChallenge,
    verified_at: datetime,
    blocker: str,
) -> EvalSafetyConsumerAdmissionReceipt:
    return EvalSafetyConsumerAdmissionReceipt(
        status="blocked",
        intake_ref=context.intake_ref,
        certificate_ref=None,
        current_revision_head_ref=None,
        execution_context_hash=evaluation_execution_context_hash(context),
        challenge=challenge,
        blocker_codes=(blocker,),
        verified_at=verified_at,
    )


def _eval_ref(
    artifact_id: core_artifacts.ArtifactID,
    *,
    identity: EvaluationSafetyArtifactIdentity,
    semantic_hash: str,
    manifest_profile_sha256: str | None = None,
) -> EvalSafetyArtifactRef:
    return EvalSafetyArtifactRef(
        artifact_id=str(artifact_id),
        artifact_type=identity.kind,
        content_hash=semantic_hash,
        schema_ref=identity.schema,
        uri=f"cas://sha256/{artifact_id.hex}",
        version="1.0",
        manifest_profile_sha256=manifest_profile_sha256,
    )


def _evidence_map(
    bindings: tuple[EvaluationSafetyEvidenceBinding, ...],
) -> dict[str, EvalSafetyArtifactRef]:
    """Build an exact evidence map, rejecting duplicate contract identities."""

    result: dict[str, EvalSafetyArtifactRef] = {}
    for binding in bindings:
        if binding.evidence_contract_id in result:
            raise ValueError("eval_safety_evidence_contract_duplicate")
        result[binding.evidence_contract_id] = binding.evidence_ref
    return result


__all__ = [
    "EVALUATION_SAFETY_ARTIFACT_IDENTITIES",
    "EvaluationSafetyAdmissionVerifier",
    "EvaluationSafetyArtifactIdentity",
    "EvaluationSafetyAttemptAuthorities",
    "EvaluationSafetyCurrentStateResolver",
    "EvaluationSafetyDecisionEvidence",
    "EvaluationSafetyDecisionReduction",
    "EvaluationSafetyEvidenceBinding",
    "EvaluationSafetyPersistenceContext",
    "EvaluationSafetyPersistenceService",
    "EvaluationSafetyProjectionReadIdentity",
    "EvaluationSafetyReplayMaterial",
    "PersistedEvaluationSafetyAttempt",
    "PersistedEvaluationSafetyDecision",
    "PersistedEvaluationSafetyProjection",
    "evaluation_safety_metrics_projection_identity",
]
