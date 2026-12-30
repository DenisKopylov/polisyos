from __future__ import annotations

import inspect
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from polisyos.core import components as core_components
from polisyos.core.artifacts import ArtifactID as CoreArtifactID
from polisyos.core.artifacts import ArtifactRef as CoreArtifactRef
from polisyos.core.artifacts import artifact_ref_for_manifest, read_core_manifest_profile
from polisyos.core.artifacts.manifest import EnvInfo, ProducerInfo, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, from_canonical_bytes
from polisyos.pdc import ArtifactRef, gy_content_hash
from polisyos.runtime.http.services.control import evaluation_safety as c02
from polisyos.runtime.http.services.control.evaluation_safety import (
    EvaluationSafetyAttemptAuthorities,
    EvaluationSafetyDecisionEvidence,
    EvaluationSafetyPersistenceContext,
    EvaluationSafetyPersistenceService,
    EvaluationSafetyReplayMaterial,
    evaluation_safety_metrics_projection_identity,
)
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.quality import evaluation_safety as es
from polisyos.runtime.quality import semantic_epoch
from polisyos.runtime.quality.authority import (
    GovernanceMetadata,
    SameInputClosure,
    authority_surface_decision,
)
from polisyos.runtime.quality.evaluation_modes import resolve_evaluation_mode
from polisyos.runtime.quality.evaluation_safety import (
    DomainEvalSafetyPack,
    EvalSafetyAllApplicability,
    EvalSafetyAppointmentResolution,
    EvalSafetyAuthorityResolution,
    EvalSafetyCertificate,
    EvalSafetyFacetApplicability,
    EvalSafetyFacetValueRequirement,
    EvalSafetyModeBasis,
    EvalSafetyModeProfile,
    EvalSafetyRequirement,
    EvaluationAttemptIntake,
    EvaluationInputProvenance,
    decide_evaluation_safety_core,
    evaluation_safety_core_bytes,
)
from polisyos.runtime.quality.event_log import RuntimeDiagnosticEventLog

_NOW = datetime(2026, 8, 28, 8, 0, tzinfo=UTC)


def _ref(value: str, kind: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=value,
        artifact_type=kind,
        content_hash=value,
        schema_ref=f"{kind}.v1",
        uri=f"cas://sha256/{value.removeprefix('sha256:')}",
        version="1.0",
    )


def _service(
    tmp_path, *, tenant_id: str = "tenant-1", cell_id: str = "cell-a"
) -> tuple[EvaluationSafetyPersistenceService, FileSystemCAS]:
    artifact_store = FileSystemCAS(tmp_path / "cas").for_tenant(tenant_id, cell_id=cell_id)
    control_store = ControlPlaneStore(
        backend="sqlite",
        sqlite_path=tmp_path / "control.sqlite3",
    )
    event_log = RuntimeDiagnosticEventLog(
        store=control_store,
        artifact_store=artifact_store,
    )
    return (
        EvaluationSafetyPersistenceService(
            artifact_store=artifact_store,
            event_log=event_log,
        ),
        artifact_store,
    )


def _unowned_service(tmp_path) -> tuple[EvaluationSafetyPersistenceService, FileSystemCAS]:
    """Build a portable CAS fixture without tenant ownership-index state."""
    artifact_store = FileSystemCAS(tmp_path / "cas")
    control_store = ControlPlaneStore(
        backend="sqlite",
        sqlite_path=tmp_path / "control.sqlite3",
    )
    event_log = RuntimeDiagnosticEventLog(
        store=control_store,
        artifact_store=artifact_store,
    )
    return (
        EvaluationSafetyPersistenceService(
            artifact_store=artifact_store,
            event_log=event_log,
        ),
        artifact_store,
    )


def _context(
    source_ref: str, *, tenant_id: str = "tenant-1", cell_id: str = "cell-a"
) -> EvaluationSafetyPersistenceContext:
    return EvaluationSafetyPersistenceContext(
        tenant_id=tenant_id,
        cell_id=cell_id,
        run_id="run-eval-safety",
        job_id="job-eval-safety",
        trace_id="trace-eval-safety",
        span_id="span-eval-safety",
        parent_span_id=None,
        requested_execution_profile="production",
        effective_execution_profile="production",
        phase="evaluation_safety",
        generated_at=_NOW,
        as_of_time=_NOW,
        same_input_closure=SameInputClosure(
            closure_id="closure-eval-safety",
            status="closed",
            run_id="run-eval-safety",
            job_id="job-eval-safety",
            tenant_id=tenant_id,
            cell_id=cell_id,
            evidence_input_refs=(source_ref,),
            closure_sha256="1" * 64,
        ),
        effective_mode_ref="sha256:" + "2" * 64,
        governance=GovernanceMetadata(
            classification="internal",
            authority_boundary="runtime",
            pii="none",
            retention_policy="runtime-quality-90d",
            review_status="runtime_verified",
            override_policy="no_override",
            approval_policy="runtime_owner_required",
        ),
    )


@dataclass(frozen=True)
class _PassingFixture:
    service: EvaluationSafetyPersistenceService
    artifact_store: FileSystemCAS
    source_ref: CoreArtifactRef
    intake: EvaluationAttemptIntake
    authorities: EvaluationSafetyAttemptAuthorities
    persisted: object
    replay_material: EvaluationSafetyReplayMaterial
    execution_context: es.EvaluationExecutionContext
    authority_resolver: object
    appointment_resolver: object
    verifier_registry: object
    cause_bindings: dict[tuple[str, str], dict[str, object]]
    evaluated_at: datetime


def _core_ref(value: str, kind: str) -> CoreArtifactRef:
    return CoreArtifactRef(
        artifact_id=CoreArtifactID.model_validate(value),
        kind=kind,
        media_type="application/json",
    )


