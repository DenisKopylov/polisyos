"""Natural-language control-job publication facet."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from polisyos.core.artifacts import (
    ArtifactIntegrityError,
    ArtifactOwnershipError,
    ArtifactRef,
    ArtifactTenantContextInfo,
    OwnershipIndexPublicationIndeterminateError,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.http.services.control_plane_store import (
        ControlJobExecutionScope,
        ControlJobRecord,
    )

    from .job_nl_context import _ControlNLJobContext


class _CandidateNormativeApplicabilityBuildError(RuntimeError):
    """Represent a known optional Lex report construction refusal."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


def _n4_proposal_progress_with_budget(
    progress: Mapping[str, Any],
    recursive_budget_resolution: Mapping[str, Any],
) -> dict[str, Any]:
    """Attach the resolved but unapplied cycle budget to N4-only progress."""

    return {
        **progress,
        "recursive_budget_resolution": dict(recursive_budget_resolution),
        "recursive_budget_application_status": "not_applied_n4_proposal_only",
    }


class CandidateNormativeApplicabilityProjectionV1(BaseModel):
    """Expose a source-bound candidate report without claiming legal applicability."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.runtime.candidate_normative_applicability.v1"] = (
        "policyos.runtime.candidate_normative_applicability.v1"
    )
    authority_purpose: Literal["candidate_only"] = "candidate_only"
    status: Literal["not_established"] = "not_established"
    legal_applicability_status: Literal["not_established"] = "not_established"
    currentness_status: Literal["not_established"] = "not_established"
    source_binding_status: Literal["recomputed", "not_established"]
    requested_n4_source_ref: ArtifactRef | None = None
    selected_n4_source_ref: ArtifactRef | None = None
    source_refusal_code: str | None = Field(default=None, min_length=1)
    compiled_ref: ArtifactRef
    job_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    effective_execution_profile: str = Field(min_length=1)
    retrieval_status: Literal["not_attempted", "missing_store"] = "not_attempted"
    report: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _preserve_candidate_boundary(self) -> CandidateNormativeApplicabilityProjectionV1:
        if self.source_binding_status == "not_established":
            if self.selected_n4_source_ref is not None or self.report is not None:
                raise ValueError("candidate_normative_source_unverified_output_present")
            if not self.source_refusal_code:
                raise ValueError("candidate_normative_source_refusal_missing")
            if self.retrieval_status != "not_attempted":
                raise ValueError("candidate_normative_unverified_source_retrieval_attempted")
            return self

        if self.selected_n4_source_ref is None:
            raise ValueError("candidate_normative_selected_source_missing")
        if self.report is None:
            if self.retrieval_status != "not_attempted":
                raise ValueError("candidate_normative_report_missing_after_retrieval")
            if not self.source_refusal_code:
                raise ValueError("candidate_normative_report_or_refusal_missing")
            return self

        if (
            self.source_refusal_code is not None
            or self.retrieval_status != "missing_store"
            or self.report.get("schema_version") != "policyos.lex.normative_applicability_report.v1"
            or self.report.get("retrieval_status") != "missing_store"
            or self.report.get("status") == "pass"
            or self.report.get("selected_norms")
            or self.report.get("selected_norm_refs")
            or self.report.get("applied_norms")
            or self.report.get("applied_norm_refs")
        ):
            raise ValueError("candidate_normative_lex_report_exceeds_candidate_scope")
        return self


class CandidateNormativeApplicabilityPublicationV1(BaseModel):
    """Record whether the optional candidate sidecar was durably published."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["policyos.runtime.candidate_normative_publication.v1"] = (
        "policyos.runtime.candidate_normative_publication.v1"
    )
    status: Literal["published", "unavailable"]
    projection_ref: ArtifactRef | None = None
    reason_code: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _bind_status_to_ref(self) -> CandidateNormativeApplicabilityPublicationV1:
        if self.status == "published":
            if self.projection_ref is None or self.reason_code is not None:
                raise ValueError("candidate_normative_publication_ref_status_mismatch")
        elif self.projection_ref is not None or self.reason_code is None:
            raise ValueError("candidate_normative_publication_unavailable_status_mismatch")
        return self