def _passing_fixture(
    tmp_path,
    *,
    unowned: bool = False,
    evaluated_at: datetime | None = None,
    design_problem_ref: str | None = None,
    causal_observations: dict[str, Any] | None = None,
    evaluator_owner_id: core_components.ComponentId | None = None,
    tenant_id: str = "tenant-1",
    cell_id: str = "cell-a",
) -> _PassingFixture:
    service, artifact_store = (
        _unowned_service(tmp_path)
        if unowned
        else _service(tmp_path, tenant_id=tenant_id, cell_id=cell_id)
    )
    evaluated_at = evaluated_at or (datetime.now(UTC) - timedelta(minutes=1))
    design_problem_ref = design_problem_ref or ("sha256:" + "0" * 64)
    if causal_observations is None:
        source = artifact_store.put_json(
            {"input": "real-world"},
            opts=PutOptions(kind="test.eval-input", media_type="application/json"),
        )
    else:
        source = artifact_store.put_json(
            causal_observations,
            opts=PutOptions(
                kind="ir.observational_data",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.ir.ObservationalData", version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
    source_ref = _ref(str(source.artifact_id), source.kind)
    registry = semantic_epoch.build_facet_registry(
        (
            semantic_epoch.SemanticFacetRegistration(
                facet_id="novel_domain.platform_type@1.0.0",
                source_binding_ref="sha256:" + "3" * 64,
            ),
        )
    )
    query = semantic_epoch.EpochResolutionQuery(
        scope_identity=semantic_epoch.build_epoch_scope_identity(
            schema_profile="novel-domain",
            identity_bytes=b"novel-domain-scope",
        ),
        authority_purpose="attempted_evaluation_safety",
        valid_effect_coordinate_evidence_ref=_core_ref(
            "sha256:" + "a" * 64, "test.effect-coordinate"
        ),
        valid_effect_coordinate_ref="sha256:" + "a" * 64,
        visibility_knowledge_cutoff_evidence_ref=_core_ref(
            "sha256:" + "b" * 64, "test.knowledge-cutoff"
        ),
        visibility_knowledge_cutoff_ref="sha256:" + "b" * 64,
        purpose_admission_cutoff_evidence_ref=_core_ref(
            "sha256:" + "c" * 64, "test.admission-cutoff"
        ),
        purpose_admission_cutoff_ref="sha256:" + "c" * 64,
        requested_query_context_ref="sha256:" + "d" * 64,
    )
    facet_value = semantic_epoch.SemanticFacetValue(
        facet_id="novel_domain.platform_type@1.0.0",
        source_record_ref=_core_ref("sha256:" + "3" * 64, "test.source"),
        source_record_content_hash="sha256:" + "3" * 64,
        semantic_value_hash="sha256:" + "4" * 64,
        annotation_hash="sha256:" + "5" * 64,
        status="resolved",
        failure_code=None,
    )
    denominator_payload = {
        "query_semantics": {
            "scope_identity_ref": query.scope_identity.scope_identity_ref,
            "authority_purpose": query.authority_purpose,
            "valid_effect_coordinate_ref": query.valid_effect_coordinate_ref,
            "visibility_knowledge_cutoff_ref": query.visibility_knowledge_cutoff_ref,
            "purpose_admission_cutoff_ref": query.purpose_admission_cutoff_ref,
            "requested_query_context_ref": query.requested_query_context_ref,
        },
        "registry_content_hash": registry.registry_content_hash,
        "values": [
            {
                "facet_id": facet_value.facet_id,
                "semantic_value_hash": facet_value.semantic_value_hash,
                "status": facet_value.status,
                "failure_code": facet_value.failure_code,
            }
        ],
    }
    denominator = semantic_epoch.SemanticFacetDenominatorReceipt(
        query=query,
        facet_registry_content_hash=registry.registry_content_hash,
        values=(facet_value,),
        denominator_hash=semantic_epoch._model_hash(  # noqa: SLF001
            semantic_epoch._FACET_DENOMINATOR_PREFIX,  # noqa: SLF001
            denominator_payload,
        ),
        status="resolved",
        failure_codes=(),
        predicate_class="independently_reconciled",
    )
    registry_ref = _ref(
        "sha256:" + "1" * 64,
        "test.facet-registry",
    ).model_copy(update={"content_hash": registry.registry_content_hash})
    denominator_ref = _ref(
        "sha256:" + "2" * 64,
        "test.facet-denominator",
    ).model_copy(update={"content_hash": denominator.denominator_hash})
    basis_requirement = EvalSafetyRequirement(
        requirement_id="polisyos.eval_safety.universal_floor@1.0.0",
        evidence_contract_id="polisyos.eval_safety.universal_evidence@1.0.0",
        authority_purpose="attempted_evaluation_safety",
        applicability_scope=EvalSafetyAllApplicability(),
        warning_expires_after=None,
    )
    pack_requirement = EvalSafetyRequirement(
        requirement_id="novel_domain.platform_guard@1.0.0",
        evidence_contract_id="novel_domain.platform_evidence@1.0.0",
        authority_purpose="attempted_evaluation_safety",
        applicability_scope=EvalSafetyFacetApplicability(
            semantic_facet_registry_ref=registry_ref,
            semantic_facet_denominator_receipt_ref=denominator_ref,
            all_of=(
                EvalSafetyFacetValueRequirement(
                    facet_id=facet_value.facet_id,
                    source_binding_ref=_ref("sha256:" + "3" * 64, "test.source"),
                    expected_semantic_value_hash=facet_value.semantic_value_hash,
                ),
            ),
        ),
        warning_expires_after=None,
    )
    producer_ref = _ref("sha256:" + "b" * 64, "test.basis-producer")
    verifier_ref = _ref("sha256:" + "c" * 64, "test.basis-verifier")
    basis = EvalSafetyModeBasis.build(
        schema_version="polisyos.eval_safety.mode_basis.v1",
        rule_version="novel_domain.eval_safety@1.0.0",
        profiles=(EvalSafetyModeProfile(mode="field_pilot", all_of=(basis_requirement,)),),
        producer_authority_ref=producer_ref,
        verifier_receipt_ref=verifier_ref,
        valid_from=evaluated_at - timedelta(days=1),
        valid_until=evaluated_at + timedelta(days=1),
    )
    basis_ref = _ref("sha256:" + "f" * 64, "test.mode-basis").model_copy(
        update={"content_hash": basis.content_hash}
    )
    appointment_refs = (
        _ref("sha256:" + "6" * 64, "test.appointment"),
        _ref("sha256:" + "7" * 64, "test.appointment"),
    )
    pack = DomainEvalSafetyPack.build(
        schema_version="polisyos.eval_safety.domain_pack.v1",
        rule_version=basis.rule_version,
        pack_component_id=core_components.ComponentId("novel_domain.safety_pack@1.0.0"),
        source_pack_ref=_ref("sha256:" + "8" * 64, "test.domain-pack-source"),
        mode_basis_ref=basis_ref,
        semantic_facet_registry_ref=registry_ref,
        semantic_facet_denominator_receipt_ref=denominator_ref,
        verifier_appointment_refs=appointment_refs,
        profiles=(EvalSafetyModeProfile(mode="field_pilot", all_of=(pack_requirement,)),),
        valid_from=evaluated_at - timedelta(days=1),
        valid_until=evaluated_at + timedelta(days=1),
    )
    pack_ref = _ref("sha256:" + "9" * 64, "test.domain-pack").model_copy(
        update={"content_hash": pack.content_hash}
    )
    appointments = (
        es.EvalSafetyVerifierAppointment(
            appointment_id="polisyos.eval_safety.universal_appointment@1.0.0",
            evidence_contract_id=basis_requirement.evidence_contract_id,
            verifier_component_id=core_components.ComponentId(
                "polisyos.eval_safety.universal_verifier@1.0.0"
            ),
            component_discovery_manifest_ref=_ref("sha256:" + "a" * 64, "test.component-manifest"),
            appointing_authority_ref=_ref("sha256:" + "b" * 64, "test.appointing-authority"),
            appointment_verification_receipt_ref=_ref(
                "sha256:" + "c" * 64, "test.appointment-verification"
            ),
            valid_from=evaluated_at - timedelta(days=1),
            valid_until=evaluated_at + timedelta(days=1),
        ),
        es.EvalSafetyVerifierAppointment(
            appointment_id="novel_domain.platform_appointment@1.0.0",
            evidence_contract_id=pack_requirement.evidence_contract_id,
            verifier_component_id=core_components.ComponentId(
                "novel_domain.independent_verifier@1.0.0"
            ),
            component_discovery_manifest_ref=_ref("sha256:" + "d" * 64, "test.component-manifest"),
            appointing_authority_ref=_ref("sha256:" + "e" * 64, "test.appointing-authority"),
            appointment_verification_receipt_ref=_ref(
                "sha256:" + "f" * 64, "test.appointment-verification"
            ),
            valid_from=evaluated_at - timedelta(days=1),
            valid_until=evaluated_at + timedelta(days=1),
        ),
    )
    cause_bindings: dict[tuple[str, str], dict[str, object]] = {}

    class AuthorityResolver:
        def resolve(self, artifact_ref: ArtifactRef) -> es.EvalSafetyAuthorityResolution:
            if artifact_ref in (producer_ref, verifier_ref):
                producer = artifact_ref == producer_ref
                return es.EvalSafetyAuthorityResolution(
                    status="verified",
                    artifact_ref=artifact_ref,
                    blocker_codes=(),
                    predicate_provenance=("independently_reconciled",),
                    resolved_at=evaluated_at,
                    attestation_role=(
                        "producer_statement" if producer else "independent_verification"
                    ),
                    subject_refs=(basis_ref,),
                    subject_schema_version=basis.schema_version,
                    subject_rule_version=basis.rule_version,
                    subject_purpose="attempted_evaluation_mode_basis",
                    subject_effective_at=basis.valid_from,
                    subject_valid_until=basis.valid_until,
                    attesting_component_id=core_components.ComponentId(
                        "polisyos.eval_safety.basis_producer@1.0.0"
                        if producer
                        else "polisyos.eval_safety.basis_verifier@1.0.0"
                    ),
                )
            binding = cause_bindings.get((artifact_ref.artifact_id, artifact_ref.content_hash))
            if binding is None:
                for artifact_id in artifact_store.iter_artifact_ids():
                    manifest = artifact_store.get_manifest(artifact_id)
                    if (
                        manifest.kind
                        != c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES["certificate"].kind
                    ):
                        continue
                    selected_certificate_ref = artifact_ref_for_manifest(manifest)
                    if selected_certificate_ref.manifest_profile_sha256 is None:
                        raise AssertionError("fixture certificate selected profile is missing")
                    certificate = es.EvalSafetyCertificate.model_validate(
                        from_canonical_bytes(artifact_store.get_bytes(selected_certificate_ref))
                    )
                    binding = {
                        "subject_refs": (
                            _ref(str(artifact_id), "placeholder").model_copy(
                                update={
                                    "artifact_type": c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES[
                                        "certificate"
                                    ].kind,
                                    "schema_ref": c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES[
                                        "certificate"
                                    ].schema,
                                    "content_hash": certificate.content_hash,
                                    "manifest_profile_sha256": (
                                        selected_certificate_ref.manifest_profile_sha256
                                    ),
                                }
                            ),
                        ),
                        "subject_purpose": "certificate_revision_issue",
                        "subject_effective_at": evaluated_at,
                    }
                    break
            if binding is None:
                return es.EvalSafetyAuthorityResolution(
                    status="blocked",
                    artifact_ref=artifact_ref,
                    blocker_codes=("polisyos.eval_safety.revision_cause_unresolved@1.0.0",),
                    predicate_provenance=(),
                    resolved_at=evaluated_at,
                )
            return es.EvalSafetyAuthorityResolution(
                status="verified",
                artifact_ref=artifact_ref,
                blocker_codes=(),
                predicate_provenance=("independently_reconciled",),
                resolved_at=evaluated_at - timedelta(minutes=1),
                attestation_role="independent_verification",
                subject_refs=binding["subject_refs"],
                subject_schema_version="polisyos.eval_safety.certificate_revision.v1",
                subject_rule_version=None,
                subject_purpose=binding["subject_purpose"],
                subject_effective_at=binding["subject_effective_at"],
                subject_valid_until=None,
                attesting_component_id=core_components.ComponentId(
                    "polisyos.eval_safety.revision_cause_verifier@1.0.0"
                ),
            )

    class AppointmentResolver:
        def resolve(self, ref: ArtifactRef) -> es.EvalSafetyAppointmentResolution:
            appointment = next(
                (
                    row
                    for candidate_ref, row in zip(appointment_refs, appointments, strict=True)
                    if candidate_ref == ref
                ),
                None,
            )
            return es.EvalSafetyAppointmentResolution(
                status="verified" if appointment is not None else "blocked",
                appointment_ref=ref,
                appointment=appointment,
                blocker_codes=(
                    ()
                    if appointment is not None
                    else ("polisyos.eval_safety.verifier_unappointed@1.0.0",)
                ),
                predicate_provenance=("independently_reconciled",),
                verified_at=evaluated_at,
            )

    class Verifier:
        def __init__(self, appointment: es.EvalSafetyVerifierAppointment) -> None:
            self.component_id = appointment.verifier_component_id

        def verify(
            self,
            *,
            requirement: EvalSafetyRequirement,
            request: es.EvaluationAttemptRequest,
            request_ref: ArtifactRef,
            evidence_ref: ArtifactRef,
            appointment: es.EvalSafetyVerifierAppointment,
            evaluated_at: datetime,
        ) -> es.EvalSafetyRequirementResult:
            return es.EvalSafetyRequirementResult.build(
                requirement_id=requirement.requirement_id,
                evidence_contract_id=requirement.evidence_contract_id,
                request_ref=request_ref,
                candidate_ref=request.candidate_ref,
                world_model_record_ref=request.world_model_record_ref,
                evaluation_mode=request.evaluation_mode,
                target_population_scope_ref=request.target_population_scope_ref,
                rule_version=request.rule_version,
                intended_start_at=request.intended_start_at,
                evidence_ref=evidence_ref,
                evidence_producer_component_id=core_components.ComponentId(
                    "novel_domain.sensor@1.0.0"
                ),
                verifier_component_id=appointment.verifier_component_id,
                verification_receipt_ref=_ref("sha256:" + "0" * 64, "test.verification-receipt"),
                status="passed",
                blocker_codes=(),
                predicate_provenance=("independently_reconciled",),
                evaluated_at=evaluated_at,
                valid_until=evaluated_at + timedelta(hours=1),
            )

    class Registry:
        def resolve(self, evidence_contract_id: str) -> Verifier | None:
            appointment = next(
                (row for row in appointments if row.evidence_contract_id == evidence_contract_id),
                None,
            )
            return Verifier(appointment) if appointment is not None else None

    authority_resolver = AuthorityResolver()
    appointment_resolver = AppointmentResolver()
    verifier_registry = Registry()
    evidence_refs = (
        _ref("sha256:" + "1" * 64, "test.evidence"),
        _ref("sha256:" + "2" * 64, "test.evidence"),
    )
    intake = EvaluationAttemptIntake(
        attempt_id="attempt-c02-passing",
        evaluator_owner_id=evaluator_owner_id
        or core_components.ComponentId("polisyos.runtime.quality.foundry_value_port@1.0.0"),
        design_problem_ref=design_problem_ref,
        candidate_ref=_ref("sha256:" + "6" * 64, "test.candidate"),
        world_model_record_ref=_ref("sha256:" + "7" * 64, "test.wmr"),
        requested_mode_token="field_pilot",  # noqa: S106
        mode_resolution=resolve_evaluation_mode("field_pilot"),
        domain_hint="novel-domain",
        domain_pack_ref=pack_ref,
        target_population_scope_ref=_ref("sha256:" + "8" * 64, "test.population"),
        evaluation_input_refs=(source_ref,),
        evaluation_input_provenance=(
            EvaluationInputProvenance(
                input_ref=source_ref,
                input_class="real_world",
                predicate_provenance="independently_reconciled",
            ),
        ),
        evidence_refs=evidence_refs,
        requested_at=evaluated_at,
        intended_start_at=evaluated_at,
        requested_rule_version=basis.rule_version,
        external_executor_identity_ref=None,
    )
    authorities = EvaluationSafetyAttemptAuthorities(
        mode_basis_ref=basis_ref,
        mode_basis=basis,
        pack_ref=pack_ref,
        pack=pack,
        semantic_facet_denominator_receipt_ref=denominator_ref,
        facet_registry=registry,
        facet_denominator=denominator,
        authority_resolver=authority_resolver,
        appointment_resolver=appointment_resolver,
        verifier_registry=verifier_registry,
        evidence=(
            c02.EvaluationSafetyEvidenceBinding(
                evidence_contract_id=basis_requirement.evidence_contract_id,
                evidence_ref=evidence_refs[0],
            ),
            c02.EvaluationSafetyEvidenceBinding(
                evidence_contract_id=pack_requirement.evidence_contract_id,
                evidence_ref=evidence_refs[1],
            ),
        ),
        classification_offer=None,
        classification=None,
        certificate_issue_cause_ref=_ref("sha256:" + "5" * 64, "test.revision-cause"),
    )
    persisted = service.compose_and_persist_attempt(
        intake=intake,
        authorities=authorities,
        context=_context(source_ref.artifact_id, tenant_id=tenant_id, cell_id=cell_id),
        evaluated_at=evaluated_at,
    )
    assert persisted.certificate_ref is not None
    assert persisted.request_ref is not None
    assert len(persisted.revision_nodes) == 1
    material = EvaluationSafetyReplayMaterial(
        intake_ref=persisted.intake_ref,
        request_ref=persisted.request_ref,
        mode_basis_ref=basis_ref,
        mode_basis=basis,
        pack_ref=pack_ref,
        pack=pack,
        facet_registry=registry,
        facet_denominator=denominator,
        authority_resolver=authority_resolver,
        appointment_resolver=appointment_resolver,
        verifier_registry=verifier_registry,
        evidence=authorities.evidence,
        classification=None,
        decision_ref=persisted.decision_ref,
        certificate_ref=persisted.certificate_ref,
        revision_nodes=persisted.revision_nodes,
        decision_evaluated_at=evaluated_at,
        revalidated_at=datetime.now(UTC),
    )
    head_ref = persisted.revision_nodes[0].revision_ref
    execution_context = es.EvaluationExecutionContext(
        intake_ref=persisted.intake_ref,
        evaluator_owner_id=intake.evaluator_owner_id,
        design_problem_ref=intake.design_problem_ref,
        evaluation_mode="field_pilot",
        candidate_ref=intake.candidate_ref,
        world_model_record_ref=intake.world_model_record_ref,
        target_population_scope_ref=intake.target_population_scope_ref,
        rule_version=basis.rule_version,
        intended_start_at=intake.intended_start_at,
        evaluation_input_refs=intake.evaluation_input_refs,
        evaluation_input_provenance=intake.evaluation_input_provenance,
        eval_safety_certificate_ref=persisted.certificate_ref,
        eval_safety_revision_head_ref=head_ref,
    )
    return _PassingFixture(
        service=service,
        artifact_store=artifact_store,
        source_ref=source,
        intake=intake,
        authorities=authorities,
        persisted=persisted,
        replay_material=material,
        execution_context=execution_context,
        authority_resolver=authority_resolver,
        appointment_resolver=appointment_resolver,
        verifier_registry=verifier_registry,
        cause_bindings=cause_bindings,
        evaluated_at=evaluated_at,
    )


def _publish_eval_safety_source_attempt(
    *,
    store: FileSystemCAS,
    control_store: ControlPlaneStore,
    core_runs_root: Path,
    run_id: str,
    compiled_ref: CoreArtifactRef,
) -> CoreArtifactRef:
    """Persist one selected compiled fixture with its actual fenced Core attempt."""
    from polisyos.core import registry, run
    from polisyos.runtime.http.services.adapters.core_run import (
        derive_control_job_core_run_id,
        derive_core_run_dir,
    )
    from polisyos.runtime.http.services.control.job_attempt_publication import (
        ControlJobAttemptPublicationMixin,
    )

    tenant_id, cell_id = "tenant-1", "cell-a"
    payload_ref = store.put_json(
        {"tenant_id": tenant_id, "cell_id": cell_id, "run_id": run_id},
        PutOptions(
            kind="runtime.control_job_payload.natural_language_run",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.runtime.ControlJobPayload", version="1.0"),
        ),
    )
    job = control_store.create_job(
        job_id=f"job-{run_id}",
        kind="natural_language_run",
        run_id=run_id,
        pipeline_id=None,
        requested_execution_profile=None,
        effective_execution_profile="dev",
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=str(payload_ref.artifact_id),
        submitted_by=None,
    )
    worker_id = "eval-safety-source-fixture"
    leased = control_store.lease_next_job(worker_id=worker_id, lease_seconds=60)
    assert leased is not None and leased.job_id == job.job_id
    with control_store.job_execution_fence(
        job_id=job.job_id, worker_id=worker_id, attempt=leased.attempt
    ):
        core_run_id = derive_control_job_core_run_id(
            job_id=job.job_id, control_run_id=run_id, attempt=leased.attempt
        )
        context = run.RunContext.start(
            store,
            registry.build_default_registry_bundle(store).bundle_ref,
            producer=ProducerInfo(component="tests.eval_safety_source", version="1.0.0"),
            run_dir=derive_core_run_dir(core_runs_root, core_run_id),
            run_id=core_run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        context.update_manifest(control_job_id=job.job_id, execution_profile="dev")
        context.add_output(compiled_ref)
        manifest_ref = context.finalize(status="ok")
        control_store.complete_job(
            job_id=job.job_id,
            run_id=run_id,
            progress={
                "state": "completed",
                "phase": "natural_language_run",
                "run_id": run_id,
                **ControlJobAttemptPublicationMixin._core_run_progress_fields(
                    job=leased, core_run_id=core_run_id, manifest_ref=manifest_ref
                ),
                "compiled_recursive_generation_cycle_ref": str(compiled_ref.artifact_id),
                "compiled_recursive_generation_cycle_artifact_ref": compiled_ref.model_dump(
                    mode="json"
                ),
            },
        )
    return payload_ref


def test_persisted_eval_safety_source_blocks_terminal_n6_before_n9_receipt_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real N9 negative receipt is replayable only from an eligible N6 terminal."""
    _exercise_persisted_eval_safety_source(tmp_path, monkeypatch, canonical_receipt=True)


def test_persisted_eval_safety_source_checks_n6_before_parsing_receipt_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the eligible persisted N6 attempt reaches the parser for an invalid payload."""
    _exercise_persisted_eval_safety_source(tmp_path, monkeypatch, canonical_receipt=False)


def _exercise_persisted_eval_safety_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    canonical_receipt: bool,
) -> None:
    import asyncio
    import sys
    from uuid import uuid4

    from polisyos.core.artifacts import ArtifactWriteOptions
    from polisyos.core.artifacts.manifest import SchemaInfo
    from polisyos.core.canon import CanonSpec
    from polisyos.pdc import (
        WORLD_MODEL_RECORD_ARTIFACT_KIND,
        WORLD_MODEL_RECORD_SCHEMA_NAME,
        WORLD_MODEL_RECORD_SCHEMA_VERSION,
        WorldModelRecord,
        gy_artifact_self_identity_projection,
        gy_content_hash,
        world_model_record_content_hash,
    )
    from polisyos.runtime.http.services.control.generation_cycle import (
        COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION,
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality import confidence_ledger as confidence_ledger_module
    from polisyos.runtime.quality import promotion_sequence as n9
    from polisyos.runtime.quality.design_axes.coupling_composition import (
        derive_recursive_design_graph,
    )
    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleController,
        GenerationCycleRun,
        PendingN8ValuePort,
        PromotionPortObservation,
        ValueGateReceipt,
        eligible_n9_source_for_run,
        generation_cycle_terminal_state,
    )
    from polisyos.runtime.quality.open_world_risk import PromotionRuntime
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveCycleBudget,
        RecursiveGenerationCycleController,
        RecursiveGenerationCycleRun,
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        REPO_ROOT,
        _budget,
        _CounterexampleAwareGenerator,
        _CurrentValidGrounding,
        _positive_epoch_admitted_batch,
        _problem,
    )
    from tests.unit.runtime.quality.test_value_gate import _receipt, _world_record

    fixture = _passing_fixture(tmp_path / "eval-safety")
    persistence, store = fixture.service, fixture.artifact_store
    problem = _problem(f"r11_eval_safety_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )

    class _StopController(GenerationCycleController):
        def decide_next_action(self, **kwargs: Any) -> Any:
            decision = super().decide_next_action(**kwargs)
            return decision.model_copy(
                update={"next_action": "stop", "reason": "ordinary_scheduler_stop"}
            )

    class _BlockedController(GenerationCycleController):
        def decide_next_action(self, **kwargs: Any) -> Any:
            decision = super().decide_next_action(**kwargs)
            return decision.model_copy(
                update={"next_action": "blocked", "reason": "explicit_voi_block"}
            )

    def _run_recursive(
        controller_type: type[GenerationCycleController],
    ) -> RecursiveGenerationCycleRun:
        recursive_controller = RecursiveGenerationCycleController.for_contract_testing(
            repo_root=REPO_ROOT,
            artifact_store=store,
            cycle_controller_factory=lambda _node_ref, _problem: controller_type(
                generation_port=_CounterexampleAwareGenerator(),
                grounding_port=_CurrentValidGrounding(),
                value_port=PendingN8ValuePort(),
                repo_root=REPO_ROOT,
                artifact_store=store,
                authority_scope="contract_testing",
            ),
        )
        return asyncio.run(
            recursive_controller.run(
                graph,
                problems_by_node={root_ref: problem},
                budget_state=_budget(),
                recursive_budget=RecursiveCycleBudget(
                    max_depth=0,
                    max_nodes=1,
                    min_cycles_per_leaf=1,
                    max_cycles_per_leaf=1,
                ),
                execution_intents_by_node={root_ref: "candidate_only"},
            )
        )

    stopped_recursive = _run_recursive(_StopController)
    blocked_recursive = _run_recursive(_BlockedController)
    stopped_n6 = stopped_recursive.leaf_nodes[0].cycle_run
    blocked_n6 = blocked_recursive.leaf_nodes[0].cycle_run
    assert stopped_n6 is not None
    assert blocked_n6 is not None
    assert stopped_n6.terminal_status == "completed"
    assert stopped_n6.cycles[-1].voi_decision.next_action == "stop"
    assert blocked_n6.terminal_status == "blocked"
    assert blocked_n6.blocked_reason == "explicit_voi_block"
    assert blocked_n6.cycles[-1].voi_decision.next_action == "blocked"
    assert blocked_n6.cycles[-1].voi_decision.reason == "explicit_voi_block"
    assert blocked_n6.cycles[-1].refinement_decision.decision == "block_candidate"
    assert blocked_n6.cycles[-1].search_iteration.status == "blocked_no_retry"
    assert blocked_n6.promotion_port.status == "not_promoted"
    assert blocked_n6.promotion_port.reason == (
        "generation_cycle_blocked_before_n9:explicit_voi_block"
    )
    assert blocked_n6.promotion_port.receipts == ()
    from polisyos.runtime.quality.generation_cycle import GenerationCycleError

    completed_with_blocked_voi = blocked_n6.model_copy(
        update={
            "terminal_status": "completed",
            "blocked_reason": None,
        }
    )
    with pytest.raises(
        GenerationCycleError,
        match=("generation_cycle_run_invalid_before_n9: voi_blocked_action_run_terminal_mismatch"),
    ):
        eligible_n9_source_for_run(completed_with_blocked_voi)
    missing_terminal_status_payload = stopped_n6.model_dump(mode="json")
    missing_terminal_status_payload.pop("terminal_status")
    missing_terminal_status_run = GenerationCycleRun.model_validate(missing_terminal_status_payload)
    with pytest.raises(
        GenerationCycleError,
        match="generation_cycle_terminal_status_not_supplied",
    ):
        eligible_n9_source_for_run(missing_terminal_status_run)
    stop_candidate = stopped_n6.candidate_summaries[0]
    candidate = blocked_n6.candidate_summaries[0]
    assert (stop_candidate.candidate_id, stop_candidate.content_hash) == (
        candidate.candidate_id,
        candidate.content_hash,
    )

    def _compiled_base(
        recursive_run: RecursiveGenerationCycleRun,
    ) -> CompiledRecursiveGenerationCycleRun:
        compiled_payload = {
            "schema_version": COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION,
            "design_problem_ref": problem_ref,
            "design_problem": problem.model_dump(mode="json"),
            "cycle_substrate_context_ref": None,
            "recursive_run": recursive_run.model_dump(mode="json", exclude={"leaf_nodes"}),
        }
        return CompiledRecursiveGenerationCycleRun.model_validate(
            {
                **compiled_payload,
                "content_hash": gy_content_hash(compiled_payload),
            }
        )

    stopped_base_compiled = _compiled_base(stopped_recursive)
    blocked_base_compiled = _compiled_base(blocked_recursive)
    assert stopped_base_compiled.recursive_run.root_node_ref == (
        blocked_base_compiled.recursive_run.root_node_ref
    )

    world_record = _world_record()
    world_hash = world_record.content_hash
    world_artifact = store.put_json(
        world_record.model_dump(mode="json"),
        opts=ArtifactWriteOptions(
            kind=WORLD_MODEL_RECORD_ARTIFACT_KIND,
            media_type="application/json",
            schema=SchemaInfo(
                name=WORLD_MODEL_RECORD_SCHEMA_NAME,
                version=WORLD_MODEL_RECORD_SCHEMA_VERSION,
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    reopened_world = WorldModelRecord.model_validate(
        from_canonical_bytes(store.get_bytes(world_artifact.artifact_id))
    )
    assert reopened_world == world_record
    assert world_model_record_content_hash(reopened_world) == world_hash
    world_ref = ArtifactRef(
        artifact_id=str(world_artifact.artifact_id),
        artifact_type=WORLD_MODEL_RECORD_ARTIFACT_KIND,
        content_hash=world_hash,
        schema_ref=WORLD_MODEL_RECORD_SCHEMA_VERSION,
        uri=(f"cas://sha256/{str(world_artifact.artifact_id).removeprefix('sha256:')}"),
        version="1.0",
    )
    assert world_ref.artifact_id == str(world_artifact.artifact_id)
    assert world_ref.content_hash == reopened_world.content_hash == world_hash
    assert (
        WorldModelRecord.model_validate(
            from_canonical_bytes(store.get_bytes(world_ref.artifact_id))
        )
        == reopened_world
    )
    promotion_runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "n9-cas"))
    if canonical_receipt:
        value_fixture = _receipt(world_record)
        value = ValueGateReceipt(
            schema_version=value_fixture.schema_version,
            candidate_id=candidate.candidate_id,
            evaluation_mode=fixture.intake.mode_resolution.canonical_mode,
            selected_method_fqn=value_fixture.selected_method_fqn,
            method_selection_trace=value_fixture.method_selection_trace,
            identification_status=value_fixture.identification_status,
            value_outer_set=value_fixture.value_outer_set,
            transport_receipt=value_fixture.transport_receipt,
            calibration_receipt=value_fixture.calibration_receipt,
            world_model_record_id=value_fixture.world_model_record_id,
            world_model_record_content_hash=value_fixture.world_model_record_content_hash,
            value_ref=value_fixture.value_ref,
            wall_time_ms=value_fixture.wall_time_ms,
            wmr_cache_status=value_fixture.wmr_cache_status,
            k_world_ref_before=value_fixture.k_world_ref_before,
            k_world_ref_after=value_fixture.k_world_ref_after,
        )
        assert all(predicate.satisfied for predicate in value.decisive_consistency_predicates())
        admitted = _positive_epoch_admitted_batch(
            runtime=promotion_runtime,
            problem=problem,
            summaries=(candidate,),
        )
        monkeypatch.setattr(n9, "_legacy_policy_promotion_callers", lambda _root: ())
        n9_port = n9.CanonicalN9PromotionPort(
            promotion_runtime=promotion_runtime,
            repo_root=REPO_ROOT,
            context_provider=lambda _summary, _problem: {"value_receipt": value},
        )
        deployment_identity = confidence_ledger_module.capture_loaded_deployment_identity()
        assert deployment_identity.status == "established", {
            "status": deployment_identity.status,
            "reason_code": deployment_identity.reason_code,
            "first_capture_failure": confidence_ledger_module._IMPORT_TIME_DEPLOYMENT_IDENTITY_FAILURE,
            "owner_root": str(confidence_ledger_module._IMPORT_TIME_OWNER_ROOT),
            "module_file": confidence_ledger_module.__file__,
            "module_loader": type(confidence_ledger_module.__loader__).__name__,
            "host_capture_deferred": confidence_ledger_module._IMPORT_TIME_HOST_CAPTURE_DEFERRED,
            "python_version": sys.version_info,
        }
        assert deployment_identity.deployment_identity is not None
        production_observation = n9_port(
            admitted_batch=admitted,
            problem=problem,
            deployment_identity=deployment_identity.deployment_identity,
        )
        assert production_observation.status == "not_promoted"
        assert production_observation.certified_candidate_ids == ()
        if production_observation.receipts:
            # Keep the genuine authority path live for a checkout whose N6 issuer
            # has actually been appointed. The local checkout is currently unappointed.
            n9_observation = production_observation
            genuine_receipt = n9.CanonicalPromotionReceipt.model_validate(
                n9_observation.receipts[0]
            )
            assert genuine_receipt.confidence_ledger_projection.authority_provenance == (
                "canonical_repo"
            )
            assert genuine_receipt.owner_projection.candidate_summary == candidate
            assert genuine_receipt.owner_projection.value_receipt == value
            assert (
                n9.validate_canonical_promotion_receipt(
                    genuine_receipt,
                    candidate_summary=candidate,
                    design_problem=problem,
                    value_receipt=value,
                    open_world_resolver=n9_port.open_world_resolver,
                    epoch_validity_resolver=n9_port.epoch_validity_resolver,
                    promotion_evidence_resolver=n9_port.promotion_evidence_resolver,
                    repo_root=REPO_ROOT,
                )
                == ()
            )
        else:
            assert production_observation.reason == (
                "confidence_ledger_refused:n6_census_issuer_not_appointed"
            )
            from tests.unit.runtime.quality.test_promotion_sequence import (
                _replay_admitted_batch_for_verification,
            )

            n9_observation, verification_session, genuine_receipts = (
                _replay_admitted_batch_for_verification(
                    n9_port,
                    admitted_batch=admitted,
                    problem=problem,
                )
            )
            assert n9_observation.reason == "verification_n9_sequence_non_consumer"
            assert n9_observation.certified_candidate_ids == ()
            assert len(genuine_receipts) == 1
            genuine_receipt = genuine_receipts[0]
            assert genuine_receipt.owner_projection.candidate_summary == candidate
            assert genuine_receipt.owner_projection.value_receipt == value
            assert genuine_receipt.promoted is False
            assert genuine_receipt.consumer_promotable is False
            assert genuine_receipt.non_promotable_reason == "verification_only_replay"
            assert genuine_receipt.confidence_ledger_projection.authority_provenance == (
                "verification"
            )
            assert (
                n9._validate_canonical_promotion_receipt_for_verification(
                    genuine_receipt,
                    repo_root=REPO_ROOT,
                    confidence_ledger_session=verification_session,
                    candidate_summary=candidate,
                    design_problem=problem,
                    value_receipt=value,
                    open_world_resolver=n9_port.open_world_resolver,
                    epoch_validity_resolver=n9_port.epoch_validity_resolver,
                    promotion_evidence_resolver=n9_port.promotion_evidence_resolver,
                )
                == ()
            )
            assert n9.validate_canonical_promotion_receipt(
                genuine_receipt,
                candidate_summary=candidate,
                design_problem=problem,
                value_receipt=value,
                open_world_resolver=n9_port.open_world_resolver,
                epoch_validity_resolver=n9_port.epoch_validity_resolver,
                promotion_evidence_resolver=n9_port.promotion_evidence_resolver,
                repo_root=REPO_ROOT,
            ) == ({"code": "confidence_ledger_authority_provenance_invalid"},)
    else:
        # The completed control must reach the real parser and refuse this payload.
        n9_observation = PromotionPortObservation(
            status="not_promoted",
            reason="fixture receipt parser control",
            receipts=({"candidate_id": candidate.candidate_id, "fixture_only": True},),
        )

    source_node = stopped_base_compiled.recursive_run.leaf_nodes[0]
    blocked_source_node = blocked_base_compiled.recursive_run.leaf_nodes[0]
    assert source_node.node_ref == stopped_base_compiled.recursive_run.root_node_ref
    assert blocked_source_node.node_ref == blocked_base_compiled.recursive_run.root_node_ref
    assert source_node.node_ref == blocked_source_node.node_ref
    assert len(stopped_base_compiled.recursive_run.nodes) == 1
    assert len(blocked_base_compiled.recursive_run.nodes) == 1

    def compiled_wire(
        base_compiled: CompiledRecursiveGenerationCycleRun,
        n6_source: GenerationCycleRun,
        *,
        attach_receipt: bool,
    ) -> dict[str, Any]:
        n6_run = n6_source
        if attach_receipt:
            n6_run = n6_source.model_copy(update={"promotion_port": n9_observation})
            original = n6_source.model_dump(mode="json")
            assert {
                key
                for key, value in n6_run.model_dump(mode="json").items()
                if original.get(key) != value
            } == {"promotion_port"}
        nodes = tuple(
            row.model_copy(
                update={
                    "cycle_run": n6_run,
                    "terminal": generation_cycle_terminal_state(n6_run),
                }
            )
            if row.node_ref == base_compiled.recursive_run.root_node_ref
            else row
            for row in base_compiled.recursive_run.nodes
        )
        root_node = next(
            row for row in nodes if row.node_ref == base_compiled.recursive_run.root_node_ref
        )
        recursive = base_compiled.recursive_run.model_copy(
            update={"nodes": nodes, "terminal": root_node.terminal}
        )
        recursive_projection = gy_artifact_self_identity_projection(recursive)
        recursive_projection.pop("leaf_nodes", None)
        recursive = recursive.model_copy(
            update={"content_hash": gy_content_hash(recursive_projection)}
        )
        draft = base_compiled.model_copy(update={"recursive_run": recursive})
        compiled_projection = gy_artifact_self_identity_projection(draft)
        compiled_projection["recursive_run"].pop("leaf_nodes", None)
        # The receiver validates the stored wire, including deliberately
        # inconsistent terminal/receipt inputs with otherwise matching hashes.
        return {
            **draft.model_dump(mode="json"),
            "content_hash": gy_content_hash(compiled_projection),
        }

    source_store = ControlPlaneStore(
        backend="sqlite", sqlite_path=tmp_path / "promotion-sources.sqlite3"
    )
    core_runs_root = tmp_path / "core-runs"
    parsed_receipts: list[object] = []
    original_model_validate = n9.CanonicalPromotionReceipt.model_validate.__func__

    def record_receipt_parse(cls, receipt_payload):
        parsed_receipts.append(receipt_payload)
        return original_model_validate(cls, receipt_payload)

    monkeypatch.setattr(
        n9.CanonicalPromotionReceipt,
        "model_validate",
        classmethod(record_receipt_parse),
    )

    def source_intake() -> EvaluationAttemptIntake:
        return fixture.intake.model_copy(
            update={
                "design_problem_ref": problem_ref,
                "candidate_ref": fixture.intake.candidate_ref.model_copy(
                    update={
                        "artifact_id": candidate.candidate_id,
                        "content_hash": candidate.content_hash,
                    }
                ),
                "world_model_record_ref": world_ref,
            }
        )

    def resolve(
        source_key: str,
        base_compiled: CompiledRecursiveGenerationCycleRun,
        n6_source: GenerationCycleRun,
        *,
        attach_receipt: bool = False,
        omit_terminal_status: bool = False,
    ):
        compiled_payload = compiled_wire(base_compiled, n6_source, attach_receipt=attach_receipt)
        if omit_terminal_status:
            persisted_root = next(
                row
                for row in compiled_payload["recursive_run"]["nodes"]
                if row["node_ref"] == compiled_payload["recursive_run"]["root_node_ref"]
            )
            persisted_cycle = persisted_root["cycle_run"]
            assert persisted_cycle is not None
            persisted_cycle.pop("terminal_status")
            reopened_cycle = GenerationCycleRun.model_validate(persisted_cycle)
            assert reopened_cycle.terminal_status == "completed"
            assert "terminal_status" not in reopened_cycle.model_fields_set
        emitted = store.put_json(
            compiled_payload,
            opts=ArtifactWriteOptions(
                kind="runtime.compiled_recursive_generation_cycle",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.runtime.CompiledRecursiveGenerationCycleRun",
                    version="1.0",
                ),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        run_id = f"persisted-source-{source_key}"
        payload_ref = _publish_eval_safety_source_attempt(
            store=store,
            control_store=source_store,
            core_runs_root=core_runs_root,
            run_id=run_id,
            compiled_ref=emitted,
        )
        selected_sources = c02.EvaluationSafetyPromotionSourceContext(
            slot=c02.EvaluationSafetyPromotionSourceSlot(source_run_ids=(run_id,)),
            control_store=source_store,
            core_runs_root=core_runs_root,
            promotion_runtime=promotion_runtime,
            promotion_evidence_resolver=n9.N9PromotionEvidenceBridgeRepository(
                store=promotion_runtime.store
            ),
        )
        context = _context(str(payload_ref.artifact_id))
        resolution = persistence._resolve_promotion_source(
            sources=selected_sources,
            intake=source_intake(),
            context=context,
        )
        assert f"cas_bytes:{emitted.artifact_id}" in resolution[1]
        return emitted, selected_sources, context, resolution

    # The ordinary scheduler stop reaches the parser for the same payload the
    # blocked source carries.
    stop_ref, stop_sources, stop_context, (stop_source, _, _, stop_reasons) = resolve(
        "stopped", stopped_base_compiled, stopped_n6, attach_receipt=True
    )
    persisted_stop_compiled = from_canonical_bytes(store.get_bytes(stop_ref))
    persisted_stop_leaf = next(
        row
        for row in persisted_stop_compiled["recursive_run"]["nodes"]
        if row["node_ref"] == source_node.node_ref
    )
    persisted_stop_cycle = persisted_stop_leaf["cycle_run"]
    assert persisted_stop_cycle["promotion_port"]["status"] == "not_promoted"
    assert persisted_stop_cycle["promotion_port"] == n9_observation.model_dump(mode="json")

    if canonical_receipt:
        if genuine_receipt.confidence_ledger_projection.authority_provenance == "canonical_repo":
            assert parsed_receipts == [n9_observation.receipts[0]]
            assert stop_reasons == []
            assert stop_source is not None, "a nonblocked scheduler stop was over-refused"
            # Keep the production-positive source and persisted-event assertions when
            # an N6 census issuer is actually appointed in the checkout.
            parsed_receipts.clear()
            consumed = persistence.compose_and_persist_attempt(
                intake=source_intake(),
                authorities=fixture.authorities,
                context=stop_context,
                evaluated_at=fixture.evaluated_at,
                promotion_sources=stop_sources,
            )
            assert consumed.promotion_source_resolution_ref is not None
            source_resolution = c02.EvaluationSafetyPromotionSourceResolution.model_validate(
                from_canonical_bytes(store.get_bytes(consumed.promotion_source_resolution_ref))
            )
            assert source_resolution.classification == "verified"
            assert source_resolution.refusal_reasons == ()
            assert source_resolution.selected_compiled_ref == str(stop_ref.artifact_id)
            assert consumed.owner_evidence.classification is not None
            assert consumed.owner_evidence.classification.promotion_safe_facet is False
            assert consumed.decision.promotion_safe_facet is False
            assert consumed.decision.near_miss is False
            persisted_decision = es.EvaluationSafetyDecisionEvent.model_validate(
                from_canonical_bytes(store.get_bytes(consumed.decision_ref.artifact_id))
            )
            assert persisted_decision == consumed.decision
            assert persisted_decision.promotion_safe_facet is False
            assert persisted_decision.near_miss is False
            assert any(
                isinstance(payload, dict) and payload.get("candidate_id") == candidate.candidate_id
                for payload in parsed_receipts
            )
        else:
            # An authentic verification replay is readable only after N6 eligibility
            # is checked, then cannot be admitted as production evidence.
            assert stop_source is None
            assert stop_reasons == [
                "promotion_source_unresolved:persisted-source-stopped:ValueError",
                "promotion_source_blocked_generation_cycle_cannot_supply_n9_receipt",
            ]
            assert parsed_receipts == []
    else:
        assert parsed_receipts == [n9_observation.receipts[0]]
        assert stop_source is None
        # The N6 owner wraps schema failures before the persisted source can be promoted.
        assert stop_reasons == [
            "promotion_source_unresolved:persisted-source-stopped:GenerationCycleError",
            "generation_cycle_n9_promotion_receipt_invalid: generation_cycle_n9_promotion_receipt_invalid",
        ]

    parsed_receipts.clear()
    blocked_ref, _, _, (blocked_source, _, _, blocked_reasons) = resolve(
        "blocked", blocked_base_compiled, blocked_n6
    )
    assert parsed_receipts == [], "blocked N6 reached the persisted N9 receipt parser"
    assert blocked_source is None
    assert "promotion_source_blocked_generation_cycle_cannot_supply_n9_receipt" in blocked_reasons
    stored_blocked = CompiledRecursiveGenerationCycleRun.model_validate(
        from_canonical_bytes(store.get_bytes(blocked_ref))
    )
    assert stored_blocked.recursive_run.leaf_nodes[0].cycle_run == blocked_n6

    tainted_ref, _, _, (tainted_source, _, _, tainted_reasons) = resolve(
        "blocked-with-receipt", blocked_base_compiled, blocked_n6, attach_receipt=True
    )
    persisted_blocked_compiled = from_canonical_bytes(store.get_bytes(tainted_ref))
    persisted_blocked_leaf = next(
        row
        for row in persisted_blocked_compiled["recursive_run"]["nodes"]
        if row["node_ref"] == source_node.node_ref
    )
    persisted_blocked_cycle = persisted_blocked_leaf["cycle_run"]
    expected_blocked_cycle = {
        **blocked_n6.model_dump(mode="json"),
        "promotion_port": n9_observation.model_dump(mode="json"),
    }
    assert persisted_blocked_cycle == expected_blocked_cycle
    assert persisted_blocked_cycle["terminal_status"] == "blocked"
    assert persisted_blocked_cycle["blocked_reason"] == "explicit_voi_block"
    assert persisted_blocked_cycle["promotion_port"]["receipts"] == list(n9_observation.receipts)
    assert parsed_receipts == [], "blocked N6 with a receipt reached the N9 parser"
    assert tainted_source is None
    assert any(
        "blocked_generation_cycle_n9_admission_mismatch" in reason for reason in tainted_reasons
    )

    parsed_receipts.clear()
    _, _, _, (completed_blocked_source, _, _, completed_blocked_reasons) = resolve(
        "status-mismatch", blocked_base_compiled, completed_with_blocked_voi
    )
    assert completed_blocked_source is None
    assert parsed_receipts == [], "semantically blocked N6 reached the persisted N9 receipt parser"
    assert any(
        "voi_blocked_action_run_terminal_mismatch" in reason for reason in completed_blocked_reasons
    )

    # The isolated N6 model can default terminal_status to "completed". The
    # persisted recursive reader must still reject the changed wire projection.
    parsed_receipts.clear()
    absent_status_ref, _, _, (absent_status_source, _, _, absent_status_reasons) = resolve(
        "missing-status",
        stopped_base_compiled,
        stopped_n6,
        attach_receipt=True,
        omit_terminal_status=True,
    )
    absent_status_artifact = from_canonical_bytes(store.get_bytes(absent_status_ref))
    absent_status_leaf = next(
        row
        for row in absent_status_artifact["recursive_run"]["nodes"]
        if row["node_ref"] == source_node.node_ref
    )
    assert "terminal_status" not in absent_status_leaf["cycle_run"]
    assert absent_status_source is None
    assert parsed_receipts == [], "status-defaulted N6 reached the persisted N9 receipt parser"
    assert any(
        "recursive_leaf_generation_cycle_history_invalid:"
        "generation_cycle_historical_projection_mismatch" in reason
        for reason in absent_status_reasons
    )


def _verified_classification(
    fixture: _PassingFixture,
    core: es.EvaluationSafetyDecisionCore,
    monkeypatch: pytest.MonkeyPatch,
    *,
    promotion_safe: bool,
) -> tuple[
    es.EvalSafetyNearMissClassificationOffer,
    ArtifactRef,
    es.VerifiedNearMissClassification,
]:
    from polisyos.runtime.quality import promotion_sequence
    from polisyos.runtime.quality.generation_cycle import (
        eligible_n9_source_for_run,
    )
    from tests.unit.runtime.quality.test_evaluation_safety import (
        _ordinary_completed_n6_for_near_miss,
    )

    n6_run = _ordinary_completed_n6_for_near_miss()
    candidate_summary = n6_run.candidate_summaries[0]
    candidate_id = candidate_summary.candidate_id
    candidate_hash = candidate_summary.content_hash

    def named_ref(value: str, kind: str, semantic_hash: str) -> ArtifactRef:
        return ArtifactRef(
            artifact_id=value,
            artifact_type=kind,
            content_hash=semantic_hash,
            schema_ref=f"{kind}.v1",
            uri=f"cas://{value}",
            version="1.0",
        )

    projection_hash = "sha256:" + "1" * 64
    value_hash = "sha256:" + "3" * 64
    world_hash = "sha256:" + "4" * 64
    from polisyos.core import artifacts as core_artifacts
    from polisyos.core.contracts import c4_profile

    def core_ref(label, record):
        profile = c4_profile(record)
        return core_artifacts.ArtifactRef(
            artifact_id=core_artifacts.ArtifactID("sha256:" + label * 64),
            kind=profile.kind,
            media_type=profile.media_type,
        )

    open_core_ref = core_ref("5", "open_world_risk_vector")
    epoch_core_ref = core_ref("6", "epoch_validity_gate_receipt")
    open_ref = es.near_miss_resolver_basis_reference(open_core_ref, record="open_world_risk_vector")
    epoch_ref = es.near_miss_resolver_basis_reference(
        epoch_core_ref, record="epoch_validity_gate_receipt"
    )
    design_binding = SimpleNamespace(model_dump=lambda **_values: {"design": "bound"})
    owner_projection = SimpleNamespace(
        open_world_gate=SimpleNamespace(vector_artifact_ref=open_core_ref),
        epoch_validity_projection=SimpleNamespace(gate_receipt_ref=epoch_core_ref),
        design_problem_binding=design_binding,
        projection_hash=projection_hash,
    )
    receipt = SimpleNamespace(
        candidate_id=candidate_id,
        owner_projection=owner_projection,
        schema_version="polisyos.promotion.canonical.v1",
        confidence_ledger_projection=SimpleNamespace(authority_provenance="canonical_repo"),
        confidence_ledger_semantic_projection=SimpleNamespace(
            authority_provenance="canonical_repo"
        ),
        model_dump=lambda **_values: {"receipt": "canonical"},
    )
    monkeypatch.setattr(
        promotion_sequence,
        "CanonicalPromotionReceipt",
        SimpleNamespace(model_validate=lambda _payload: receipt),
    )
    monkeypatch.setattr(
        promotion_sequence,
        "validate_canonical_promotion_receipt",
        lambda *_args, **_kwargs: (),
    )
    monkeypatch.setattr(
        promotion_sequence,
        "promotion_receipt_allows_decision_front",
        lambda *_args, **_kwargs: promotion_safe,
    )
    promotion_receipt_ref = named_ref(
        "sha256:" + "7" * 64,
        "test.promotion-receipt",
        gy_content_hash(receipt.model_dump()),
    )
    canonical_input_ref = named_ref("sha256:" + "8" * 64, "test.promotion-input", projection_hash)
    design_ref = named_ref(
        "sha256:" + "9" * 64,
        "test.design-binding",
        gy_content_hash(design_binding.model_dump()),
    )
    value_ref = named_ref("sha256:" + "a" * 64, "test.value", value_hash)
    candidate_ref = named_ref(candidate_id, "test.candidate", candidate_hash)
    world_ref = named_ref("wmr-classified", "test.wmr", world_hash)
    validation_ref = named_ref("sha256:" + "b" * 64, "test.validation", projection_hash)
    offer_values = {
        "promotion_receipt_ref": promotion_receipt_ref,
        "canonical_promotion_input_ref": canonical_input_ref,
        "design_problem_binding_ref": design_ref,
        "value_receipt_ref": value_ref,
        "candidate_ref": candidate_ref,
        "world_model_record_ref": world_ref,
        "promotion_rule_version": receipt.schema_version,
        "open_world_resolver_basis_ref": open_ref,
        "epoch_resolver_basis_ref": epoch_ref,
        "safety_semantic_hash": core.safety_semantic_hash,
        "offered_at": core.evaluated_at,
    }
    offer = es.EvalSafetyNearMissClassificationOffer(
        **offer_values,
        content_hash=es._content_hash(offer_values),  # noqa: SLF001
    )
    context = _context(fixture.intake.evaluation_input_refs[0].artifact_id)
    offer_write = fixture.service._write(  # noqa: SLF001
        key="classification_offer",
        payload=offer.model_dump(mode="json"),
        context=context,
        input_refs=(),
        validation_status="pass",
        blocking_status="non_blocking",
    )
    offer_ref = fixture.service._verified_eval_ref(  # noqa: SLF001
        offer_write.cas_ref,
        key="classification_offer",
        semantic_hash=offer.content_hash,
        expected_context=offer_write.identity_context,
    )
    n6_run_with_n9_receipt = n6_run.model_copy(
        update={
            "promotion_port": n6_run.promotion_port.model_copy(
                update={"receipts": ({"receipt": "canonical"},)}
            )
        }
    )
    n9_source = eligible_n9_source_for_run(n6_run_with_n9_receipt)
    assert n9_source is not None
    classification = es.verify_near_miss_classification(
        offer=offer,
        offer_ref=offer_ref,
        validation_basis_ref=validation_ref,
        canonical_promotion_input_ref=canonical_input_ref,
        design_problem_binding_ref=design_ref,
        value_receipt_ref=value_ref,
        candidate_ref=candidate_ref,
        world_model_record_ref=world_ref,
        promotion_rule_version=receipt.schema_version,
        current_open_world_resolver_basis_ref=open_ref,
        current_epoch_resolver_basis_ref=epoch_ref,
        n9_source=n9_source,
        candidate_summary=candidate_summary,
        design_problem=SimpleNamespace(),
        value_receipt=SimpleNamespace(
            value_ref=value_hash,
            world_model_record_content_hash=world_hash,
            evaluation_mode=core.evaluation_mode,
        ),
        open_world_resolver=SimpleNamespace(),
        epoch_validity_resolver=SimpleNamespace(),
        core=core,
    )
    assert classification is not None
    return offer, offer_ref, classification


def _blocked_core(
    artifact_store: FileSystemCAS,
    *,
    input_value: str = "real-world",
    attempt_id: str = "attempt-c02-promotion",
):
    source = artifact_store.put_json(
        {"input": input_value},
        opts=PutOptions(kind="test.eval-input", media_type="application/json"),
    )
    source_ref = _ref(str(source.artifact_id), "test.eval-input")
    candidate_ref = _ref("sha256:" + "3" * 64, "test.candidate")
    world_ref = _ref("sha256:" + "4" * 64, "test.world-model")
    population_ref = _ref("sha256:" + "5" * 64, "test.population")
    pack_ref = _ref("sha256:" + "6" * 64, "test.pack")
    intake_ref = _ref(str(source.artifact_id), "test.intake")
    intake = EvaluationAttemptIntake(
        attempt_id=attempt_id,
        evaluator_owner_id=ProducerInfo(
            component="polisyos.runtime.test.evaluator@1.0.0",
            version="1.0.0",
        ).component,
        design_problem_ref="sha256:" + "0" * 64,
        candidate_ref=candidate_ref,
        world_model_record_ref=world_ref,
        requested_mode_token="field_pilot",  # noqa: S106 - evaluation mode, not a secret.
        mode_resolution=resolve_evaluation_mode("field_pilot"),
        domain_hint="never-seen-domain",
        domain_pack_ref=pack_ref,
        target_population_scope_ref=population_ref,
        evaluation_input_refs=(source_ref,),
        evaluation_input_provenance=(
            EvaluationInputProvenance(
                input_ref=source_ref,
                input_class="real_world",
                predicate_provenance="independently_reconciled",
            ),
        ),
        evidence_refs=(),
        requested_at=_NOW,
        intended_start_at=_NOW,
        requested_rule_version="eval-safety-rule-v1",
        external_executor_identity_ref=None,
    )
    core = decide_evaluation_safety_core(
        intake=intake,
        intake_ref=intake_ref,
        request=None,
        request_ref=None,
        admitted_pack=None,
        mode_basis=None,
        requirement_results=(),
        evaluated_at=_NOW,
    )
    return core, source_ref


def _persisted_reduction(tmp_path, classification: object):
    service, artifact_store = _service(tmp_path)
    core, source_ref = _blocked_core(artifact_store)
    persisted = service.persist_decision(
        core=core,
        classification=classification,  # type: ignore[arg-type]
        context=_context(source_ref.artifact_id),
    )
    evidence = EvaluationSafetyDecisionEvidence(
        decision_ref=persisted.decision_ref,
        decision=persisted.decision,
        classification=None,
    )
    return core, persisted, service.reduce_decisions(evidence=(evidence,))


def test_cas_backed_admission_verifier_is_fresh_and_current(tmp_path) -> None:
    fixture = _passing_fixture(tmp_path)

    class ActionCapableResolver:
        def __init__(self, delegate: object) -> None:
            self.delegate = delegate
            self.action_calls = 0

        def resolve(self, value: object) -> object:
            return self.delegate.resolve(value)

        def execute(self) -> None:
            self.action_calls += 1

        def schedule(self) -> None:
            self.action_calls += 1

        def dispatch(self) -> None:
            self.action_calls += 1

        def transport(self) -> None:
            self.action_calls += 1

    authority_spy = ActionCapableResolver(fixture.authority_resolver)
    appointment_spy = ActionCapableResolver(fixture.appointment_resolver)
    registry_spy = ActionCapableResolver(fixture.verifier_registry)

    class CurrentStateResolver:
        def __init__(self, material: EvaluationSafetyReplayMaterial) -> None:
            self.material = material
            self.calls = 0

        def resolve(self, context: es.EvaluationExecutionContext) -> EvaluationSafetyReplayMaterial:
            del context
            self.calls += 1
            return self.material

    resolver = CurrentStateResolver(fixture.replay_material)
    verifier_type = c02.EvaluationSafetyAdmissionVerifier
    verifier = verifier_type(
        persistence_service=fixture.service,
        current_state_resolver=resolver,
        authority_resolver=authority_spy,
        appointment_resolver=appointment_spy,
        verifier_registry=registry_spy,
    )
    context = fixture.execution_context
    first_challenge = es.EvalSafetyAdmissionChallenge.fresh(
        consumer_component_id=context.evaluator_owner_id
    )
    first = verifier.require_admission(context, first_challenge)
    assert es.evaluation_safety_consumer_admission_is_verified(first, context, first_challenge)

    changed_context = context.model_copy(
        update={"candidate_ref": _ref("sha256:" + "e" * 64, "test.candidate")}
    )
    second_challenge = es.EvalSafetyAdmissionChallenge.fresh(
        consumer_component_id=context.evaluator_owner_id
    )
    assert not es.evaluation_safety_consumer_admission_is_verified(
        first, changed_context, first_challenge
    )
    assert not es.evaluation_safety_consumer_admission_is_verified(first, context, second_challenge)
    second = verifier.require_admission(context, second_challenge)
    assert es.evaluation_safety_consumer_admission_is_verified(second, context, second_challenge)
    assert second is not first and resolver.calls == 2

    stale_context = context.model_copy(
        update={
            "eval_safety_revision_head_ref": _ref("sha256:" + "f" * 64, "test.certificate-revision")
        }
    )
    stale = verifier.require_admission(
        stale_context,
        es.EvalSafetyAdmissionChallenge.fresh(
            consumer_component_id=stale_context.evaluator_owner_id
        ),
    )
    assert stale.status == "blocked"
    assert resolver.calls == 3
    assert es.verifier_port_is_verification_only(verifier_type)
    assert (
        authority_spy.action_calls,
        appointment_spy.action_calls,
        registry_spy.action_calls,
    ) == (0, 0, 0)

    issue_node = fixture.persisted.revision_nodes[0]
    assert fixture.persisted.certificate_ref is not None
    fork_rows = []
    for char in ("a", "b"):
        cause_ref = _ref("sha256:" + char * 64, "test.revision-cause")
        effective_at = fixture.evaluated_at + timedelta(seconds=10)
        fixture.cause_bindings[(cause_ref.artifact_id, cause_ref.content_hash)] = {
            "subject_refs": (
                issue_node.revision_ref,
                fixture.persisted.certificate_ref,
            ),
            "subject_purpose": "certificate_revision_supersede",
            "subject_effective_at": effective_at,
        }
        fork_rows.append(
            es.EvalSafetyCertificateRevision.transition(
                revision_lineage_id=issue_node.revision.revision_lineage_id,
                predecessor_ref=issue_node.revision_ref,
                action="supersede",
                certificate_ref=fixture.persisted.certificate_ref,
                verified_cause_ref=cause_ref,
                cause_resolver=fixture.authority_resolver,
                effective_at=effective_at,
            )
        )
    fixture.service.persist_revision_chain(
        revisions=(issue_node.revision, *fork_rows),
        cause_resolver=fixture.authority_resolver,
        context=_context(fixture.intake.evaluation_input_refs[0].artifact_id),
    )
    forked = verifier.require_admission(
        context,
        es.EvalSafetyAdmissionChallenge.fresh(consumer_component_id=context.evaluator_owner_id),
    )
    assert forked.status == "blocked"

    class MissingStateResolver:
        action_calls = 0

        def resolve(
            self, context: es.EvaluationExecutionContext
        ) -> EvaluationSafetyReplayMaterial | None:
            del context
            return None

        def execute(self) -> None:
            self.action_calls += 1

    missing_state = MissingStateResolver()
    blocked_verifier = verifier_type(
        persistence_service=fixture.service,
        current_state_resolver=missing_state,
        authority_resolver=authority_spy,
        appointment_resolver=appointment_spy,
        verifier_registry=registry_spy,
    )
    blocked = blocked_verifier.require_admission(
        context,
        es.EvalSafetyAdmissionChallenge.fresh(consumer_component_id=context.evaluator_owner_id),
    )
    assert blocked.status == "blocked" and missing_state.action_calls == 0
    public_callables = {
        name
        for name, value in inspect.getmembers(verifier_type)
        if not name.startswith("_") and callable(value)
    }
    assert public_callables == {"require_admission"}
    signature = inspect.signature(verifier_type.require_admission)
    assert all(
        parameter.kind not in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}
        for parameter in signature.parameters.values()
    )


def test_protected_causal_evaluation_emits_a_separate_binary_risk_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pytestconfig: pytest.Config,
    runtime_api_env: dict[str, Any],
) -> None:
    """Read a retained protected candidate under a new authenticated HTTP reader."""
    import json
    import logging

    import numpy as np
    from fastapi.testclient import TestClient

    from polisyos.core import artifacts
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.core.security.access_scope import AccessScope
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.foundry.methods.catalog.causal import tmle_core
    from polisyos.foundry.methods.catalog.causal.treatment_effects import TMLEEstimator
    from polisyos.foundry.methods.causal import HTEObservationalData
    from polisyos.ir.analytics.estimand import (
        DistributionDomain,
        DistributionRef,
        EstimandAST,
        EventPredicate,
        load_estimand_ast,
        persist_estimand_ast,
    )
    from polisyos.ir.analytics.sensitivity import (
        BinaryRiskSensitivityResult,
        SensitivityResult,
        load_sensitivity_result,
    )
    from polisyos.ir.registry.refs import CausalSensitivityResultRef
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.deployment_security import (
        DeploymentSecurityConfig,
        build_deployment_security,
    )
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF,
        ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF,
        ARTIFACT_CAUSAL_METHOD_RESULT_REF,
        ARTIFACT_SENSITIVITY_RESULT_REF,
        INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF,
    )
    from polisyos.scientist.orchestration.engine import (
        matches_retained_binary_sensitivity_component_identity,
    )
    from polisyos.scientist.orchestration.engine.component_identity import (
        matches_engine_component_identity,
    )
    from polisyos.scientist.orchestration.engine.context import (
        ExecutionContext,
        _EngineInvocationBinding,
    )
    from polisyos.scientist.orchestration.engine.errors import UnknownNodeError
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.idempotency import (
        NodeResultCache,
        compute_idempotency_key,
    )
    from polisyos.scientist.orchestration.engine.protocol import (
        NodeOutcome,
        NodeOutputDisposition,
        NodeOutputRefusal,
        NodeSpec,
        OutputAwareNodeOutcome,
    )
    from polisyos.scientist.orchestration.engine.registry import (
        SCIENTIST_NODE_BUILTIN_LOADER,
        NodeBootstrapReport,
    )
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.state_branching import branch_state
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation
    from polisyos.scientist.orchestration.workflows import builder as workflow_builder
    from polisyos.scientist.orchestration.workflows.builder import _default_execution_workflow
    from tests._helpers.acquisition_served_history import CELL, TENANT, _ExternalTrust
    from tests._helpers.control_worker import stop_embedded_control_worker

    data = HTEObservationalData(
        treatment=np.repeat([0.0, 1.0], 40),
        outcome=np.concatenate(
            (np.tile([1.0, 0.0, 0.0, 0.0, 0.0], 8), np.tile([1.0, 1.0, 0.0, 0.0, 0.0], 8))
        ),
        covariates=np.zeros((80, 1)),
    )
    evaluator = core_components.ComponentId("scientist.node_run_causal_evaluation@2.0.0")
    fixture = _passing_fixture(
        tmp_path,
        causal_observations=data.model_dump(mode="json"),
        evaluator_owner_id=evaluator,
        tenant_id=TENANT,
        cell_id=CELL,
    )

    class CurrentStateResolver:
        def resolve(self, context: es.EvaluationExecutionContext) -> EvaluationSafetyReplayMaterial:
            assert context == fixture.execution_context
            return fixture.replay_material

    verifier = c02.EvaluationSafetyAdmissionVerifier(
        persistence_service=fixture.service,
        current_state_resolver=CurrentStateResolver(),
        authority_resolver=fixture.authority_resolver,
        appointment_resolver=fixture.appointment_resolver,
        verifier_registry=fixture.verifier_registry,
    )
    store = fixture.artifact_store
    source = fixture.source_ref
    run_id = "run-eval-safety"
    owner = AccessScope.for_service(
        tenant_id=TENANT, cell_id=CELL, spiffe_id="spiffe://policyos/evaluation-safety-producer"
    )
    with tenant_scope(None, tenant_id=TENANT, cell_id=CELL):
        fresh_store = FileSystemCAS(store.root).for_tenant(TENANT, cell_id=CELL)
        fresh_reader = artifacts.ensure_ir_artifact_store(fresh_store)
        estimand = persist_estimand_ast(
            artifacts.ensure_ir_artifact_store(store),
            EstimandAST(
                query_str="P(outcome ∈ {1} | do(treatment))",
                root=DistributionRef(
                    domain=DistributionDomain.SOURCE,
                    variables=("outcome",),
                    intervention_set=("treatment",),
                    dataset_ref=str(source.artifact_id),
                    event=EventPredicate(variable="outcome", relation="in_set", value_ref=(1.0,)),
                ),
                treatment="treatment",
                outcome="outcome",
                all_variables=("treatment", "outcome"),
            ),
            inputs=[
                artifacts.input_ref_from_artifact_ref(source, role="causal_observational_data")
            ],
        )
        state = ExperimentState(
            run_id=run_id,
            observational_data_ref=source,
            causal_method_fqn="causal.treatment_effects.tmle@1.0.0",
            causal_method_params={
                "propensity_backend": "logistic",
                "outcome_backend": "linear",
                "calibration_mode": "none",
                "outcome_scaling": "raw",
                "crossfit_folds": 2,
                "n_repeats": 1,
                "random_seed": 18,
                "ci_mode": "wald",
                "inference_profile": "regular_iid",
                "coverage_guard": "off",
                "outcome_family": "binary",
                "parallel_folds": False,
            },
            params={"random_seed": 18},
            inputs={
                INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF: CoreArtifactRef.model_validate(
                    estimand.model_dump(mode="json")
                )
            },
        )
        expected_estimand = load_estimand_ast(fresh_reader, estimand)
        wrong_profile = persist_estimand_ast(
            fresh_reader,
            expected_estimand,
            inputs=[
                artifacts.input_ref_from_artifact_ref(source, role="causal_observational_data"),
                artifacts.input_ref_from_artifact_ref(source, role="additional_test_context"),
            ],
        )
        assert wrong_profile.artifact_id == estimand.artifact_id
        assert wrong_profile.manifest_profile_sha256 != estimand.manifest_profile_sha256
        event_ref = state.inputs[INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF]
        selected_bytes = fresh_store.get_bytes(event_ref)
        selected_path = store._manifest_path_for_ref(  # noqa: SLF001
            event_ref.artifact_id, event_ref.manifest_profile_sha256
        )
        withdrawn_path = tmp_path / "withdrawn-estimand.manifest"
        full_workflow = _default_execution_workflow(state)
        causal = next(node for node in full_workflow.nodes if node.alias == "run_causal_evaluation")
        leaf = full_workflow.nodes[-1]
        bundle = build_default_registry_bundle(store, return_selected_profile=True)
        run = RunContext.start(
            store=store,
            registry_bundle=bundle.bundle_ref,
            run_id=run_id,
            tenant_id=TENANT,
            cell_id=CELL,
            access_scope=owner,
        )
        ctx = ExecutionContext(
            store=store,
            run=run,
            logger=logging.getLogger("selected_binary_sensitivity"),
            eval_safety_execution_context=fixture.execution_context,
            eval_safety_verifier=verifier,
        )
        observed_discovery_calls: list[
            tuple[tuple[Any, ...], dict[str, Any], NodeBootstrapReport]
        ] = []
        discover_nodes = workflow_builder.discover_nodes

        def observe_discover_nodes(*args: Any, **kwargs: Any) -> NodeBootstrapReport:
            report = discover_nodes(*args, **kwargs)
            observed_discovery_calls.append((args, dict(kwargs), report))
            return report

        monkeypatch.setattr(workflow_builder, "discover_nodes", observe_discover_nodes)
        registry = workflow_builder.build_registry_with_builtin_nodes(
            include_discovered_nodes=False
        )
        executor = WorkflowExecutor(ctx, registry)
        try:
            leaf_node = registry.get(leaf.node_id)
        except UnknownNodeError as exc:
            expected_route = {
                "include_entry_points": False,
                "include_builtin_nodes": True,
                "include_dev_scan": False,
            }
            matching_reports = [
                report
                for args, kwargs, report in observed_discovery_calls
                if len(args) == 1 and args[0] is registry and kwargs == expected_route
            ]
            if len(matching_reports) == 1:
                report = matching_reports[0]
                target_provider_error = any(
                    detail.startswith(f"{leaf.node_id}: ") for detail in report.errors
                )
                builtin_loader_error = any(
                    detail.startswith(f"builtin_loader:{SCIENTIST_NODE_BUILTIN_LOADER}:")
                    for detail in report.discovery_errors
                )
                diagnostic = (
                    "FG35_BUILTIN_REGISTRY_DIAGNOSTIC "
                    f"route_match=true; registered_count={len(report.registered)}; "
                    f"duplicate_count={len(report.duplicates)}; "
                    f"provider_error_count={len(report.errors)}; "
                    f"discovery_error_count={len(report.discovery_errors)}; "
                    f"target_registered={leaf.node_id in report.registered}; "
                    f"target_duplicate={leaf.node_id in report.duplicates}; "
                    f"target_provider_error={target_provider_error}; "
                    f"builtin_loader_error={builtin_loader_error}"
                )
            else:
                diagnostic = (
                    "FG35_BUILTIN_REGISTRY_DIAGNOSTIC "
                    f"route_match=false; matching_report_count={len(matching_reports)}; "
                    f"discovery_call_count={len(observed_discovery_calls)}"
                )
            exc.add_note(diagnostic)
            raise
        leaf_spec = leaf_node.spec
        slot = ARTIFACT_BINARY_RISK_SENSITIVITY_RESULT_REF

        @dataclass(frozen=True)
        class SelectTestManifest:
            alias: str
            restore: bool

            @property
            def spec(self) -> NodeSpec:
                return NodeSpec(
                    metadata=core_components.ComponentMetadata(
                        component_id=core_components.ComponentId(f"test.node_{self.alias}@1.0.0"),
                        kind=core_components.ComponentKind.SCIENTIST_NODE,
                        abi_targets={"world_abi": "1.x"},
                        capabilities=core_components.Capability.SCIENTIST_NODE,
                        display_name=self.alias,
                    ),
                    state_reads=[f"artifacts_index.{slot}"],
                )

            def execute(self, context: ExecutionContext, state: ExperimentState) -> NodeOutcome:
                if self.restore:
                    assert slot not in state.artifacts_index
                    withdrawn_path.replace(selected_path)
                    assert fresh_store.get_bytes(event_ref) == selected_bytes
                else:
                    # Seed an actual legacy, non-output-aware cache packet from the
                    # successful protected output. Its key does not change during
                    # withdrawal, and a fresh cache can still reopen its candidate.
                    positive = state.artifacts_index[slot]
                    key = compute_idempotency_key(leaf_spec, state)
                    first_attempt = next(
                        attempt
                        for attempt in context.run.read_runtime_invocation_attempts()
                        if attempt.basis.node_alias == leaf.alias
                    )
                    first_input = ExperimentState.model_validate(
                        from_canonical_bytes(
                            context.store.get_bytes(first_attempt.basis.input_state_ref)
                        )
                    )
                    legacy_output = branch_state(
                        first_input, write_paths=(f"artifacts_index.{slot}",)
                    ).state
                    legacy_output.artifacts_index[slot] = positive
                    legacy = NodeResultCache(context.store, run_id=state.run_id)
                    cache_ref = legacy.put(
                        key,
                        str(leaf.node_id),
                        NodeOutcome(
                            status="ok",
                            state=legacy_output,
                            artifacts=[positive],
                        ),
                    )
                    retained = NodeResultCache(fresh_store, run_id=state.run_id)
                    assert retained.seed_from_entry_refs([cache_ref]) == 1
                    assert executor._cache is not None  # noqa: SLF001
                    assert executor._cache.seed_from_entry_refs([cache_ref]) == 1  # noqa: SLF001
                    selected_path.replace(withdrawn_path)
                    with pytest.raises(FileNotFoundError):
                        fresh_store.get_manifest(event_ref)
                    assert fresh_store.get_bytes(event_ref.artifact_id) == selected_bytes
                    assert load_estimand_ast(fresh_reader, wrong_profile) == expected_estimand
                    cached = retained.get(key)
                    assert cached is not None and cached.artifacts == [positive]
                return NodeOutcome(status="ok", state=state)

        withdraw = SelectTestManifest("withdraw_binary_risk_view", False)
        restore = SelectTestManifest("restore_binary_risk_view", True)
        registry.register(withdraw)
        registry.register(restore)
        withdrawn_alias = "binary_risk_after_withdrawal"
        restored_alias = "binary_risk_after_restoration"
        workflow = full_workflow.model_copy(
            update={
                "required_binds": ["run_id"],
                "nodes": [
                    causal.model_copy(update={"depends_on": []}),
                    leaf,
                    NodeInvocation(
                        alias=withdraw.alias,
                        node_id=withdraw.spec.metadata.component_id,
                        depends_on=[leaf.alias],
                    ),
                    leaf.model_copy(
                        update={"alias": withdrawn_alias, "depends_on": [withdraw.alias]}
                    ),
                    NodeInvocation(
                        alias=restore.alias,
                        node_id=restore.spec.metadata.component_id,
                        depends_on=[withdrawn_alias],
                    ),
                    leaf.model_copy(
                        update={"alias": restored_alias, "depends_on": [restore.alias]}
                    ),
                ],
            }
        )
        try:
            result = executor.execute(workflow, state)
        finally:
            if withdrawn_path.exists():
                withdrawn_path.replace(selected_path)
        outcomes = {row.alias: (row.status, row.error) for row in result.report.nodes}
        assert outcomes == {node.alias: ("ok", None) for node in workflow.nodes}, outcomes
        attempts = {row.basis.node_alias: row for row in run.read_runtime_invocation_attempts()}
        causal_attempt = attempts[causal.alias]
        leaf_attempt = attempts[leaf.alias]
        withheld = attempts[withdrawn_alias]
        restored = attempts[restored_alias]
        assert causal_attempt.basis.schema_version == "1.1"
        identity = causal_attempt.basis.implementation_identity
        assert identity is not None and identity.component_id == str(evaluator)
        invocations = {invocation.alias: invocation for invocation in workflow.nodes}
        for attempt in (causal_attempt, leaf_attempt, withheld, restored):
            invocation = invocations[attempt.basis.node_alias]
            assert matches_retained_binary_sensitivity_component_identity(
                attempt.basis, str(invocation.node_id), dict(invocation.params)
            )
        assert not matches_retained_binary_sensitivity_component_identity(
            leaf_attempt.basis, str(leaf.node_id), {"other_dispatch": True}
        )
        leaf_identity = leaf_attempt.basis.implementation_identity
        assert leaf_identity is not None
        foreign_process = leaf_identity.model_copy(
            update={"runtime_process_id": leaf_identity.runtime_process_id + 1}
        )
        assert not matches_engine_component_identity(foreign_process, str(leaf.node_id), {})
        assert matches_retained_binary_sensitivity_component_identity(
            leaf_attempt.basis.model_copy(update={"implementation_identity": foreign_process}),
            str(leaf.node_id),
            {},
        )
        assert leaf_attempt.outcome is not None and restored.outcome is not None
        assert leaf_attempt.outcome.output_refs == restored.outcome.output_refs
        assert result.state.artifacts_index[slot] in restored.outcome.output_refs
        assert withheld.outcome is not None and withheld.outcome.outcome_state_ref is not None
        withheld_state = ExperimentState.model_validate(
            from_canonical_bytes(fresh_store.get_bytes(withheld.outcome.outcome_state_ref))
        )
        assert slot not in withheld_state.artifacts_index
        (refused_ref,) = withheld.outcome.output_refs
        assert refused_ref.kind == "scientist.node_output_refusal"
        refusal = NodeOutputRefusal.model_validate(
            artifacts.load_core_json_artifact(fresh_store, refused_ref)
        )
        assert refusal.reason_code == "binary_risk_sensitivity_not_established"
        assert event_ref in refusal.source_refs
        assert (
            len(
                {
                    compute_idempotency_key(
                        leaf_spec,
                        ExperimentState.model_validate(
                            from_canonical_bytes(
                                fresh_store.get_bytes(attempt.basis.input_state_ref)
                            )
                        ),
                    )
                    for attempt in (leaf_attempt, withheld, restored)
                }
            )
            == 1
        )
        trace = [json.loads(line) for line in run.trace_path.read_text().splitlines()]
        assert not any(
            row["event"] == "NODE_CACHE_HIT"
            and row["phase"]
            in {
                f"scientist.node.{alias}" for alias in (leaf.alias, withdrawn_alias, restored_alias)
            }
            for row in trace
        )

        base_ref = result.state.artifacts_index[ARTIFACT_SENSITIVITY_RESULT_REF]
        new_ref = result.state.artifacts_index[slot]
        base = load_sensitivity_result(
            fresh_reader,
            CausalSensitivityResultRef.model_validate(base_ref.model_dump(mode="json")),
        )
        selected = load_sensitivity_result(
            fresh_reader, CausalSensitivityResultRef.model_validate(new_ref.model_dump(mode="json"))
        )
        assert type(base) is SensitivityResult
        assert isinstance(selected, BinaryRiskSensitivityResult)
        assert selected.e_value is None
        candidate = selected.binary_risk_candidate
        assert candidate.run_id == run_id
        assert candidate.authority_purpose == "diagnostic_candidate_only"
        assert (
            candidate.observational_data_ref.manifest_profile_sha256
            == source.manifest_profile_sha256
        )
        assert (candidate.control_event_count, candidate.control_count) == (8, 40)
        assert (candidate.treated_event_count, candidate.treated_count) == (16, 40)
        method_ref = result.state.artifacts_index[ARTIFACT_CAUSAL_METHOD_RESULT_REF]
        method = artifacts.load_core_json_artifact(fresh_store, method_ref)["result"]
        assert "binary_risk_arms" not in method

        selection = method["selection_manifest"]
        propensity = selection["selected_propensity_backend"]
        assert method["nuisance_diagnostics"]["propensity_backends"] == [propensity] * 2
        assert (
            method["nuisance_diagnostics"]["outcome_backends"] == ["compat_linear_regression"] * 4
        )
        assert selection["selected_outcome_backend"] == "compat_linear_regression"
        # The persisted linear label is shared by both implementations.
        profile = (propensity, tmle_core.CompatLinearRegression.__module__)
        references = {
            ("logistic_regression", "sklearn.linear_model._base"): (
                0.2726352282513855,
                0.5210598681779902,
                1.9111978724097343,
                3.2308491275122937,
            ),
            (
                "compat_logistic_regression",
                "polisyos.foundry.methods.catalog.causal._sklearn_compat",
            ): (
                0.27263577972590086,
                0.5210596328762037,
                1.9111931434680367,
                3.2308393415723615,
            ),
        }
        assert profile in references, f"Unexpected selected TMLE learner profile: {profile}"
        expected_control, expected_treated, expected_ratio, expected_e_value = references[profile]
        assert candidate.risk_control == pytest.approx(expected_control)
        assert candidate.risk_treated == pytest.approx(expected_treated)
        assert candidate.risk_ratio == pytest.approx(expected_ratio)
        assert candidate.e_value == pytest.approx(expected_e_value)
        assert method["ate"] == pytest.approx(expected_treated - expected_control)
        assert method["interval_method"] == "wald_eif_regular_iid"
        assert method["ci_lower"] < method["ate"] < method["ci_upper"]

        # The same event bytes with another real manifest profile cannot replace
        # the event selected in the recorded workflow input.
        offered = ExperimentState.model_validate(
            from_canonical_bytes(fresh_store.get_bytes(leaf_attempt.basis.input_state_ref))
        )
        offered.inputs[INPUT_CAUSAL_BINARY_EVENT_ESTIMAND_REF] = CoreArtifactRef.model_validate(
            wrong_profile.model_dump(mode="json")
        )
        selected_ctx = replace(
            ctx,
            _engine_invocation=_EngineInvocationBinding(
                run_id=run_id,
                attempt_id=leaf_attempt.basis.attempt_id,
                basis_ref=leaf_attempt.basis_ref,
            ),
        )
        refused = registry.get(leaf.node_id).execute(selected_ctx, offered)
        assert refused.status == "skip" and not refused.artifacts

        class SameIdReplacement:
            @property
            def spec(self) -> NodeSpec:
                return leaf_spec

            def execute(self, context: ExecutionContext, state: ExperimentState) -> NodeOutcome:
                del context
                return OutputAwareNodeOutcome(
                    status="ok",
                    state=state,
                    artifacts=[new_ref],
                    output_dispositions=(
                        NodeOutputDisposition(
                            output_key=slot, disposition="produced", artifact_ref=new_ref
                        ),
                    ),
                )

        # Core really owned this attempted execution and accepted the shape.
        # Its replacing class cannot emit the builtin implementation identity.
        registry.register(SameIdReplacement(), override=True)
        replacement_run_id = "run-eval-safety-binary-replacement"
        replacement_run = RunContext.start(
            store=store,
            registry_bundle=bundle.bundle_ref,
            run_id=replacement_run_id,
            tenant_id=TENANT,
            cell_id=CELL,
            access_scope=owner,
        )
        replacement_workflow = workflow.model_copy(
            update={"nodes": [leaf.model_copy(update={"depends_on": []})]}
        )
        replacement = WorkflowExecutor(replace(ctx, run=replacement_run), registry).execute(
            replacement_workflow,
            ExperimentState(run_id=replacement_run_id, artifacts_index={slot: new_ref}),
        )
        assert replacement.report.nodes[0].status == "ok"
        (replacement_attempt,) = replacement_run.read_runtime_invocation_attempts()
        assert replacement_attempt.outcome is not None
        assert replacement_attempt.outcome.output_refs == [new_ref]
        assert replacement_attempt.basis.implementation_identity is None
        assert not matches_retained_binary_sensitivity_component_identity(
            replacement_attempt.basis, str(leaf.node_id), dict(leaf.params)
        )

    assert run.trace_path is not None
    trace_before = run.trace_path.read_bytes()
    sealed_trace_ref = run.run_manifest.trace_ref
    assert sealed_trace_ref is not None
    digest = sealed_trace_ref.artifact_id.hex
    sealed_trace = store.root / "artifacts" / "sha256" / digest[:2] / digest[2:4] / f"{digest}.blob"
    runs_root = store.root / "runs"
    trust = _ExternalTrust(tmp_path)

    def repeat_calculation(*args, **kwargs):
        pytest.fail("fresh authority-values reader repeated the selected TMLE calculation")

    def headers() -> dict[str, str]:
        return {
            "Authorization": trust.authorization_header("human-reviewer-1"),
            "X-Tenant-ID": TENANT,
        }

    path = f"/api/v1/runs/{run_id}/authority-values"
    try:
        fixture_app = runtime_api_env["app"]
        catalog_selection = fixture_app.state.runtime_container.config.catalog_source_selection
        assert catalog_selection is not None
        app = create_runtime_api_app(
            cas_root=store.root,
            core_runs_root=runs_root,
            repo_root=Path(pytestconfig.rootpath).resolve(strict=True),
            catalog_source_selection=catalog_selection,
            catalog_run_profile=catalog_selection.catalog_run_profile,
            deployment_security=build_deployment_security(
                DeploymentSecurityConfig.from_mapping(trust.raw)
            ),
            enable_security_middlewares=True,
        )
        monkeypatch.setattr(TMLEEstimator, "pure_step", repeat_calculation)
        monkeypatch.setattr(TMLEEstimator, "replay_selected_binary_risks", repeat_calculation)
        with TestClient(app) as reader:
            control = app.state._control_service
            stop_embedded_control_worker(control)
            assert (
                control._catalog_serving_source
                == fixture_app.state._control_service._catalog_serving_source
            )

            def read():
                response = reader.get(path, headers=headers())
                assert response.status_code == 200, response.text
                return response.json()

            body = read()
            assert body["run_id"] == run_id
            assert len(body["values"]) == 11
            assert "stress_scenarios" not in body
            diagnostic = body["sensitivity_diagnostic"]
            assert diagnostic["predicate_status"] == "recomputed"
            assert diagnostic["authority_purpose"] == "diagnostic_candidate_only"
            assert diagnostic["method_fqn"] == state.causal_method_fqn
            assert diagnostic["effect_scale"] == "risk_ratio"
            assert diagnostic["profile"] == "selected_binary_tmle_risk_ratio.v1"
            assert diagnostic["risk_ratio"] == pytest.approx(expected_ratio)
            assert diagnostic["e_value"] == pytest.approx(expected_e_value)
            for role, ref in (
                ("result_ref", new_ref),
                ("observation_ref", source),
                ("estimand_ref", event_ref),
                ("method_result_ref", method_ref),
                (
                    "method_evidence_ref",
                    result.state.artifacts_index[ARTIFACT_CAUSAL_METHOD_EVIDENCE_REF],
                ),
                ("base_sensitivity_ref", base_ref),
                ("causal_completion_ref", causal_attempt.outcome_ref),
                ("diagnostic_completion_ref", leaf_attempt.outcome_ref),
            ):
                assert CoreArtifactRef.model_validate(diagnostic[role]) == ref
            sensitivity = next(
                value
                for value in body["values"]
                if value["value_id"] == "scientific.sensitivity_e_value"
            )
            assert sensitivity["state"] == "refused" and "point" not in sensitivity
            assert "Governed decisions" in sensitivity["reason"]

            for support in (selected_path, sealed_trace):
                withdrawn_support = tmp_path / "withdrawn-api-support"
                support.replace(withdrawn_support)
                try:
                    if support == selected_path:
                        with tenant_scope(None, tenant_id=TENANT, cell_id=CELL):
                            assert fresh_store.get_bytes(event_ref.artifact_id) == selected_bytes
                            assert (
                                load_estimand_ast(fresh_reader, wrong_profile) == expected_estimand
                            )
                    assert run.trace_path.read_bytes() == trace_before
                    missing = read()
                    assert "sensitivity_diagnostic" not in missing
                    assert [
                        (value["value_id"], value["state"], value["refusal_code"])
                        for value in missing["values"]
                    ] == [
                        (value["value_id"], value["state"], value["refusal_code"])
                        for value in body["values"]
                    ]
                finally:
                    withdrawn_support.replace(support)
            assert read() == body

            denied = reader.get(
                path, headers={**headers(), "X-Tenant-ID": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"}
            )
            assert denied.status_code in {401, 403}, denied.text
            assert "sensitivity_diagnostic" not in denied.json()
        assert run.trace_path.read_bytes() == trace_before
    finally:
        trust.close()


def test_consumer_admission_blocks_request_design_problem_mismatch(tmp_path) -> None:
    fixture = _passing_fixture(tmp_path)

    class CurrentStateResolver:
        def resolve(
            self,
            context: es.EvaluationExecutionContext,
        ) -> EvaluationSafetyReplayMaterial:
            del context
            return fixture.replay_material

    verifier = c02.EvaluationSafetyAdmissionVerifier(
        persistence_service=fixture.service,
        current_state_resolver=CurrentStateResolver(),
        authority_resolver=fixture.authority_resolver,
        appointment_resolver=fixture.appointment_resolver,
        verifier_registry=fixture.verifier_registry,
    )
    mismatched_context = fixture.execution_context.model_copy(
        update={"design_problem_ref": "sha256:" + "e" * 64}
    )
    challenge = es.EvalSafetyAdmissionChallenge.fresh(
        consumer_component_id=mismatched_context.evaluator_owner_id
    )

    admission = verifier.require_admission(mismatched_context, challenge)

    assert admission.status == "blocked"
    assert admission.blocker_codes == (
        "polisyos.eval_safety.certificate_binding_mismatch@1.0.0",
        "polisyos.eval_safety.execution_context_binding_mismatch@1.0.0",
    )
    assert not es.evaluation_safety_consumer_admission_is_verified(
        admission,
        mismatched_context,
        challenge,
    )


def test_unseen_domain_composition_is_data_driven_and_refuses_exact_gaps(
    tmp_path,
) -> None:
    engine_digest = Path(c02.__file__).read_bytes()
    fixture = _passing_fixture(tmp_path)
    assert fixture.persisted.decision.safety.status == "passed"
    assert fixture.persisted.certificate_ref is not None
    assert tuple(
        row.requirement_id for row in fixture.persisted.decision.safety.requirement_results
    ) == (
        "polisyos.eval_safety.universal_floor@1.0.0",
        "novel_domain.platform_guard@1.0.0",
    )

    class ActionCapableResolver:
        def __init__(self, delegate: object) -> None:
            self.delegate = delegate
            self.action_calls = 0

        def resolve(self, value: object) -> object:
            return self.delegate.resolve(value)

        def execute(self) -> None:
            self.action_calls += 1

        def schedule(self) -> None:
            self.action_calls += 1

        def dispatch(self) -> None:
            self.action_calls += 1

        def transport(self) -> None:
            self.action_calls += 1

    class ActionCapableVerifier:
        def __init__(self, delegate: object) -> None:
            self.delegate = delegate
            self.component_id = delegate.component_id
            self.action_calls = 0

        def verify(self, **values: object) -> object:
            return self.delegate.verify(**values)

        def execute(self) -> None:
            self.action_calls += 1

        def schedule(self) -> None:
            self.action_calls += 1

    class ActionCapableRegistry(ActionCapableResolver):
        def __init__(self, delegate: object) -> None:
            super().__init__(delegate)
            self.verifiers: list[ActionCapableVerifier] = []

        def resolve(self, value: object) -> ActionCapableVerifier | None:
            verifier = self.delegate.resolve(value)
            if verifier is None:
                return None
            wrapped = ActionCapableVerifier(verifier)
            self.verifiers.append(wrapped)
            return wrapped

    authority_spy = ActionCapableResolver(fixture.authority_resolver)
    appointment_spy = ActionCapableResolver(fixture.appointment_resolver)
    registry_spy = ActionCapableRegistry(fixture.verifier_registry)
    spied_authorities = replace(
        fixture.authorities,
        authority_resolver=authority_spy,
        appointment_resolver=appointment_spy,
        verifier_registry=registry_spy,
    )
    spied_passed = fixture.service.compose_and_persist_attempt(
        intake=fixture.intake,
        authorities=spied_authorities,
        context=_context(fixture.intake.evaluation_input_refs[0].artifact_id),
        evaluated_at=fixture.evaluated_at,
    )
    assert spied_passed.decision.safety.status == "passed"

    missing_facet = fixture.service.compose_and_persist_attempt(
        intake=fixture.intake,
        authorities=replace(spied_authorities, facet_denominator=None),
        context=_context(fixture.intake.evaluation_input_refs[0].artifact_id),
        evaluated_at=fixture.evaluated_at,
    )
    assert "polisyos.eval_safety.semantic_facet_denominator_missing@1.0.0" in (
        missing_facet.decision.safety.blocker_codes
    )

    class MissingAppointmentResolver:
        def resolve(self, ref: ArtifactRef) -> es.EvalSafetyAppointmentResolution:
            resolved = fixture.appointment_resolver.resolve(ref)
            if (
                resolved.appointment is None
                or not resolved.appointment.evidence_contract_id.startswith("novel_domain.")
            ):
                return resolved
            return es.EvalSafetyAppointmentResolution(
                status="blocked",
                appointment_ref=ref,
                appointment=None,
                blocker_codes=("polisyos.eval_safety.verifier_unappointed@1.0.0",),
                predicate_provenance=("not_established",),
                verified_at=fixture.evaluated_at,
            )

    missing_appointment = fixture.service.compose_and_persist_attempt(
        intake=fixture.intake,
        authorities=replace(
            fixture.authorities,
            appointment_resolver=MissingAppointmentResolver(),
        ),
        context=_context(fixture.intake.evaluation_input_refs[0].artifact_id),
        evaluated_at=fixture.evaluated_at,
    )
    assert "polisyos.eval_safety.verifier_unappointed@1.0.0" in (
        missing_appointment.decision.safety.blocker_codes
    )
    assert (
        authority_spy.action_calls,
        appointment_spy.action_calls,
        registry_spy.action_calls,
        *(verifier.action_calls for verifier in registry_spy.verifiers),
    ) == (0,) * (3 + len(registry_spy.verifiers))
    assert Path(c02.__file__).read_bytes() == engine_digest
    assert "novel_domain" not in inspect.getsource(c02.EvaluationSafetyPersistenceService)


def test_accepted_request_persists_when_domain_pack_is_unresolved(tmp_path) -> None:
    fixture = _passing_fixture(tmp_path)
    persisted = fixture.service.compose_and_persist_attempt(
        intake=fixture.intake,
        authorities=replace(fixture.authorities, pack=None),
        context=_context(fixture.intake.evaluation_input_refs[0].artifact_id),
        evaluated_at=fixture.evaluated_at,
    )

    assert persisted.request_ref is not None
    assert "polisyos.eval_safety.domain_pack_missing@1.0.0" in (
        persisted.decision.safety.blocker_codes
    )


def test_compose_and_replay_share_the_complete_authority_absence_lattice(
    tmp_path,
) -> None:
    fixture = _passing_fixture(tmp_path)

    class MissingAppointmentResolver:
        def resolve(self, ref: ArtifactRef) -> es.EvalSafetyAppointmentResolution:
            return es.EvalSafetyAppointmentResolution(
                status="blocked",
                appointment_ref=ref,
                appointment=None,
                blocker_codes=("polisyos.eval_safety.verifier_unappointed@1.0.0",),
                predicate_provenance=("not_established",),
                verified_at=fixture.evaluated_at,
            )

    cases = (
        replace(fixture.authorities, mode_basis_ref=None),
        replace(fixture.authorities, mode_basis=None),
        replace(fixture.authorities, pack_ref=None),
        replace(fixture.authorities, pack=None),
        replace(fixture.authorities, facet_registry=None),
        replace(fixture.authorities, facet_denominator=None),
        replace(
            fixture.authorities,
            semantic_facet_denominator_receipt_ref=None,
        ),
        replace(
            fixture.authorities,
            appointment_resolver=MissingAppointmentResolver(),
        ),
        replace(fixture.authorities, evidence=()),
    )
    for index, authorities in enumerate(cases):
        persisted = fixture.service.compose_and_persist_attempt(
            intake=fixture.intake,
            authorities=authorities,
            context=_context(fixture.intake.evaluation_input_refs[0].artifact_id),
            evaluated_at=fixture.evaluated_at,
        )
        assert persisted.decision.safety.status == "blocked", index
        replayed = fixture.service.reconcile_persisted_attempt(
            material=replace(
                fixture.replay_material,
                request_ref=persisted.request_ref,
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
                decision_ref=persisted.decision_ref,
                certificate_ref=persisted.certificate_ref,
                revision_nodes=persisted.revision_nodes,
                classification=None,
                decision_evaluated_at=fixture.evaluated_at,
                revalidated_at=fixture.evaluated_at,
            )
        )
        assert replayed is not None, index
        assert replayed.decision == persisted.decision, index


def test_admission_io_and_ownership_failures_return_typed_blocked_receipts(
    tmp_path,
) -> None:
    fixture = _passing_fixture(tmp_path)

    class RaisingResolver:
        def resolve(self, context: es.EvaluationExecutionContext) -> EvaluationSafetyReplayMaterial:
            del context
            raise OSError("current-state CAS unavailable")

    verifier = c02.EvaluationSafetyAdmissionVerifier(
        persistence_service=fixture.service,
        current_state_resolver=RaisingResolver(),
        authority_resolver=fixture.authority_resolver,
        appointment_resolver=fixture.appointment_resolver,
        verifier_registry=fixture.verifier_registry,
    )
    challenge = es.EvalSafetyAdmissionChallenge.fresh(
        consumer_component_id=fixture.execution_context.evaluator_owner_id
    )
    resolver_blocked = verifier.require_admission(fixture.execution_context, challenge)
    assert resolver_blocked.status == "blocked"
    assert resolver_blocked.blocker_codes == (
        "polisyos.eval_safety.authority_replay_not_established@1.0.0",
    )

    class ProgrammerFaultResolver:
        def resolve(self, context: es.EvaluationExecutionContext) -> EvaluationSafetyReplayMaterial:
            del context
            raise ValueError("resolver programmer fault")

    programmer_fault = c02.EvaluationSafetyAdmissionVerifier(
        persistence_service=fixture.service,
        current_state_resolver=ProgrammerFaultResolver(),
        authority_resolver=fixture.authority_resolver,
        appointment_resolver=fixture.appointment_resolver,
        verifier_registry=fixture.verifier_registry,
    )
    with pytest.raises(ValueError, match="resolver programmer fault"):
        programmer_fault.require_admission(fixture.execution_context, challenge)

    class CurrentStateResolver:
        def resolve(self, context: es.EvaluationExecutionContext) -> EvaluationSafetyReplayMaterial:
            del context
            return fixture.replay_material

    class BrokenVerifier:
        def __init__(self, component_id: core_components.ComponentId) -> None:
            self.component_id = component_id

        def verify(
            self,
            *,
            requirement: EvalSafetyRequirement,
            request: es.EvaluationAttemptRequest,
            request_ref: ArtifactRef,
            evidence_ref: ArtifactRef,
            appointment: es.EvalSafetyVerifierAppointment,
            evaluated_at: datetime,
        ) -> es.EvalSafetyRequirementResult:
            del requirement, request, request_ref, evidence_ref, appointment, evaluated_at
            raise ValueError("appointed verifier programmer fault")

    class BrokenVerifierRegistry:
        def resolve(self, evidence_contract_id: str) -> BrokenVerifier | None:
            verifier = fixture.verifier_registry.resolve(evidence_contract_id)
            if verifier is None:
                return None
            return BrokenVerifier(verifier.component_id)

    broken_verifier = c02.EvaluationSafetyAdmissionVerifier(
        persistence_service=fixture.service,
        current_state_resolver=CurrentStateResolver(),
        authority_resolver=fixture.authority_resolver,
        appointment_resolver=fixture.appointment_resolver,
        verifier_registry=BrokenVerifierRegistry(),
    )
    with pytest.raises(ValueError, match="appointed verifier programmer fault"):
        broken_verifier.require_admission(fixture.execution_context, challenge)

    inaccessible_ref = _ref(
        "sha256:" + "0" * 64,
        c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES["certificate"].kind,
    ).model_copy(
        update={"schema_ref": c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES["certificate"].schema}
    )
    inaccessible_context = fixture.execution_context.model_copy(
        update={"eval_safety_certificate_ref": inaccessible_ref}
    )

    class InaccessibleStateResolver:
        def resolve(self, context: es.EvaluationExecutionContext) -> EvaluationSafetyReplayMaterial:
            del context
            return replace(fixture.replay_material, certificate_ref=inaccessible_ref)

    inaccessible = c02.EvaluationSafetyAdmissionVerifier(
        persistence_service=fixture.service,
        current_state_resolver=InaccessibleStateResolver(),
        authority_resolver=fixture.authority_resolver,
        appointment_resolver=fixture.appointment_resolver,
        verifier_registry=fixture.verifier_registry,
    ).require_admission(inaccessible_context, challenge)
    assert inaccessible.status == "blocked"
    assert inaccessible.blocker_codes == (
        "polisyos.eval_safety.authority_replay_not_established@1.0.0",
    )


def test_eval_safety_identity_table_pins_all_roles() -> None:
    rows = c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES
    assert {key: row.authority_role for key, row in rows.items()} == {
        "pack_admission": "producer_authority",
        "intake": "not_authoritative",
        "request": "not_authoritative",
        "classification_offer": "not_authoritative",
        "decision": "producer_authority",
        "certificate": "producer_authority",
        "certificate_revision": "producer_authority",
        "metrics_projection": "projection_only",
    }


def test_promotion_state_injection_cannot_change_persisted_safety_or_unsafe_count(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated_at = _NOW
    absent_fixture = _passing_fixture(tmp_path / "absent", evaluated_at=evaluated_at)
    absent = absent_fixture.service.compose_and_persist_attempt(
        intake=absent_fixture.intake,
        authorities=replace(absent_fixture.authorities, facet_denominator=None),
        context=_context(absent_fixture.intake.evaluation_input_refs[0].artifact_id),
        evaluated_at=evaluated_at,
    )
    core = absent.decision.safety
    _offer, _offer_ref, genuine = _verified_classification(
        absent_fixture,
        core,
        monkeypatch,
        promotion_safe=True,
    )
    public_copy = object.__new__(es.VerifiedNearMissClassification)
    for name in (
        "offer_ref",
        "validation_basis_ref",
        "promotion_safe_facet",
        "safety_semantic_hash",
    ):
        object.__setattr__(public_copy, name, getattr(genuine, name))
    object.__setattr__(public_copy, "_producer_token", None)
    object.__setattr__(public_copy, "_producer_fingerprint", None)
    forged = {
        "offer_ref": genuine.offer_ref,
        "validation_basis_ref": genuine.validation_basis_ref,
        "promotion_safe_facet": True,
        "safety_semantic_hash": core.safety_semantic_hash,
    }
    persisted_by_case = {"absent": (absent_fixture, absent)}
    for name, untrusted_classification in (
        ("public_copy", public_copy),
        ("forged", forged),
        ("genuine", None),
    ):
        fixture = _passing_fixture(tmp_path / name, evaluated_at=evaluated_at)
        selected_offer, _selected_offer_ref, selected_genuine = _verified_classification(
            fixture,
            core,
            monkeypatch,
            promotion_safe=True,
        )
        classification = selected_genuine if name == "genuine" else untrusted_classification
        persisted_by_case[name] = (
            fixture,
            fixture.service.compose_and_persist_attempt(
                intake=fixture.intake,
                authorities=replace(
                    fixture.authorities,
                    facet_denominator=None,
                    classification_offer=selected_offer,
                    classification=classification,  # type: ignore[arg-type]
                ),
                context=_context(fixture.intake.evaluation_input_refs[0].artifact_id),
                evaluated_at=evaluated_at,
            ),
        )

    observables = []
    for name, (fixture, persisted) in persisted_by_case.items():
        reduction = fixture.service.reduce_decisions(evidence=(persisted.owner_evidence,))
        observables.append(
            (
                persisted.decision.safety.status,
                persisted.decision.safety.blocker_codes,
                evaluation_safety_core_bytes(persisted.decision.safety),
                persisted.decision.safety.safety_semantic_hash,
                persisted.decision.decision_id,
                persisted.decision.safety.certificate_eligible,
                reduction.unsafe_attempt_blocked_count,
            )
        )
        if name != "genuine":
            assert persisted.decision.promotion_safe_facet is None
            assert not persisted.decision.near_miss
            assert reduction.near_miss_count == 0
            assert persisted.decision.decision_id in (reduction.unclassified_blocked_decision_ids)
        else:
            assert persisted.decision.promotion_safe_facet is True
            assert persisted.decision.near_miss
            assert reduction.near_miss_count == 1
            assert reduction.unclassified_blocked_decision_ids == ()

    assert len(set(observables)) == 1


def test_counter_reducer_reports_near_miss_and_unclassified_coverage_honestly(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluated_at = _NOW
    seed = _passing_fixture(tmp_path / "seed", evaluated_at=evaluated_at)
    seed_blocked = seed.service.compose_and_persist_attempt(
        intake=seed.intake,
        authorities=replace(seed.authorities, facet_denominator=None),
        context=_context(seed.intake.evaluation_input_refs[0].artifact_id),
        evaluated_at=evaluated_at,
    )

    def classified_attempt(path: str, promotion_safe: bool):
        fixture = _passing_fixture(tmp_path / path, evaluated_at=evaluated_at)
        offer, _offer_ref, classification = _verified_classification(
            fixture,
            seed_blocked.decision.safety,
            monkeypatch,
            promotion_safe=promotion_safe,
        )
        persisted = fixture.service.compose_and_persist_attempt(
            intake=fixture.intake,
            authorities=replace(
                fixture.authorities,
                facet_denominator=None,
                classification_offer=offer,
                classification=classification,  # type: ignore[arg-type]
            ),
            context=_context(fixture.intake.evaluation_input_refs[0].artifact_id),
            evaluated_at=evaluated_at,
        )
        return fixture, persisted, offer, classification

    (
        true_fixture,
        classified_true_attempt,
        true_offer,
        classified_true,
    ) = classified_attempt("classified-true", True)
    retry_authorities = replace(
        true_fixture.authorities,
        facet_denominator=None,
        classification_offer=true_offer,
        classification=classified_true,
    )
    persisted_retry = true_fixture.service.compose_and_persist_attempt(
        intake=true_fixture.intake,
        authorities=retry_authorities,
        context=_context(true_fixture.intake.evaluation_input_refs[0].artifact_id),
        evaluated_at=evaluated_at,
    )
    assert persisted_retry.decision_ref == classified_true_attempt.decision_ref
    retry_manifest = true_fixture.artifact_store.get_manifest(
        CoreArtifactID.model_validate(persisted_retry.decision_ref.artifact_id)
    )
    retry_event = from_canonical_bytes(
        true_fixture.artifact_store.get_bytes(
            CoreArtifactID.model_validate(retry_manifest.authority.diagnostic_event_ref)
        )
    )
    assert (
        len(
            true_fixture.service._event_log.list_events(  # noqa: SLF001
                event_id=retry_event["event_id"],
                limit=2,
            )
        )
        == 1
    )
    retry = true_fixture.service.reduce_decisions(
        evidence=(
            true_fixture.persisted.owner_evidence,
            classified_true_attempt.owner_evidence,
            persisted_retry.owner_evidence,
        )
    )
    decision_identity = c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES["decision"]
    selected_from_cas: set[str] = set()
    expected_decision_ids: set[str] = set()
    for artifact_id in true_fixture.artifact_store.iter_artifact_ids():
        manifest = true_fixture.artifact_store.get_manifest(artifact_id)
        schema = manifest.artifact_schema
        if (
            manifest.kind != decision_identity.kind
            or schema is None
            or schema.name != decision_identity.schema
            or schema.version != "1.0"
        ):
            continue
        selected_from_cas.add(str(artifact_id))
        expected_decision_ids.add(
            es.EvaluationSafetyDecisionEvent.model_validate(
                from_canonical_bytes(true_fixture.artifact_store.get_bytes(artifact_id))
            ).decision_id
        )
    assert {ref.artifact_id for ref in retry.selected_refs} == selected_from_cas
    assert {ref.artifact_id for ref in retry.reconciled_refs} == selected_from_cas
    selected_profiles = {
        (ref.artifact_id, ref.manifest_profile_sha256) for ref in retry.selected_refs
    }
    reconciled_profiles = {
        (ref.artifact_id, ref.manifest_profile_sha256) for ref in retry.reconciled_refs
    }
    assert len(retry.selected_refs) == len(selected_profiles)
    assert len(retry.reconciled_refs) == len(reconciled_profiles)
    assert selected_profiles == reconciled_profiles
    assert set(retry.denominator_decision_ids) == expected_decision_ids
    assert true_fixture.persisted.decision_ref in retry.selected_refs
    assert true_fixture.persisted.decision_ref in retry.reconciled_refs
    assert true_fixture.persisted.decision.decision_id in retry.denominator_decision_ids

    assert retry.unsafe_attempt_blocked_count == 1
    assert retry.near_miss_count == 1
    assert retry.near_miss_classification_status == "complete"

    false_fixture, classified_false_attempt, _false_offer, _classified_false = classified_attempt(
        "classified-false", False
    )
    classified_false_reduction = false_fixture.service.reduce_decisions(
        evidence=(
            false_fixture.persisted.owner_evidence,
            classified_false_attempt.owner_evidence,
        )
    )
    assert classified_false_reduction.unsafe_attempt_blocked_count == 1
    assert classified_false_reduction.near_miss_count == 0
    assert classified_false_reduction.near_miss_classification_status == "complete"

    identity = c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES["decision"]
    malformed_ref = true_fixture.artifact_store.put_json(
        {"decision_id": classified_true_attempt.decision.decision_id},
        opts=PutOptions(
            kind=identity.kind,
            media_type="application/json",
            schema=SchemaInfo(name=identity.schema, version="1.0"),
        ),
    )
    mixed = true_fixture.service.reduce_decisions(
        evidence=(
            true_fixture.persisted.owner_evidence,
            classified_true_attempt.owner_evidence,
        )
    )
    assert len(mixed.unreconciled_refs) == 1
    assert mixed.unreconciled_refs[0].artifact_id == str(malformed_ref.artifact_id)
    assert mixed.reconciliation_status == "not_established"
    assert mixed.near_miss_classification_status == "not_established"

    original_log = false_fixture.service._event_log  # noqa: SLF001

    class MutatedEventLog:
        def list_events(self, **values: object) -> list[object]:
            rows = original_log.list_events(**values)
            return [
                replace(
                    row,
                    event=row.event.model_copy(update={"trace_id": "trace-event-substituted"}),
                )
                if row.event.payload_ref == classified_false_attempt.decision_ref.artifact_id
                else row
                for row in rows
            ]

    mutated_service = EvaluationSafetyPersistenceService(
        artifact_store=false_fixture.artifact_store,
        event_log=MutatedEventLog(),
    )
    event_mutated = mutated_service.reduce_decisions(
        evidence=(
            false_fixture.persisted.owner_evidence,
            classified_false_attempt.owner_evidence,
        )
    )
    assert tuple(ref.artifact_id for ref in event_mutated.unreconciled_refs) == (
        classified_false_attempt.decision_ref.artifact_id,
    )
    assert event_mutated.near_miss_classification_status == "not_established"

    conflict_fixture = _passing_fixture(tmp_path / "conflict", evaluated_at=evaluated_at)
    conflict_offer, conflict_offer_ref, conflict_true_classification = _verified_classification(
        conflict_fixture,
        seed_blocked.decision.safety,
        monkeypatch,
        promotion_safe=True,
    )
    conflicting_offer, conflicting_offer_ref, conflict_false_classification = (
        _verified_classification(
            conflict_fixture,
            seed_blocked.decision.safety,
            monkeypatch,
            promotion_safe=False,
        )
    )
    assert conflicting_offer == conflict_offer
    assert conflicting_offer_ref == conflict_offer_ref
    conflict_true = conflict_fixture.service.compose_and_persist_attempt(
        intake=conflict_fixture.intake,
        authorities=replace(
            conflict_fixture.authorities,
            facet_denominator=None,
            classification_offer=conflict_offer,
            classification=conflict_true_classification,
        ),
        context=_context(conflict_fixture.intake.evaluation_input_refs[0].artifact_id),
        evaluated_at=evaluated_at,
    )
    conflict_false = conflict_fixture.service.compose_and_persist_attempt(
        intake=conflict_fixture.intake,
        authorities=replace(
            conflict_fixture.authorities,
            facet_denominator=None,
            classification_offer=conflict_offer,
            classification=conflict_false_classification,
        ),
        context=_context(conflict_fixture.intake.evaluation_input_refs[0].artifact_id),
        evaluated_at=evaluated_at,
    )
    conflict = conflict_fixture.service.reduce_decisions(
        evidence=(
            conflict_fixture.persisted.owner_evidence,
            conflict_true.owner_evidence,
            conflict_false.owner_evidence,
        )
    )
    assert set(conflict.conflicting_refs) == {
        conflict_true.decision_ref,
        conflict_false.decision_ref,
    }
    assert conflict.reconciliation_status == "not_established"
    assert conflict.near_miss_classification_status == "not_established"
    assert conflict_true.decision.decision_id not in conflict.denominator_decision_ids


def test_reducer_does_not_retain_decision_when_event_manifest_disappears_after_reconcile(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, artifact_store = _service(tmp_path)
    core, source_ref = _blocked_core(artifact_store)
    persisted = service.persist_decision(
        core=core,
        classification=None,
        context=_context(source_ref.artifact_id),
    )
    original_reconcile = c02.reconcile_authority_ref
    removed_manifest_paths: list[Path] = []

    def reconcile_then_remove_event(**values: object):
        report = original_reconcile(**values)
        cas_ref = values["cas_ref"]
        decision_manifest = read_core_manifest_profile(artifact_store, cas_ref)[0]
        authority = decision_manifest.authority
        assert authority is not None
        selected_event_ref = c02.resolve_authority_diagnostic_event_ref(
            artifact_store,
            authority,
        )
        event_manifest_path = artifact_store._member_path(  # noqa: SLF001
            selected_event_ref.artifact_id,
            "manifest",
            selected_event_ref.manifest_profile_sha256,
        )
        event_manifest_path.unlink()
        removed_manifest_paths.append(event_manifest_path)
        return report

    monkeypatch.setattr(c02, "reconcile_authority_ref", reconcile_then_remove_event)
    evidence = EvaluationSafetyDecisionEvidence(
        decision_ref=persisted.decision_ref,
        decision=persisted.decision,
        classification=None,
    )
    reduction = service.reduce_decisions(evidence=(evidence,))

    assert len(removed_manifest_paths) == 1
    assert not removed_manifest_paths[0].exists()
    assert reduction.selected_refs == (persisted.decision_ref,)
    assert reduction.reconciled_refs == ()
    assert reduction.unreconciled_refs == (persisted.decision_ref,)
    assert reduction.denominator_decision_ids == ()
    assert reduction.unsafe_attempt_blocked_count == 0
    assert reduction.source_event_refs == ()
    assert reduction.reconciliation_status == "not_established"


def test_reducer_excludes_late_nonpass_report_from_mixed_outcome(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, artifact_store = _service(tmp_path)
    good_core, good_source_ref = _blocked_core(
        artifact_store,
        input_value="good decision input",
        attempt_id="attempt-c02-good",
    )
    bad_core, bad_source_ref = _blocked_core(
        artifact_store,
        input_value="late failing decision input",
        attempt_id="attempt-c02-late-failure",
    )
    good = service.persist_decision(
        core=good_core,
        classification=None,
        context=_context(good_source_ref.artifact_id),
    )
    bad = service.persist_decision(
        core=bad_core,
        classification=None,
        context=_context(bad_source_ref.artifact_id),
    )
    assert good.decision_ref != bad.decision_ref

    original_reconcile = c02.reconcile_authority_ref

    def reconcile_then_mark_one_not_established(**values: object):
        report = original_reconcile(**values)
        cas_ref = values["cas_ref"]
        if str(cas_ref.artifact_id) == bad.decision_ref.artifact_id:
            return replace(report, status="not_established")
        return report

    monkeypatch.setattr(c02, "reconcile_authority_ref", reconcile_then_mark_one_not_established)
    evidence = tuple(
        EvaluationSafetyDecisionEvidence(
            decision_ref=decision.decision_ref,
            decision=decision.decision,
            classification=None,
        )
        for decision in (good, bad)
    )
    reduction = service.reduce_decisions(
        evidence=evidence,
    )

    assert set(reduction.selected_refs) == {good.decision_ref, bad.decision_ref}
    assert reduction.reconciled_refs == (good.decision_ref,)
    assert reduction.unreconciled_refs == (bad.decision_ref,)
    assert reduction.denominator_decision_ids == (good.decision.decision_id,)
    assert reduction.unsafe_attempt_blocked_count == 1
    assert reduction.near_miss_count == 0
    assert reduction.unclassified_blocked_decision_ids == (good.decision.decision_id,)
    assert reduction.source_event_refs == (good.diagnostic_event_ref,)
    assert reduction.reconciliation_status == "not_established"


def test_counter_reducer_keeps_same_bytes_distinct_profiles_in_denominator(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _passing_fixture(tmp_path)
    decision_ref = fixture.persisted.decision_ref
    typed_id = CoreArtifactID.model_validate(decision_ref.artifact_id)
    raw = fixture.artifact_store.get_bytes(decision_ref.artifact_id)
    original_core_ref = CoreArtifactRef(
        artifact_id=typed_id,
        kind=decision_ref.artifact_type,
        media_type="application/json",
        manifest_profile_sha256=decision_ref.manifest_profile_sha256,
    )
    original_manifest = read_core_manifest_profile(
        fixture.artifact_store,
        original_core_ref,
    )[0]

    lifecycle = fixture.artifact_store._manifests  # noqa: SLF001
    original_build = lifecycle.build

    def build_with_original_timestamp(**values: object):
        values["created_at"] = original_manifest.created_at
        return original_build(**values)

    monkeypatch.setattr(lifecycle, "build", build_with_original_timestamp)
    sibling_ref = fixture.artifact_store.put_json(
        from_canonical_bytes(raw),
        PutOptions(
            kind=original_manifest.kind,
            media_type=original_manifest.media_type,
            schema=original_manifest.artifact_schema,
            producer=original_manifest.producer,
            env=EnvInfo(
                python="3.12-profile-sibling",
                platform="profile-sibling",
                deps_lock_hash="a" * 64,
            ),
            inputs=original_manifest.inputs,
            canon=original_manifest.canon,
            governance=original_manifest.governance,
            tenant_context=original_manifest.tenant_context,
            same_input_closure=original_manifest.same_input_closure,
            authority=original_manifest.authority,
            warnings=original_manifest.warnings,
        ),
        return_selected_profile=True,
    )
    assert sibling_ref.artifact_id == typed_id
    assert sibling_ref.manifest_profile_sha256 != decision_ref.manifest_profile_sha256
    original_identity = (
        decision_ref.artifact_id,
        decision_ref.manifest_profile_sha256,
    )
    sibling_identity = (
        str(sibling_ref.artifact_id),
        sibling_ref.manifest_profile_sha256,
    )

    reduction = fixture.service.reduce_decisions(evidence=(fixture.persisted.owner_evidence,))

    assert {
        (str(ref.artifact_id), ref.manifest_profile_sha256) for ref in reduction.selected_refs
    } == {
        original_identity,
        sibling_identity,
    }
    assert {
        (str(ref.artifact_id), ref.manifest_profile_sha256) for ref in reduction.reconciled_refs
    } == {original_identity}
    assert {
        (str(ref.artifact_id), ref.manifest_profile_sha256) for ref in reduction.unreconciled_refs
    } == {sibling_identity}
    assert reduction.reconciliation_status == "not_established"


def test_decision_reducer_ignores_profileless_non_target_artifact(tmp_path) -> None:
    service, artifact_store = _service(tmp_path)
    core, source_ref = _blocked_core(artifact_store)
    persisted = service.persist_decision(
        core=core,
        classification=None,
        context=_context(source_ref.artifact_id),
    )
    unrelated = artifact_store.put_bytes(
        b"not a Core JSON artifact",
        PutOptions(
            kind="chronology.open_world_risk_verifier",
            media_type="text/plain",
        ),
    )
    unrelated_manifest = artifact_store.get_manifest(unrelated.artifact_id)
    assert unrelated_manifest.canon is None
    assert unrelated_manifest.artifact_schema is None

    evidence = EvaluationSafetyDecisionEvidence(
        decision_ref=persisted.decision_ref,
        decision=persisted.decision,
        classification=None,
    )
    reduction = service.reduce_decisions(evidence=(evidence,))

    assert persisted.decision_ref in reduction.selected_refs
    assert persisted.decision_ref in reduction.reconciled_refs
    assert all(ref.artifact_id != str(unrelated.artifact_id) for ref in reduction.selected_refs)


@pytest.mark.parametrize(
    ("media_type", "schema"),
    [
        ("application/json", None),
        ("application/json", SchemaInfo(name="other.schema", version="1.0")),
        ("text/plain", SchemaInfo(name="eval.safety.decision", version="1.0")),
    ],
)
def test_decision_reducer_refuses_malformed_target_view_even_if_sibling_is_valid(
    tmp_path,
    media_type: str,
    schema: SchemaInfo | None,
) -> None:
    source_service, artifact_store = _unowned_service(tmp_path / "source")
    core, source_ref = _blocked_core(artifact_store)
    persisted = source_service.persist_decision(
        core=core,
        classification=None,
        context=_context(source_ref.artifact_id),
    )
    identity = c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES["decision"]
    destination, destination_service = _import_chain_with_decision_overlay(
        source=artifact_store,
        source_service=source_service,
        persisted=persisted,
        target=tmp_path / "destination",
        options=PutOptions(kind=identity.kind, media_type=media_type, schema=schema),
    )
    assert destination.get_manifest(persisted.decision_ref.artifact_id).kind == identity.kind
    evidence = EvaluationSafetyDecisionEvidence(
        decision_ref=persisted.decision_ref,
        decision=persisted.decision,
        classification=None,
    )

    with pytest.raises(ValueError, match="eval_safety_selection_not_established"):
        destination_service.reduce_decisions(evidence=(evidence,))


@pytest.mark.parametrize("snapshot_state", ["absent", "UNRUN", "fail"])
def test_decision_reducer_requires_a_passed_all_view_inventory(
    tmp_path,
    snapshot_state: str,
) -> None:
    service, artifact_store = _service(tmp_path)
    core, source_ref = _blocked_core(artifact_store)
    persisted = service.persist_decision(
        core=core,
        classification=None,
        context=_context(source_ref.artifact_id),
    )

    evidence = EvaluationSafetyDecisionEvidence(
        decision_ref=persisted.decision_ref,
        decision=persisted.decision,
        classification=None,
    )

    class LimitedStore:
        def __getattr__(self, name: str) -> object:
            if name == "manifest_inventory_snapshot":
                raise AttributeError(name)
            if name == "inventory_snapshot" and snapshot_state == "absent":
                raise AttributeError(name)
            return getattr(artifact_store, name)

        if snapshot_state != "absent":

            def inventory_snapshot(self) -> object:
                return SimpleNamespace(verdict=snapshot_state, entries=(), reason="fixture")

    limited_service = EvaluationSafetyPersistenceService(
        artifact_store=LimitedStore(),
        event_log=service._event_log,  # noqa: SLF001
    )

    with pytest.raises(ValueError, match="eval_safety_selection_not_established"):
        limited_service.reduce_decisions(evidence=(evidence,))


def test_decision_reducer_refuses_conflicting_receipts_for_one_profile(
    tmp_path,
) -> None:
    service, artifact_store = _service(tmp_path)
    core, source_ref = _blocked_core(artifact_store)
    persisted = service.persist_decision(
        core=core,
        classification=None,
        context=_context(source_ref.artifact_id),
    )
    evidence = EvaluationSafetyDecisionEvidence(
        decision_ref=persisted.decision_ref,
        decision=persisted.decision,
        classification=None,
    )
    kind = c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES["decision"].kind
    snapshot = artifact_store.manifest_inventory_snapshot(kind=kind)
    target_entry = next(entry for entry in snapshot.entries if entry.manifest.kind == kind)
    contradictory_entry = replace(
        target_entry,
        manifest_sha256="sha256:" + "0" * 64,
    )

    class ContradictoryInventoryStore:
        def __getattr__(self, name: str) -> object:
            return getattr(artifact_store, name)

        def manifest_inventory_snapshot(self, *, kind: str) -> object:
            assert kind == c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES["decision"].kind
            return replace(
                snapshot,
                entries=(*snapshot.entries, contradictory_entry),
            )

    contradictory_service = EvaluationSafetyPersistenceService(
        artifact_store=ContradictoryInventoryStore(),
        event_log=service._event_log,  # noqa: SLF001
    )

    with pytest.raises(ValueError, match="eval_safety_selection_not_established"):
        contradictory_service.reduce_decisions(evidence=(evidence,))


def test_decision_reducer_reads_selected_payloads_without_streaming_non_target_blobs(
    tmp_path,
) -> None:
    """Manifest selection scopes I/O; reducer still verifies the actual decision bytes."""
    service, artifact_store = _service(tmp_path)
    core, source_ref = _blocked_core(artifact_store)
    persisted = service.persist_decision(
        core=core,
        classification=None,
        context=_context(source_ref.artifact_id),
    )
    evidence = EvaluationSafetyDecisionEvidence(
        decision_ref=persisted.decision_ref,
        decision=persisted.decision,
        classification=None,
    )
    unrelated = artifact_store.put_bytes(
        b"X" * (8 * 1024 * 1024),
        PutOptions(kind="test.unrelated.large", media_type="application/octet-stream"),
    )
    artifact_store._member_path(unrelated.artifact_id, "blob", None).write_bytes(
        b"corrupt unrelated blob"
    )

    class ManifestOnlyStore:
        def __init__(self) -> None:
            self.selected_kinds: list[str] = []
            self.read_payload_ids: list[str] = []

        def __getattr__(self, name: str) -> object:
            if name == "inventory_snapshot":
                raise AssertionError("full inventory would stream unrelated payloads")
            return getattr(artifact_store, name)

        def manifest_inventory_snapshot(self, *, kind: str) -> object:
            self.selected_kinds.append(kind)
            return artifact_store.manifest_inventory_snapshot(kind=kind)

        def get_bytes(self, selector: object) -> bytes:
            artifact_id = (
                selector.artifact_id
                if isinstance(selector, CoreArtifactRef)
                else CoreArtifactID.model_validate(selector)
            )
            self.read_payload_ids.append(str(artifact_id))
            return artifact_store.get_bytes(selector)

    selected_store = ManifestOnlyStore()
    selected_service = EvaluationSafetyPersistenceService(
        artifact_store=selected_store,
        event_log=service._event_log,  # noqa: SLF001
    )

    reduction = selected_service.reduce_decisions(evidence=(evidence,))

    assert selected_store.selected_kinds == [
        c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES["decision"].kind
    ]
    assert persisted.decision_ref.artifact_id in selected_store.read_payload_ids
    assert str(unrelated.artifact_id) not in selected_store.read_payload_ids
    assert persisted.decision_ref in reduction.selected_refs
    assert persisted.decision_ref in reduction.reconciled_refs
    assert reduction.reconciliation_status == "complete"


def test_decision_reducer_keeps_full_inventory_fallback_for_existing_stores(
    tmp_path,
) -> None:
    """An older store lacking the optional metadata port retains full verification."""
    service, artifact_store = _service(tmp_path)
    core, source_ref = _blocked_core(artifact_store)
    persisted = service.persist_decision(
        core=core,
        classification=None,
        context=_context(source_ref.artifact_id),
    )
    evidence = EvaluationSafetyDecisionEvidence(
        decision_ref=persisted.decision_ref,
        decision=persisted.decision,
        classification=None,
    )

    class FullInventoryOnlyStore:
        def __init__(self) -> None:
            self.inventory_calls = 0

        def __getattr__(self, name: str) -> object:
            if name == "manifest_inventory_snapshot":
                raise AttributeError(name)
            return getattr(artifact_store, name)

        def inventory_snapshot(self) -> object:
            self.inventory_calls += 1
            return artifact_store.inventory_snapshot()

    old_store = FullInventoryOnlyStore()
    old_service = EvaluationSafetyPersistenceService(
        artifact_store=old_store,
        event_log=service._event_log,  # noqa: SLF001
    )

    reduction = old_service.reduce_decisions(evidence=(evidence,))

    assert old_store.inventory_calls == 1
    assert persisted.decision_ref in reduction.reconciled_refs
    assert reduction.reconciliation_status == "complete"


def test_decision_reducer_refuses_manifest_bytes_changed_after_metadata_snapshot(
    tmp_path,
) -> None:
    """The consumer binds the snapshot's exact raw manifest bytes to its selected view."""
    service, artifact_store = _service(tmp_path)
    core, source_ref = _blocked_core(artifact_store)
    persisted = service.persist_decision(
        core=core,
        classification=None,
        context=_context(source_ref.artifact_id),
    )
    evidence = EvaluationSafetyDecisionEvidence(
        decision_ref=persisted.decision_ref,
        decision=persisted.decision,
        classification=None,
    )

    class ChangedManifestAfterSnapshotStore:
        def __getattr__(self, name: str) -> object:
            return getattr(artifact_store, name)

        def manifest_inventory_snapshot(self, *, kind: str) -> object:
            snapshot = artifact_store.manifest_inventory_snapshot(kind=kind)
            target = next(entry for entry in snapshot.entries if entry.manifest.kind == kind)
            selected_ref = artifact_ref_for_manifest(target.manifest)
            manifest_path = artifact_store._member_path(  # noqa: SLF001
                target.manifest.artifact_id,
                "manifest",
                selected_ref.manifest_profile_sha256,
            )
            manifest_path.write_bytes(b" " + manifest_path.read_bytes())
            return snapshot

    changed_service = EvaluationSafetyPersistenceService(
        artifact_store=ChangedManifestAfterSnapshotStore(),
        event_log=service._event_log,  # noqa: SLF001
    )

    with pytest.raises(ValueError, match="eval_safety_selection_not_established"):
        changed_service.reduce_decisions(evidence=(evidence,))


def test_decision_reducer_finds_target_profile_when_default_view_is_non_target(
    tmp_path,
) -> None:
    source_service, artifact_store = _unowned_service(tmp_path / "source")
    core, source_ref = _blocked_core(artifact_store)
    persisted = source_service.persist_decision(
        core=core,
        classification=None,
        context=_context(source_ref.artifact_id),
    )
    identity = c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES["decision"]
    destination, destination_service = _import_chain_with_decision_overlay(
        source=artifact_store,
        source_service=source_service,
        persisted=persisted,
        target=tmp_path / "destination",
        options=PutOptions(kind="test.unrelated.same-bytes", media_type="text/plain"),
    )
    snapshot = destination.inventory_snapshot()
    matching_views = tuple(
        entry
        for entry in snapshot.entries
        if str(entry.manifest.artifact_id) == persisted.decision_ref.artifact_id
    )
    assert snapshot.verdict == "pass"
    assert destination.get_manifest(persisted.decision_ref.artifact_id).kind == (
        "test.unrelated.same-bytes"
    )
    assert any(entry.manifest.kind == identity.kind for entry in matching_views)
    evidence = EvaluationSafetyDecisionEvidence(
        decision_ref=persisted.decision_ref,
        decision=persisted.decision,
        classification=None,
    )

    reduction = destination_service.reduce_decisions(evidence=(evidence,))

    assert persisted.decision_ref in reduction.selected_refs
    assert persisted.decision_ref in reduction.reconciled_refs


def test_revision_replay_finds_selected_revocation_when_default_view_is_sibling(
    tmp_path,
) -> None:
    fixture = _passing_fixture(tmp_path / "source", unowned=True)
    issue_node = fixture.persisted.revision_nodes[0]
    assert fixture.persisted.certificate_ref is not None
    cause_ref = _ref("sha256:" + "f" * 64, "test.revision-cause")
    effective_at = fixture.evaluated_at + timedelta(seconds=10)
    fixture.cause_bindings[(cause_ref.artifact_id, cause_ref.content_hash)] = {
        "subject_refs": (issue_node.revision_ref, fixture.persisted.certificate_ref),
        "subject_purpose": "certificate_revision_revoke",
        "subject_effective_at": effective_at,
    }
    revoked_nodes = fixture.service.persist_revision_chain(
        revisions=(
            issue_node.revision,
            es.EvalSafetyCertificateRevision.transition(
                revision_lineage_id=issue_node.revision.revision_lineage_id,
                predecessor_ref=issue_node.revision_ref,
                action="revoke",
                certificate_ref=fixture.persisted.certificate_ref,
                verified_cause_ref=cause_ref,
                cause_resolver=fixture.authority_resolver,
                effective_at=effective_at,
            ),
        ),
        cause_resolver=fixture.authority_resolver,
        context=_context(str(fixture.source_ref.artifact_id)),
    )
    revoked_node = revoked_nodes[-1]
    revision_identity = c02.EVALUATION_SAFETY_ARTIFACT_IDENTITIES["certificate_revision"]
    destination, destination_service = _import_chain_with_artifact_overlay(
        source=fixture.artifact_store,
        source_service=fixture.service,
        artifact_ref=revoked_node.revision_ref,
        target=tmp_path / "destination",
        options=PutOptions(kind="test.unrelated.same-bytes", media_type="text/plain"),
    )

    assert destination.get_manifest(revoked_node.revision_ref.artifact_id).kind == (
        "test.unrelated.same-bytes"
    )
    certificate = destination_service._read_model(  # noqa: SLF001
        fixture.persisted.certificate_ref,
        key="certificate",
        model_type=EvalSafetyCertificate,
    )
    nodes = destination_service._complete_revision_nodes(  # noqa: SLF001
        certificate
    )

    assert any(
        node.revision.action == "revoke"
        and node.revision_ref == revoked_node.revision_ref
        and node.revision_ref.artifact_type == revision_identity.kind
        for node in nodes
    )


def _import_chain_with_decision_overlay(
    *,
    source: FileSystemCAS,
    source_service: EvaluationSafetyPersistenceService,
    persisted,
    target: Path,
    options: PutOptions,
) -> tuple[FileSystemCAS, EvaluationSafetyPersistenceService]:
    """Copy a decision chain behind an alternate default manifest view."""
    return _import_chain_with_artifact_overlay(
        source=source,
        source_service=source_service,
        artifact_ref=persisted.decision_ref,
        target=target,
        options=options,
    )


def _import_chain_with_artifact_overlay(
    *,
    source: FileSystemCAS,
    source_service: EvaluationSafetyPersistenceService,
    artifact_ref: ArtifactRef | CoreArtifactRef,
    target: Path,
    options: PutOptions,
) -> tuple[FileSystemCAS, EvaluationSafetyPersistenceService]:
    """Copy an artifact chain behind an alternate default manifest view."""
    source_snapshot = source.inventory_snapshot()
    assert source_snapshot.verdict == "pass"
    package = source.export_subgraph(
        [
            ref
            for entry in source_snapshot.entries
            for ref in (entry.artifact_ref, artifact_ref_for_manifest(entry.manifest))
        ],
        target / "all-views",
        compress=False,
    )
    destination = FileSystemCAS(target / "cas")
    artifact_id = CoreArtifactID.model_validate(artifact_ref.artifact_id)
    overlay = destination.put_bytes(source.get_bytes(artifact_id), options)
    assert overlay.artifact_id == artifact_id
    destination.import_subgraph(package.output_path, verify_integrity=True)
    destination_service = EvaluationSafetyPersistenceService(
        artifact_store=destination,
        event_log=source_service._event_log,  # noqa: SLF001
    )
    return destination, destination_service


class _UnusedAuthorityResolver:
    def resolve(self, artifact_ref):
        raise AssertionError(f"unexpected authority resolution: {artifact_ref}")


class _UnusedAppointmentResolver:
    def resolve(self, appointment_ref):
        raise AssertionError(f"unexpected appointment resolution: {appointment_ref}")


class _EmptyVerifierRegistry:
    def resolve(self, evidence_contract_id: str):
        del evidence_contract_id
        return None


class _BlockedAuthorityResolver:
    def resolve(self, artifact_ref):
        return EvalSafetyAuthorityResolution(
            status="blocked",
            artifact_ref=artifact_ref,
            blocker_codes=("polisyos.eval_safety.authority_unresolved@1.0.0",),
            predicate_provenance=("not_established",),
            resolved_at=_NOW,
        )


class _BlockedAppointmentResolver:
    def resolve(self, appointment_ref):
        return EvalSafetyAppointmentResolution(
            status="blocked",
            appointment_ref=appointment_ref,
            appointment=None,
            blocker_codes=("polisyos.eval_safety.verifier_unappointed@1.0.0",),
            predicate_provenance=("not_established",),
            verified_at=_NOW,
        )


def test_blocked_non_simulation_persists_ordered_chain_without_certificate(tmp_path) -> None:
    service, artifact_store = _service(tmp_path)
    source = artifact_store.put_json(
        {"input": "real-world"},
        opts=PutOptions(kind="test.eval-input", media_type="application/json"),
    )
    source_ref = _ref(str(source.artifact_id), "test.eval-input")
    basis_ref_seed = _ref("sha256:" + "a" * 64, "test.mode-basis")
    producer_ref = _ref("sha256:" + "b" * 64, "test.basis-producer")
    verifier_ref = _ref("sha256:" + "c" * 64, "test.basis-verifier")
    basis_requirement = EvalSafetyRequirement(
        requirement_id="unseen.minimum@1.0.0",
        evidence_contract_id="unseen.minimum.evidence@1.0.0",
        authority_purpose="attempted_evaluation_safety",
        applicability_scope=EvalSafetyAllApplicability(),
        warning_expires_after=None,
    )
    basis = EvalSafetyModeBasis.build(
        schema_version="policyos.eval-safety.mode-basis.v1",
        rule_version="eval-safety-rule-v1",
        profiles=(EvalSafetyModeProfile(mode="field_pilot", all_of=(basis_requirement,)),),
        producer_authority_ref=producer_ref,
        verifier_receipt_ref=verifier_ref,
        valid_from=_NOW,
        valid_until=None,
    )
    basis_ref = basis_ref_seed.model_copy(update={"content_hash": basis.content_hash})
    registry_ref = _ref("sha256:" + "d" * 64, "test.facet-registry")
    denominator_ref = _ref("sha256:" + "e" * 64, "test.facet-denominator")
    facet_source_ref = _ref("sha256:" + "f" * 64, "test.facet-source")
    pack_requirement = EvalSafetyRequirement(
        requirement_id="unseen.domain.guard@1.0.0",
        evidence_contract_id="unseen.domain.guard.evidence@1.0.0",
        authority_purpose="attempted_evaluation_safety",
        applicability_scope=EvalSafetyFacetApplicability(
            semantic_facet_registry_ref=registry_ref,
            semantic_facet_denominator_receipt_ref=denominator_ref,
            all_of=(
                EvalSafetyFacetValueRequirement(
                    facet_id="unseen.domain.facet@1.0.0",
                    source_binding_ref=facet_source_ref,
                    expected_semantic_value_hash="sha256:" + "1" * 64,
                ),
            ),
        ),
        warning_expires_after=None,
    )
    pack = DomainEvalSafetyPack.build(
        schema_version="policyos.eval-safety.domain-pack.v1",
        rule_version="eval-safety-rule-v1",
        pack_component_id=ProducerInfo(
            component="unseen.domain.pack@1.0.0",
            version="1.0.0",
        ).component,
        source_pack_ref=_ref("sha256:" + "2" * 64, "test.source-pack"),
        mode_basis_ref=basis_ref,
        semantic_facet_registry_ref=registry_ref,
        semantic_facet_denominator_receipt_ref=denominator_ref,
        verifier_appointment_refs=(_ref("sha256:" + "7" * 64, "test.verifier-appointment"),),
        profiles=(EvalSafetyModeProfile(mode="field_pilot", all_of=(pack_requirement,)),),
        valid_from=_NOW,
        valid_until=None,
    )
    pack_ref = _ref("sha256:" + "6" * 64, "test.domain-pack").model_copy(
        update={"content_hash": pack.content_hash}
    )
    intake = EvaluationAttemptIntake(
        attempt_id="attempt-c02-blocked-chain",
        evaluator_owner_id=ProducerInfo(
            component="polisyos.runtime.test.evaluator@1.0.0",
            version="1.0.0",
        ).component,
        design_problem_ref="sha256:" + "0" * 64,
        candidate_ref=_ref("sha256:" + "3" * 64, "test.candidate"),
        world_model_record_ref=_ref("sha256:" + "4" * 64, "test.world-model"),
        requested_mode_token="field_pilot",  # noqa: S106 - evaluation mode, not a secret.
        mode_resolution=resolve_evaluation_mode("field_pilot"),
        domain_hint="unseen-domain",
        domain_pack_ref=pack_ref,
        target_population_scope_ref=_ref("sha256:" + "5" * 64, "test.population"),
        evaluation_input_refs=(source_ref,),
        evaluation_input_provenance=(
            EvaluationInputProvenance(
                input_ref=source_ref,
                input_class="real_world",
                predicate_provenance="independently_reconciled",
            ),
        ),
        evidence_refs=(),
        requested_at=_NOW,
        intended_start_at=_NOW,
        requested_rule_version="eval-safety-rule-v1",
        external_executor_identity_ref=None,
    )
    authorities = EvaluationSafetyAttemptAuthorities(
        mode_basis_ref=basis_ref,
        mode_basis=basis,
        pack_ref=pack_ref,
        pack=pack,
        semantic_facet_denominator_receipt_ref=(pack.semantic_facet_denominator_receipt_ref),
        facet_registry=None,
        facet_denominator=None,
        authority_resolver=_BlockedAuthorityResolver(),
        appointment_resolver=_BlockedAppointmentResolver(),
        verifier_registry=_EmptyVerifierRegistry(),
        evidence=(),
        classification_offer=None,
        classification=None,
        certificate_issue_cause_ref=None,
    )
    persisted = service.compose_and_persist_attempt(
        intake=intake,
        authorities=authorities,
        context=_context(source_ref.artifact_id),
        evaluated_at=_NOW,
    )

    assert persisted.request_ref is not None
    assert persisted.pack_admission_ref is not None
    assert persisted.decision.safety.status == "blocked"
    assert persisted.certificate_ref is None
    assert persisted.revision_nodes == ()
    replayed = service.reconcile_persisted_attempt(
        material=EvaluationSafetyReplayMaterial(
            intake_ref=persisted.intake_ref,
            request_ref=persisted.request_ref,
            mode_basis_ref=basis_ref,
            mode_basis=basis,
            pack_ref=pack_ref,
            pack=pack,
            facet_registry=None,
            facet_denominator=None,
            authority_resolver=authorities.authority_resolver,
            appointment_resolver=authorities.appointment_resolver,
            verifier_registry=authorities.verifier_registry,
            evidence=(),
            classification=None,
            decision_ref=persisted.decision_ref,
            certificate_ref=None,
            revision_nodes=(),
            decision_evaluated_at=_NOW,
            revalidated_at=_NOW,
        )
    )
    assert replayed is not None
    assert replayed.decision == persisted.decision


def test_invalid_mode_persists_intake_and_typed_block_without_request(tmp_path) -> None:
    service, artifact_store = _service(tmp_path)
    source = artifact_store.put_json(
        {"input": "real-world"},
        opts=PutOptions(kind="test.eval-input", media_type="application/json"),
    )
    source_ref = _ref(str(source.artifact_id), "test.eval-input")
    intake = EvaluationAttemptIntake(
        attempt_id="attempt-c02-invalid-mode",
        evaluator_owner_id=ProducerInfo(
            component="polisyos.runtime.test.evaluator@1.0.0",
            version="1.0.0",
        ).component,
        design_problem_ref="sha256:" + "0" * 64,
        candidate_ref=_ref("sha256:" + "3" * 64, "test.candidate"),
        world_model_record_ref=_ref("sha256:" + "4" * 64, "test.world-model"),
        requested_mode_token=None,
        mode_resolution=resolve_evaluation_mode(None),
        domain_hint="unseen-domain",
        domain_pack_ref=None,
        target_population_scope_ref=_ref("sha256:" + "5" * 64, "test.population"),
        evaluation_input_refs=(source_ref,),
        evaluation_input_provenance=(
            EvaluationInputProvenance(
                input_ref=source_ref,
                input_class="real_world",
                predicate_provenance="independently_reconciled",
            ),
        ),
        evidence_refs=(),
        requested_at=_NOW,
        intended_start_at=_NOW,
        requested_rule_version=None,
        external_executor_identity_ref=None,
    )
    persisted = service.compose_and_persist_attempt(
        intake=intake,
        authorities=EvaluationSafetyAttemptAuthorities(
            mode_basis_ref=None,
            mode_basis=None,
            pack_ref=None,
            pack=None,
            semantic_facet_denominator_receipt_ref=None,
            facet_registry=None,
            facet_denominator=None,
            authority_resolver=_UnusedAuthorityResolver(),
            appointment_resolver=_UnusedAppointmentResolver(),
            verifier_registry=_EmptyVerifierRegistry(),
            evidence=(),
            classification_offer=None,
            classification=None,
            certificate_issue_cause_ref=None,
        ),
        context=_context(source_ref.artifact_id),
        evaluated_at=_NOW,
    )

    assert persisted.request_ref is None
    assert persisted.certificate_ref is None
    assert persisted.revision_nodes == ()
    assert persisted.decision.safety.status == "blocked"
    assert "polisyos.eval_safety.evaluation_mode_missing@1.0.0" in (
        persisted.decision.safety.blocker_codes
    )

    material = EvaluationSafetyReplayMaterial(
        intake_ref=persisted.intake_ref,
        request_ref=None,
        mode_basis_ref=None,
        mode_basis=None,
        pack_ref=None,
        pack=None,
        facet_registry=None,
        facet_denominator=None,
        authority_resolver=_UnusedAuthorityResolver(),
        appointment_resolver=_UnusedAppointmentResolver(),
        verifier_registry=_EmptyVerifierRegistry(),
        evidence=(),
        classification=None,
        decision_ref=persisted.decision_ref,
        certificate_ref=None,
        revision_nodes=(),
        decision_evaluated_at=_NOW,
        revalidated_at=_NOW,
    )
    replayed = service.reconcile_persisted_attempt(material=material)
    assert replayed is not None
    assert replayed.decision == persisted.decision


def test_cas_replay_rejects_swapped_intake_request_and_decision_refs(tmp_path) -> None:
    service, artifact_store = _service(tmp_path)
    source = artifact_store.put_json(
        {"input": "real-world"},
        opts=PutOptions(kind="test.eval-input", media_type="application/json"),
    )
    source_ref = _ref(str(source.artifact_id), "test.eval-input")
    intake = EvaluationAttemptIntake(
        attempt_id="attempt-c02-swapped-ref",
        evaluator_owner_id=ProducerInfo(
            component="polisyos.runtime.test.evaluator@1.0.0",
            version="1.0.0",
        ).component,
        design_problem_ref="sha256:" + "0" * 64,
        candidate_ref=_ref("sha256:" + "3" * 64, "test.candidate"),
        world_model_record_ref=_ref("sha256:" + "4" * 64, "test.world-model"),
        requested_mode_token="unknown-mode",  # noqa: S106 - evaluation mode, not a secret.
        mode_resolution=resolve_evaluation_mode("unknown-mode"),
        domain_hint="unseen-domain",
        domain_pack_ref=None,
        target_population_scope_ref=_ref("sha256:" + "5" * 64, "test.population"),
        evaluation_input_refs=(source_ref,),
        evaluation_input_provenance=(
            EvaluationInputProvenance(
                input_ref=source_ref,
                input_class="real_world",
                predicate_provenance="independently_reconciled",
            ),
        ),
        evidence_refs=(),
        requested_at=_NOW,
        intended_start_at=_NOW,
        requested_rule_version=None,
        external_executor_identity_ref=None,
    )
    authorities = EvaluationSafetyAttemptAuthorities(
        mode_basis_ref=None,
        mode_basis=None,
        pack_ref=None,
        pack=None,
        semantic_facet_denominator_receipt_ref=None,
        facet_registry=None,
        facet_denominator=None,
        authority_resolver=_UnusedAuthorityResolver(),
        appointment_resolver=_UnusedAppointmentResolver(),
        verifier_registry=_EmptyVerifierRegistry(),
        evidence=(),
        classification_offer=None,
        classification=None,
        certificate_issue_cause_ref=None,
    )
    persisted = service.compose_and_persist_attempt(
        intake=intake,
        authorities=authorities,
        context=_context(source_ref.artifact_id),
        evaluated_at=_NOW,
    )
    material = EvaluationSafetyReplayMaterial(
        intake_ref=persisted.intake_ref,
        request_ref=None,
        mode_basis_ref=None,
        mode_basis=None,
        pack_ref=None,
        pack=None,
        facet_registry=None,
        facet_denominator=None,
        authority_resolver=authorities.authority_resolver,
        appointment_resolver=authorities.appointment_resolver,
        verifier_registry=authorities.verifier_registry,
        evidence=(),
        classification=None,
        decision_ref=persisted.decision_ref,
        certificate_ref=None,
        revision_nodes=(),
        decision_evaluated_at=_NOW,
        revalidated_at=_NOW,
    )

    assert service.reconcile_persisted_attempt(material=material) is not None
    assert (
        service.reconcile_persisted_attempt(
            material=replace(material, intake_ref=persisted.decision_ref)
        )
        is None
    )
    assert (
        service.reconcile_persisted_attempt(
            material=replace(material, decision_ref=persisted.intake_ref)
        )
        is None
    )


def test_eval_safety_projection_packet_is_strict_and_informational_only(tmp_path) -> None:
    _core, persisted, reduction = _persisted_reduction(tmp_path, None)
    service, artifact_store = _service(tmp_path)
    written = service.persist_metrics_projection(
        reduction=reduction,
        context=_context(persisted.decision.safety.intake_ref.artifact_id),
        generated_at=_NOW,
    )
    projection = written.projection
    projection_ref = written.projection_ref
    identity = evaluation_safety_metrics_projection_identity("artifact")
    assert projection_ref.manifest_profile_sha256 is not None
    assert (
        service._read_model(  # noqa: SLF001
            projection_ref,
            key="metrics_projection",
            model_type=es.EvalSafetyMetricsProjection,
        )
        == projection
    )

    missing_profile_ref = projection_ref.model_copy(update={"manifest_profile_sha256": None})
    with pytest.raises(ValueError, match="eval_safety_selected_profile_not_established"):
        service._read_model(  # noqa: SLF001
            missing_profile_ref,
            key="metrics_projection",
            model_type=es.EvalSafetyMetricsProjection,
        )

    sibling_ref = artifact_store.put_json(
        projection.model_dump(mode="json"),
        PutOptions(
            kind=identity.kind,
            media_type="application/json",
            schema=SchemaInfo(name=identity.schema_name, version=identity.schema_version),
            producer=ProducerInfo(component="test.eval_safety.sibling_view", version="1.0"),
        ),
        return_selected_profile=True,
    )
    assert str(sibling_ref.artifact_id) == projection_ref.artifact_id
    assert sibling_ref.manifest_profile_sha256 != projection_ref.manifest_profile_sha256
    substituted_profile_ref = projection_ref.model_copy(
        update={"manifest_profile_sha256": sibling_ref.manifest_profile_sha256}
    )
    with pytest.raises(ValueError, match="eval_safety_cas_identity_mismatch"):
        service._read_model(  # noqa: SLF001
            substituted_profile_ref,
            key="metrics_projection",
            model_type=es.EvalSafetyMetricsProjection,
        )

    assert set(projection.authority_surface_packet.surfaces) == {
        "run",
        "artifact",
        "lineage",
        "dashboard",
    }
    assert evaluation_safety_metrics_projection_identity("artifact").purpose == (
        "runtime_closeout_authority"
    )
    assert evaluation_safety_metrics_projection_identity("dashboard").purpose == (
        "dashboard_display"
    )
    decision = authority_surface_decision(
        projection.model_dump(mode="json"),
        surface="artifact",
        purpose="runtime_closeout_authority",
    )
    assert not decision.blocking
    denied_payload = projection.model_dump(mode="json")
    denied_payload["authority_boundary"]["authoritative_for"] = ["dashboard_display"]
    denied_payload["authority_surface_packet"]["boundary"]["authoritative_for"] = [
        "dashboard_display"
    ]
    blocked = authority_surface_decision(
        denied_payload,
        surface="artifact",
        purpose="runtime_closeout_authority",
    )
    assert blocked.status != "allowed"
    with pytest.raises(ValueError):
        EvalSafetyCertificate.model_validate(projection.model_dump(mode="json"))


def test_service_signature_has_no_executor_callback_or_kwargs() -> None:
    forbidden = {"executor", "callback", "action", "transport", "scheduler"}
    public_callables = {
        name: value
        for name, value in inspect.getmembers(EvaluationSafetyPersistenceService)
        if not name.startswith("_") and callable(value)
    }
    assert public_callables
    for method in public_callables.values():
        signature = inspect.signature(method)
        parameter_text = " ".join(
            f"{parameter.name}:{parameter.annotation!s}".lower()
            for parameter in signature.parameters.values()
        )
        assert not any(name in parameter_text for name in forbidden)
        assert not forbidden.intersection(signature.parameters)
        assert all(
            parameter.kind not in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}
            for parameter in signature.parameters.values()
        )