class ControlNLJobPublicationMixin:
    """Publish the full recursive result after NL execution reaches this phase."""

    def _build_candidate_normative_applicability_projection(
        self,
        *,
        job: ControlJobRecord,
        compiled: CompiledRecursiveGenerationCycleRun,
        compiled_ref: ArtifactRef,
        tenant_id: str,
        cell_id: str,
    ) -> tuple[CandidateNormativeApplicabilityProjectionV1, tuple[ArtifactRef, ...]]:
        """Reopen the selected N4 source and produce a blocked Lex candidate view.

        The ordinary N4 source carries the candidate design and its Trinity
        bundle. It does not select a Lex knowledge graph, so this publication
        records the missing Lex input explicitly and cannot establish legal
        applicability.
        """
        from polisyos.core.security import tenant_scope
        from polisyos.lex import (
            build_runtime_normative_applicability_report,
        )
        from polisyos.runtime.quality.generation_source import GenerationSourceRepository

        run_id = str(job.run_id or "")
        requested_ref = compiled.n4_recursive_source_ref
        common = {
            "requested_n4_source_ref": requested_ref,
            "compiled_ref": compiled_ref,
            "job_id": job.job_id,
            "run_id": run_id,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "effective_execution_profile": str(job.effective_execution_profile),
        }

        def refused(
            code: str,
            *,
            source_ref: ArtifactRef | None = None,
        ) -> tuple[CandidateNormativeApplicabilityProjectionV1, tuple[ArtifactRef, ...]]:
            projection = CandidateNormativeApplicabilityProjectionV1(
                **common,
                source_binding_status="recomputed" if source_ref is not None else "not_established",
                selected_n4_source_ref=source_ref,
                source_refusal_code=code,
            )
            input_refs = (compiled_ref, source_ref) if source_ref is not None else (compiled_ref,)
            return projection, input_refs

        expected_scope = (job.job_id, run_id, tenant_id, cell_id)
        compiled_scope = (
            compiled.n4_recursive_source_job_id,
            compiled.n4_recursive_source_run_id,
            compiled.n4_recursive_source_tenant_id,
            compiled.n4_recursive_source_cell_id,
        )
        if requested_ref is None:
            return refused("n4_source_ref_missing")
        if not all(expected_scope) or compiled_scope != expected_scope:
            return refused("n4_source_compiled_scope_mismatch")

        handoff = compiled.generic_cycle_simulation_handoff
        if handoff is None:
            return refused("n4_generic_profile_handoff_missing")
        if (
            (handoff.job_id, handoff.run_id, handoff.tenant_id, handoff.cell_id) != expected_scope
            or compiled.n4_recursive_source_context_job_ref != handoff.context_job_ref
            or compiled.n4_recursive_source_profile_config_ref != handoff.profile.profile_id
            or compiled.n4_recursive_source_profile_selection_ref
            != handoff.profile.profile_selection_ref
        ):
            return refused("n4_source_profile_binding_mismatch")

        repository = GenerationSourceRepository(self._artifact_store)
        try:
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                source = repository.load(
                    requested_ref,
                    run_id=compiled.n4_recursive_source_run_id,
                    expected_run_id=run_id,
                    expected_job_id=job.job_id,
                    expected_tenant_id=tenant_id,
                    expected_cell_id=cell_id,
                    context_job_ref=handoff.context_job_ref,
                    profile_ref=handoff.profile_ref,
                    n4_child_profile_family_ref=handoff.n4_child_profile_family_ref,
                )
        except ArtifactOwnershipError:
            return refused("n4_source_selected_binding_refused")
        except FileNotFoundError:
            return refused("n4_source_artifact_missing")
        except OSError:
            return refused("n4_source_artifact_missing")
        except ValueError as exc:
            if str(exc) == "generation_source_cas_integrity_failed":
                return refused("n4_source_integrity_not_established")
            return refused("n4_source_selected_binding_refused")

        if (
            source.authority_purpose != "candidate_source_custody"
            or source.run_id != run_id
            or source.problem != compiled.design_problem
            or source.generation_result.design_problem_ref != compiled.design_problem_ref
            or source.generation_result.status != compiled.n4_recursive_source_result_status
        ):
            return refused("n4_source_compiled_binding_mismatch")
        if source.generation_result.status != "generated":
            return refused("n4_source_generation_not_complete", source_ref=requested_ref)
        if source.trinity_bundle is None:
            return refused("n4_source_trinity_bundle_missing", source_ref=requested_ref)

        problem = source.problem
        try:
            report = build_runtime_normative_applicability_report(
                context={
                    "jurisdiction": problem.jurisdiction_time.region,
                    "domain": problem.domain,
                    "as_of": problem.jurisdiction_time.as_of,
                    # The selected N4 source has no Lex KG ref. Do not treat that
                    # absence as a completed search with zero matches.
                    "retrieval_status": "missing_store",
                },
                domain_hint=problem.domain,
                selected_variant={"_bundle": source.trinity_bundle.model_dump(mode="json")},
            )
        except ValueError as exc:
            raise _CandidateNormativeApplicabilityBuildError(
                "lex_candidate_report_input_invalid"
            ) from exc
        projection = CandidateNormativeApplicabilityProjectionV1(
            **common,
            source_binding_status="recomputed",
            selected_n4_source_ref=requested_ref,
            retrieval_status="missing_store",
            report=report,
        )
        return projection, (compiled_ref, requested_ref)

    def _persist_candidate_normative_applicability_projection(
        self,
        *,
        job: ControlJobRecord,
        compiled: CompiledRecursiveGenerationCycleRun,
        compiled_ref: ArtifactRef,
        execution_scope: ControlJobExecutionScope,
    ) -> CandidateNormativeApplicabilityPublicationV1:
        """Persist the optional candidate report without failing numerical completion."""
        if (
            execution_scope.status != "established"
            or not execution_scope.tenant_id
            or not execution_scope.cell_id
        ):
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code="execution_scope_not_established"
            )
        try:
            projection, input_refs = self._build_candidate_normative_applicability_projection(
                job=job,
                compiled=compiled,
                compiled_ref=compiled_ref,
                tenant_id=execution_scope.tenant_id,
                cell_id=execution_scope.cell_id,
            )
        except ArtifactOwnershipError:
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code="source_owner_read_refused"
            )
        except FileNotFoundError:
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code="source_artifact_missing"
            )
        except OSError:
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code="source_store_unavailable"
            )
        except _CandidateNormativeApplicabilityBuildError as exc:
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code=exc.reason_code
            )
        except ArtifactIntegrityError:
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code="source_integrity_not_established"
            )
        except ValidationError:
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code="candidate_report_contract_invalid"
            )
        try:
            projection_ref = self._put_json_artifact_ref(
                projection.model_dump(mode="json"),
                kind="runtime.candidate_normative_applicability_projection",
                schema_name="polisyos.runtime.CandidateNormativeApplicabilityProjection",
                tenant_context=ArtifactTenantContextInfo(
                    tenant_id=execution_scope.tenant_id,
                    cell_id=execution_scope.cell_id,
                ),
                inputs=list(input_refs),
                input_roles=tuple(
                    "compiled_recursive_generation_cycle"
                    if reference == compiled_ref
                    else "verified_n4_generation_source"
                    for reference in input_refs
                ),
            )
        except ArtifactOwnershipError:
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code="candidate_artifact_owner_write_refused"
            )
        except OwnershipIndexPublicationIndeterminateError:
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable",
                reason_code="candidate_artifact_owner_publication_indeterminate",
            )
        except (ArtifactIntegrityError, ValidationError):
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code="candidate_artifact_integrity_not_established"
            )
        except OSError:
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code="candidate_artifact_store_unavailable"
            )
        except RuntimeError as exc:
            if str(exc) != "tenant_scoped_artifact_owner_record_unavailable":
                raise
            return CandidateNormativeApplicabilityPublicationV1(
                status="unavailable", reason_code="candidate_artifact_owner_recorder_unavailable"
            )
        return CandidateNormativeApplicabilityPublicationV1(
            status="published", projection_ref=projection_ref
        )

    @staticmethod
    def _candidate_normative_applicability_publication_fields(
        *, publication: CandidateNormativeApplicabilityPublicationV1
    ) -> dict[str, Any]:
        """Return the private durable replay pointer, never the report body."""
        return {
            "candidate_normative_applicability_publication": publication.model_dump(mode="json")
        }

    def _publish_control_nl_job(
        self,
        context: _ControlNLJobContext,
        compiled: CompiledRecursiveGenerationCycleRun,
    ) -> None:
        """Commit completed output only while its admitted source is current."""
        with self._guard_nl_source_use(context, for_model=False) as selected_source:
            self._publish_control_nl_result(context, compiled, selected_source=selected_source)

    def _publish_control_nl_result(
        self,
        context: _ControlNLJobContext,
        compiled: CompiledRecursiveGenerationCycleRun,
        *,
        selected_source: ArtifactRef | None,
    ) -> None:
        """Persist compiled, normative, Core, and terminal job artifacts."""
        job = context.job
        payload = context.payload
        execution_scope = context.execution_scope
        capability_manifest_ref = context.capability_manifest_ref
        recursive_budget_resolution = context.recursive_budget_resolution
        core_run_id = context.core_run_id
        core_run_context = context.core_run_context
        compiled_artifact_ref = self._put_json_artifact_ref(
            compiled.model_dump(mode="json"),
            kind="runtime.compiled_recursive_generation_cycle",
            schema_name="polisyos.runtime.CompiledRecursiveGenerationCycleRun",
            **(
                {"inputs": [selected_source], "input_roles": ("governed_data_snapshot",)}
                if selected_source is not None
                else {}
            ),
            tenant_context=(
                ArtifactTenantContextInfo(
                    tenant_id=execution_scope.tenant_id,
                    cell_id=execution_scope.cell_id,
                )
                if execution_scope.status == "established" and execution_scope.tenant_id is not None
                else None
            ),
        )
        compiled_ref = str(compiled_artifact_ref.artifact_id)
        from polisyos.runtime.http.services.control.generation_cycle import (
            parse_normative_run_evidence,
        )

        normative_raw = (payload.get("context") or {}).get("normative_evidence")
        normative = self.resolve_generation_value_choices(
            compiled_run_ref=compiled_ref,
            evidence=parse_normative_run_evidence(normative_raw),
            evaluated_at=datetime.now(UTC),
            compiled_artifact_ref=compiled_artifact_ref,
        )
        refusal_reasons = tuple(
            receipt.reason
            for leaf in compiled.recursive_run.leaf_nodes
            if leaf.cycle_run is not None
            for receipt in (leaf.cycle_run.promotion_port,)
            if receipt.reason is not None
        )
        normative_artifact_ref = normative.persisted_artifact_ref
        if normative_artifact_ref is None:
            raise RuntimeError("normative_disposition_full_artifact_ref_missing")
        if core_run_context is None or core_run_id is None:
            raise RuntimeError("control_job_core_run_not_started_before_compute")
        core_manifest_ref = self._publish_generation_run(
            job=job,
            payload=payload,
            execution_scope=execution_scope,
            core_run_id=core_run_id,
            run_context=core_run_context,
            compiled_run_ref=compiled_artifact_ref,
            normative_disposition_ref=normative_artifact_ref,
        )
        core_progress = self._core_run_progress_fields(
            job=job,
            core_run_id=core_run_id,
            manifest_ref=core_manifest_ref,
        )
        from polisyos.runtime.http.services.control_plane_store import (
            ControlJobExecutionAdmissionError,
            ControlJobLeaseLostError,
        )
        from polisyos.runtime.quality.phase_barriers import (
            _execution_owner_binding_from_admission,
            _validated_execution_owner_binding,
        )

        try:
            current_admission = self._control_store.current_execution_job_admission()
        except (ControlJobExecutionAdmissionError, ControlJobLeaseLostError) as exc:
            raise ControlJobLeaseLostError("control_job_terminal_admission_not_current") from exc
        expected_scope = {
            "tenant_id": execution_scope.tenant_id,
            "cell_id": execution_scope.cell_id,
        }
        current_owner_binding = _execution_owner_binding_from_admission(
            current_admission,
            expected_job_id=job.job_id,
            expected_run_id=str(job.run_id or ""),
            expected_effective_profile=job.effective_execution_profile,
            expected_scope=expected_scope,
        )
        original_admission = context.admission
        original_job = original_admission.job
        if (
            current_owner_binding is None
            or current_admission.attempt != original_admission.attempt
            or current_admission.job.lease_owner != original_job.lease_owner
            or current_admission.scope != execution_scope
        ):
            raise ControlJobLeaseLostError("control_job_terminal_owner_binding_not_current")
        current_progress = current_admission.job.progress
        persisted_owner_binding = _validated_execution_owner_binding(
            current_progress.get("execution_owner_binding"),
            expected=current_owner_binding,
        )
        if persisted_owner_binding != current_owner_binding:
            raise ControlJobLeaseLostError("control_job_terminal_progress_owner_binding_missing")
        candidate_publication = self._persist_candidate_normative_applicability_projection(
            job=job,
            compiled=compiled,
            compiled_ref=compiled_artifact_ref,
            execution_scope=execution_scope,
        )
        candidate_projection_progress = self._candidate_normative_applicability_publication_fields(
            publication=candidate_publication
        )
        progress = {
            "state": "completed",
            "phase": "natural_language_run",
            **core_progress,
            "manifest_ref": str(core_manifest_ref.artifact_id),
            "run_id": str(job.run_id or ""),
            "compiled_recursive_generation_cycle_ref": compiled_ref,
            "compiled_recursive_generation_cycle_artifact_ref": (
                compiled_artifact_ref.model_dump(mode="json")
            ),
            "recursive_budget_resolution": recursive_budget_resolution.model_dump(mode="json"),
            "normative_disposition_ref": normative.disposition_ref,
            "normative_disposition_artifact_ref": (normative_artifact_ref.model_dump(mode="json")),
            "normative_disposition": normative.model_dump(mode="json"),
            "promotion_refusal_reasons": list(refusal_reasons),
            "execution_owner_binding": persisted_owner_binding,
            **candidate_projection_progress,
        }
        self._control_store.complete_job(
            job_id=job.job_id,
            run_id=str(job.run_id or ""),
            capability_manifest_ref=str(capability_manifest_ref),
            progress=progress,
        )
        self._emit_runtime_diagnostic_event(
            execution_scope=execution_scope,
            job_id=job.job_id,
            run_id=str(job.run_id or ""),
            execution_profile=job.effective_execution_profile,
            phase="job_execution",
            event_type="polisyos.runtime.diagnostic.phase_transition.v1",
            state_before="running",
            state_after="completed",
            payload=payload,
            event_payload={
                "job_kind": job.kind,
                "capability_manifest_ref": str(capability_manifest_ref),
                "compiled_recursive_generation_cycle_ref": compiled_ref,
                "recursive_budget_resolution": recursive_budget_resolution.model_dump(mode="json"),
                "normative_disposition_ref": normative.disposition_ref,
                "epoch_strangle_disposition": (
                    "candidate_only_typed_negative" if refusal_reasons else "candidate_only"
                ),
            },
            artifact_refs=[
                str(capability_manifest_ref),
                str(core_manifest_ref.artifact_id),
                compiled_ref,
                str(normative.disposition_ref),
            ],
        )
        return
