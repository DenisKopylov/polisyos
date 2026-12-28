"""Workspace loop transition helpers for durable workflow jobs."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict

from polisyos.core.artifacts import read_core_json_artifact, read_core_manifest_profile
from polisyos.core.contracts import ControlFailureEnvelope
from polisyos.core.security import TenantContextNotSetError
from polisyos.pdc import (
    AuthorityBoundary,
    EvidenceBasis,
    SearchTerminalKind,
    assert_ring2_verifier_provenance,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactManifest, ArtifactRef
    from polisyos.runtime.quality.data_forge_binding import (
        MeasurementRootExecutionBinding,
    )
    from polisyos.runtime.quality.workspace.loop import WorkspaceSearchExitContract

    from ..control_plane_store import (
        ControlJobExecutionAdmission,
        ControlJobExecutionScope,
        ControlJobRecord,
    )


class _WorkflowExecutionNonAuthorityError(RuntimeError):
    """Workflow execution failed after preparing a non-authority progress packet."""

    def __init__(self, message: str, *, progress: dict[str, Any]) -> None:
        super().__init__(message)
        self.progress = progress


class _LegacyScientistWorkflowError(RuntimeError):
    """Carry bounded actual Foundry outputs when a later legacy node raises."""

    def __init__(self, message: str, *, graph_producer_receipt: object | None) -> None:
        super().__init__(message)
        self.graph_producer_receipt = graph_producer_receipt


class _LegacyShadowWorkflowResult(dict[str, Any]):
    """Keep candidate progress mapping-compatible and retain actual producer state."""

    __slots__ = (
        "graph_output_refs",
        "graph_producer_receipt",
        "source_experiment_state_ref",
    )

    def __init__(
        self,
        *,
        progress: dict[str, Any],
        graph_output_refs: object,
        source_experiment_state_ref: object | None,
        graph_producer_receipt: object | None,
    ) -> None:
        super().__init__(progress)
        self.graph_output_refs = graph_output_refs
        self.source_experiment_state_ref = source_experiment_state_ref
        self.graph_producer_receipt = graph_producer_receipt


class RunBoundDesignRecordTenantNonReceipt(BaseModel):
    """Typed refusal to execute or persist S2 outputs without ambient tenancy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["run_bound_design_record_nonreceipt"] = "run_bound_design_record_nonreceipt"
    status: Literal["not_established"] = "not_established"
    missing_authority: Literal["tenant_identity"] = "tenant_identity"
    authority_state: Literal["absent/unallocated"] = "absent/unallocated"
    owner_route: Literal["runtime.authenticated_principal.tenant_id"] = (
        "runtime.authenticated_principal.tenant_id"
    )
    denied_uses: tuple[
        Literal["s2_design_search_execution"],
        Literal["design_record_persistence"],
        Literal["search_ledger_persistence"],
        Literal["run_case_tenant_binding"],
    ] = (
        "s2_design_search_execution",
        "design_record_persistence",
        "search_ledger_persistence",
        "run_case_tenant_binding",
    )


class ControlPlaneWorkspaceLoopTransitionMixin:
    """Route workflow jobs through the GY WorkspaceLoop authority waist."""

    def _execute_workflow_control_transition(
        self,
        state_payload: dict[str, Any],
        checkpoint_policy: str,
        *,
        job: ControlJobRecord,
        endpoint: str,
        http_request_id: str,
        execution_scope_status: Literal["established", "not_established"],
        admission: ControlJobExecutionAdmission,
        execution_scope: ControlJobExecutionScope,
        execution_scope_binding: MeasurementRootExecutionBinding,
    ) -> dict[str, Any]:
        if self._execute_workflow_is_overridden():
            result = self._execute_workflow(state_payload, checkpoint_policy)
            if isinstance(result, dict):
                if self._workflow_result_failed(result):
                    progress = self._workflow_failure_progress(
                        job=job,
                        phase="workflow_failed",
                        reason=(
                            "Workflow execution returned a failed result and cannot "
                            "produce authority."
                        ),
                        failure_code="workflow_failed_non_authority",
                        failure_message=self._workflow_failure_message(result),
                    )
                    raise _WorkflowExecutionNonAuthorityError(
                        progress["failure"]["message"],
                        progress=progress,
                    )
                if result.get("authority_path") == "workspace_loop":
                    return result
                return self._legacy_shadow_progress(
                    job=job,
                    phase="workflow_test_override",
                    reason=(
                        "Workflow execution hook override is treated as legacy-shadow "
                        "unless it returns explicit WorkspaceLoop progress."
                    ),
                )
            return self._legacy_shadow_progress(
                job=job,
                phase="workflow_test_override",
                reason=(
                    "Workflow execution hook override is treated as legacy-shadow "
                    "unless it returns explicit WorkspaceLoop progress."
                ),
            )
        params = dict(state_payload.get("params") or {})
        transition = str(params.get("control_plane_transition") or "workspace_loop")
        if transition == "legacy_shadow":
            return self._execute_legacy_shadow_workflow(
                state_payload,
                checkpoint_policy,
                job=job,
            )
        return self._execute_workspace_loop_workflow(
            state_payload,
            job=job,
            endpoint=endpoint,
            http_request_id=http_request_id,
            execution_scope_status=execution_scope_status,
            admission=admission,
            execution_scope=execution_scope,
            execution_scope_binding=execution_scope_binding,
        )

    def _execute_workflow(
        self,
        state_payload: dict[str, Any],
        checkpoint_policy: str,
    ) -> dict[str, Any] | None:
        self._run_legacy_scientist_workflow(state_payload)
        return None

    def _execute_workflow_is_overridden(self) -> bool:
        current = type(self).__dict__.get("_execute_workflow")
        if current is None:
            current = ControlPlaneWorkspaceLoopTransitionMixin.__dict__["_execute_workflow"]
        if isinstance(current, staticmethod):
            current = current.__func__
        return not (
            getattr(current, "__name__", None) == "_execute_workflow"
            and getattr(current, "__module__", None) == __name__
        )

    def _execute_workspace_loop_workflow(
        self,
        state_payload: dict[str, Any],
        *,
        job: ControlJobRecord,
        endpoint: str,
        http_request_id: str,
        execution_scope_status: Literal["established", "not_established"],
        admission: ControlJobExecutionAdmission,
        execution_scope: ControlJobExecutionScope,
        execution_scope_binding: MeasurementRootExecutionBinding,
    ) -> dict[str, Any]:
        from polisyos.runtime.quality.authority import (
            OutputCASManifestProfileRefusalError,
            ProductionLoopRunProof,
            build_outcome_replay_proof,
            output_cas_manifest_profiles_from_contract,
            output_cas_payload_refs_from_contract,
        )
        from polisyos.runtime.quality.workspace.s2_design_search_operation import (
            S2_DESIGN_SEARCH_OPERATION_ID,
        )

        execute_invocation_id = f"execute-workflow-{uuid.uuid4().hex[:16]}"
        loop_invocation_id = f"workspace-loop-{uuid.uuid4().hex[:16]}"
        params = dict(state_payload.get("params") or {})
        fixture_id = str(params.get("slice0_fixture_id") or "ua_msme_credit_worldbank_measurement")
        input_artifacts = self._input_artifact_refs(state_payload)
        raw_inputs = state_payload.get("inputs")
        production_case_ref = None
        if isinstance(raw_inputs, Mapping) and "production_case_intake_ref" in raw_inputs:
            production_case_ref = next(
                (
                    artifact_ref
                    for slot, artifact_ref, _kind in self._typed_workflow_input_refs(state_payload)
                    if slot == "production_case_intake_ref"
                ),
                None,
            )
        has_legacy_production_case_ref = "production_case_intake_ref" in params
        legacy_production_case_ref = params.get("production_case_intake_ref")
        workspace_operation_id = str(params.get("workspace_operation_id") or "")
        if workspace_operation_id == S2_DESIGN_SEARCH_OPERATION_ID:
            return self._execute_s2_design_search_operation(
                state_payload=state_payload,
                params=params,
                job=job,
            )
        producer_profile_witnesses: tuple[object, ...] = ()
        try:
            if production_case_ref is not None:
                if legacy_production_case_ref is not None:
                    from polisyos.core.artifacts import ArtifactRef as CoreArtifactRef
                    from polisyos.core.artifacts import artifact_ref_identity_key

                    if isinstance(legacy_production_case_ref, str):
                        matches_selected_id = legacy_production_case_ref == str(
                            production_case_ref.artifact_id
                        )
                    else:
                        try:
                            legacy_ref = CoreArtifactRef.model_validate(legacy_production_case_ref)
                        except (TypeError, ValueError) as exc:
                            raise ValueError(
                                "production_case_intake_ref_legacy_param_invalid"
                            ) from exc
                        matches_selected_id = artifact_ref_identity_key(legacy_ref) == (
                            artifact_ref_identity_key(production_case_ref)
                        )
                    if not matches_selected_id:
                        raise ValueError("production_case_intake_ref_legacy_param_mismatch")
                request_ref = production_case_ref
            elif has_legacy_production_case_ref:
                raise ValueError("production_case_intake_requires_declared_input_ref")
            else:
                request_ref = None
            if request_ref is not None:
                contract = self._run_workspace_production_case(
                    job=job,
                    execution_scope_binding=execution_scope_binding,
                    request_ref=request_ref,
                    input_artifacts=input_artifacts,
                    fixture_id=fixture_id,
                )
            else:
                contract, producer_profile_witnesses = self._run_workspace_loop_fixture(
                    job=job,
                    fixture_id=fixture_id,
                    execution_scope_binding=execution_scope_binding,
                )
            contract_payload = contract.model_dump(mode="json")
            output_profile_views = output_cas_manifest_profiles_from_contract(
                contract_payload,
                artifact_store=self._artifact_store,
                require_resolution=True,
                producer_profile_witnesses=producer_profile_witnesses,
                expected_run_id=str(job.run_id or state_payload.get("run_id") or ""),
                expected_job_id=job.job_id,
                require_producer_witness=True,
            )
            output_payload_refs = output_cas_payload_refs_from_contract(contract_payload)
        except OutputCASManifestProfileRefusalError as exc:
            failure_code = "workspace_loop_selected_output_profile_not_established"
            progress = self._workflow_failure_progress(
                job=job,
                phase="workspace_loop_selected_profile_admission",
                reason=(
                    "The producer-selected output profile could not be resolved "
                    "and content-bound "
                    f"through Core CAS ({exc.code})."
                ),
                failure_code=failure_code,
                failure_message=str(exc),
            )
            raise _WorkflowExecutionNonAuthorityError(
                str(exc),
                progress=progress,
            ) from exc
        except _WorkflowExecutionNonAuthorityError as exc:
            progress = self._attach_failed_workspace_loop_proof(
                dict(exc.progress),
                job=job,
                endpoint=endpoint,
                execute_invocation_id=execute_invocation_id,
                loop_invocation_id=loop_invocation_id,
                input_artifacts=input_artifacts,
                http_request_id=http_request_id,
            )
            raise _WorkflowExecutionNonAuthorityError(str(exc), progress=progress) from exc
        from polisyos.runtime.quality.workspace.loop import (
            workspace_exit_schema_version,
        )

        authority_withheld_for_execution_scope = (
            execution_scope_status == "not_established" and contract.authority_boundary is not None
        )
        contract = self._limit_workspace_contract_authority_for_execution_scope(
            contract,
            execution_scope_status=execution_scope_status,
        )
        contract_payload = contract.model_dump(mode="json")
        try:
            admitted_profile_views = output_cas_manifest_profiles_from_contract(
                contract_payload,
                artifact_store=self._artifact_store,
                require_resolution=True,
                producer_profile_witnesses=producer_profile_witnesses,
                expected_run_id=str(job.run_id or state_payload.get("run_id") or ""),
                expected_job_id=job.job_id,
                require_producer_witness=True,
            )
        except OutputCASManifestProfileRefusalError as exc:
            progress = self._workflow_failure_progress(
                job=job,
                phase="workspace_loop_selected_profile_admission",
                reason=("The admitted output contract changed after selected-profile resolution."),
                failure_code="workspace_loop_selected_output_profile_not_established",
                failure_message=str(exc),
            )
            raise _WorkflowExecutionNonAuthorityError(str(exc), progress=progress) from exc
        if admitted_profile_views != output_profile_views:
            progress = self._workflow_failure_progress(
                job=job,
                phase="workspace_loop_selected_profile_admission",
                reason=("The admitted output contract changed its producer-selected profile set."),
                failure_code="workspace_loop_selected_output_profile_not_established",
                failure_message="selected_output_profile_set_changed_after_resolution",
            )
            raise _WorkflowExecutionNonAuthorityError(
                "selected_output_profile_set_changed_after_resolution",
                progress=progress,
            )
        output_profile_views = admitted_profile_views
        admitted_payload_refs = output_cas_payload_refs_from_contract(contract_payload)
        if admitted_payload_refs != output_payload_refs:
            progress = self._workflow_failure_progress(
                job=job,
                phase="workspace_loop_selected_profile_admission",
                reason=("The admitted output contract changed its declared output payload set."),
                failure_code="workspace_loop_selected_output_profile_not_established",
                failure_message="selected_output_payload_set_changed_after_resolution",
            )
            raise _WorkflowExecutionNonAuthorityError(
                "selected_output_payload_set_changed_after_resolution",
                progress=progress,
            )
        output_schema_version = workspace_exit_schema_version(contract)
        search_exit_ref = self._put_json_artifact(
            contract_payload,
            kind="pdc.gy.search_exit_contract",
            schema_name="polisyos.pdc.gy.SearchExitContract",
            schema_version=output_schema_version,
        )
        ledger_ref = self._put_json_artifact(
            contract.search_ledger.model_dump(mode="json"),
            kind="pdc.gy.search_ledger",
            schema_name="polisyos.pdc.gy.SearchLedger",
            schema_version=output_schema_version,
        )
        authority_trace_refs = [
            self._put_json_artifact(
                trace.model_dump(mode="json"),
                kind="pdc.gy.authority_derivation_trace",
                schema_name="polisyos.pdc.gy.AuthorityDerivationTrace",
            )
            for trace in contract.authority_derivation_traces
        ]
        artifact_payload_refs = output_payload_refs
        output_cas_refs = [
            search_exit_ref,
            ledger_ref,
            *authority_trace_refs,
            *artifact_payload_refs,
        ]
        replay_proof = build_outcome_replay_proof(
            case_id=(
                "ua-msme-affordable-loans-2022"
                if fixture_id == "ua_msme_credit_worldbank_measurement"
                else fixture_id
            ),
            input_payloads=self._resolved_input_artifact_payloads(state_payload),
            search_exit_contract=contract_payload,
            output_cas_refs=output_cas_refs,
            artifact_store=self._artifact_store,
            producer_profile_witnesses=producer_profile_witnesses,
            expected_run_id=str(job.run_id or state_payload.get("run_id") or ""),
            expected_job_id=job.job_id,
            require_producer_witness=True,
        )
        replay_payload = replay_proof.model_dump(mode="json")
        replay_ref = self._put_json_artifact(
            replay_payload,
            kind="pdc.gy.outcome_replay_proof",
            schema_name="polisyos.runtime.OutcomeReplayProof",
            schema_version="2.0",
        )
        output_cas_refs.append(replay_ref)
        authority_result, quality_scorecard, approval_projection = (
            self._workspace_loop_authority_projection(
                terminal_kind=str(contract.terminal_state["kind"]),
                has_authority_boundary=contract.authority_boundary is not None,
                authority_withheld_for_execution_scope=authority_withheld_for_execution_scope,
                search_exit_ref=search_exit_ref,
            )
        )
        proof = ProductionLoopRunProof(
            run_id=str(job.run_id or state_payload.get("run_id") or ""),
            job_id=job.job_id,
            endpoint=endpoint,
            http_request_id=http_request_id,
            job_kind=job.kind,
            enqueued_at=job.created_at.isoformat() if job.created_at else None,
            worker_lease_id=job.lease_owner,
            worker_id=job.lease_owner,
            execute_workflow_invocation_id=execute_invocation_id,
            workspace_loop_invocation_id=loop_invocation_id,
            control_store_state_transitions=self._control_store.list_job_state_transitions(
                job.job_id
            ),
            input_artifacts=input_artifacts,
            output_search_exit_contract_ref=search_exit_ref,
            output_replay_proof_ref=replay_ref,
            output_cas_refs=output_cas_refs,
            output_cas_manifest_profiles=output_profile_views,
            artifacts_index_refs=[
                "search_exit_contract_ref",
                "search_ledger_ref",
                "outcome_replay_proof_ref",
                *(["authority_derivation_trace_refs"] if authority_trace_refs else []),
                "output_artifact_payload_refs",
                "output_cas_manifest_profiles",
            ],
            surface_reads_checked=[
                "control_worker_precompletion",
                "served_control_job_status_not_established",
            ],
            legacy_path_disposition="routed_to_workspace_loop",
        )
        proof_payload = proof.model_dump(mode="json", by_alias=True)
        proof_ref = self._put_json_artifact(
            proof_payload,
            kind="pdc.gy.production_loop_run_proof",
            schema_name="polisyos.runtime.ProductionLoopRunProof",
            schema_version="2.0",
        )
        quality_scorecard["evidence_refs"] = {
            **dict(quality_scorecard.get("evidence_refs") or {}),
            "search_exit_contract_ref": search_exit_ref,
            "search_ledger_ref": ledger_ref,
            "outcome_replay_proof_ref": replay_ref,
            "production_loop_run_proof_ref": proof_ref,
            "authority_derivation_trace_refs": authority_trace_refs,
        }
        return {
            "state": "completed",
            "phase": "workspace_loop",
            "runtime_state": "completed",
            "authority_path": "workspace_loop",
            "authority_result": authority_result,
            "fixture_id": fixture_id,
            "search_exit_contract_ref": search_exit_ref,
            "search_ledger_ref": ledger_ref,
            "production_loop_run_proof_ref": proof_ref,
            "authority_derivation_trace_refs": authority_trace_refs,
            "production_loop_run_proof": proof_payload,
            "outcome_replay_proof": replay_payload,
            "search_exit_contract": contract_payload,
            "artifacts_index": {
                "search_exit_contract_ref": search_exit_ref,
                "search_ledger_ref": ledger_ref,
                "outcome_replay_proof_ref": replay_ref,
                "production_loop_run_proof_ref": proof_ref,
                "authority_derivation_trace_refs": authority_trace_refs,
                "output_artifact_payload_refs": artifact_payload_refs,
                "output_cas_manifest_profiles": [
                    item.model_dump(mode="json") for item in output_profile_views
                ],
            },
            "quality_scorecard": quality_scorecard,
            "approval_projection": approval_projection,
        }

    def _execute_s2_design_search_operation(
        self,
        *,
        state_payload: dict[str, Any],
        params: dict[str, Any],
        job: ControlJobRecord,
    ) -> dict[str, Any]:
        """Dispatch the one governed S2 operation or preserve a typed refusal."""

        from polisyos.pdc import Layer2S2DesignSearchInput
        from polisyos.runtime.http.services.run_design_workspace import (
            prepare_design_workspace_launch,
        )
        from polisyos.runtime.quality.workspace.loop import WorkspaceLoop
        from polisyos.runtime.quality.workspace.s2_design_search_operation import (
            S2_DESIGN_SEARCH_OPERATION_ID,
        )

        run_id = str(job.run_id or state_payload.get("run_id") or "")
        try:
            search_input = Layer2S2DesignSearchInput.model_validate(
                params.get("layer2_s2_design_search_input")
            )
            workspace_launch = None
            if {
                "design_workspace_base_run",
                "design_workspace_scenario",
                "design_workspace_spillover_fraction",
            } & params.keys():
                workflow_sources = [
                    ref
                    for slot, ref, _ in self._typed_workflow_input_refs(state_payload)
                    if slot == "data_snapshot_ref"
                ]
                if len(workflow_sources) != 1:
                    raise ValueError("design_workspace_launch_requires_one_workflow_source")
                workspace_launch = prepare_design_workspace_launch(
                    profiles=self._run_design_workspace_profiles,
                    store=self._artifact_store,
                    base_run_id=params.get("design_workspace_base_run"),
                    search_input=search_input,
                    workflow_source=workflow_sources[0],
                    scenario=params.get("design_workspace_scenario", "opening"),
                    question=params.get("operator_intent"),
                    spillover_fraction=params.get("design_workspace_spillover_fraction"),
                )
                search_input = search_input.model_copy(
                    update={"intent_ref": workspace_launch.selection.intent_ref}
                )
            result = WorkspaceLoop(
                catalog_graph=getattr(self._registry_providers, "gy_catalog_graph", None),
                artifact_store=self._artifact_store,
                constraint_capacity_profile=self._constraint_store_capacity_profile,
            ).execute_registered_s2_design_search_operation(
                operation_id=S2_DESIGN_SEARCH_OPERATION_ID,
                search_input=search_input,
                core_runs_root=self._core_runs_root,
                run_id=run_id,
                workspace_launch=workspace_launch,
            )
        except TenantContextNotSetError as exc:
            nonreceipt = RunBoundDesignRecordTenantNonReceipt()
            failure = ControlFailureEnvelope(
                code="run_bound_design_record_tenant_scope_missing",
                layer="pdc.gy",
                phase="s2_design_search_persist",
                message=(
                    "Run-bound DesignRecord persistence requires a verified ambient tenant scope."
                ),
                retryable=False,
                next_action=(
                    "Re-launch under an authenticated principal with a verified tenant "
                    "scope; tenant_id is not caller-supplied."
                ),
                run_id=run_id,
                job_id=job.job_id,
                artifact_refs={},
            )
            progress = {
                "state": "failed",
                "phase": "s2_design_search_persist",
                "runtime_state": "blocked",
                "authority_path": "workspace_loop",
                "authority_result": "repair_required",
                "legacy_path_disposition": "governed_s2_tenant_scope_refused",
                "run_id": run_id,
                "workspace_operation_id": S2_DESIGN_SEARCH_OPERATION_ID,
                "run_bound_design_record_nonreceipt": nonreceipt.model_dump(mode="json"),
                "failure": failure.model_dump(mode="json"),
                "quality_scorecard": {
                    "quality_status": "fail",
                    "approval_state": "candidate_only",
                    "approval_ready": False,
                    "quality_gates": [
                        {
                            "name": failure.code,
                            "code": failure.code,
                            "status": "fail",
                            "layer": failure.layer,
                            "phase": failure.phase,
                            "message": failure.message,
                            "blocking": True,
                            "evidence_ref": None,
                            "next_action": failure.next_action,
                        }
                    ],
                    "blocking_quality_failures": [],
                    "evidence_refs": {},
                },
                "approval_projection": {
                    "state": "candidate_only",
                    "eligible": False,
                    "reasons": [failure.code],
                },
            }
            raise _WorkflowExecutionNonAuthorityError(
                failure.message,
                progress=progress,
            ) from exc
        except _WorkflowExecutionNonAuthorityError:
            raise
        except Exception as exc:
            progress = self._workflow_failure_progress(
                job=job,
                phase="s2_design_search_failed",
                reason="The governed S2 operation failed before terminal closure.",
                failure_code="s2_design_search_failed_non_authority",
                failure_message=str(exc),
            )
            raise _WorkflowExecutionNonAuthorityError(str(exc), progress=progress) from exc
        result_payload = result.model_dump(mode="json", exclude_none=True)
        return {
            "state": "completed",
            "phase": "s2_design_search_persist",
            "runtime_state": "completed",
            "authority_path": "workspace_loop",
            "authority_result": "candidate_only",
            "legacy_path_disposition": "governed_s2_operation",
            "run_id": run_id,
            "workspace_operation_id": S2_DESIGN_SEARCH_OPERATION_ID,
            **result_payload,
            "artifacts_index": {
                "design_record_ref": str(result.design_record_ref.artifact_id),
                "search_ledger_ref": str(result.search_ledger_ref.artifact_id),
                "binding_ref": str(result.binding_ref.artifact_id),
                "manifest_ref": str(result.manifest_ref.artifact_id),
            },
            "quality_scorecard": {
                "quality_status": "warn",
                "approval_state": "candidate_only",
                "approval_ready": False,
                "quality_gates": [],
                "blocking_quality_failures": [],
                "evidence_refs": {
                    "manifest_ref": str(result.manifest_ref.artifact_id),
                    "binding_ref": str(result.binding_ref.artifact_id),
                },
            },
            "approval_projection": {
                "state": "candidate_only",
                "eligible": False,
                "reasons": ["run_paper_authorities_not_established"],
            },
        }

    def _attach_failed_workspace_loop_proof(
        self,
        progress: dict[str, Any],
        *,
        job: ControlJobRecord,
        endpoint: str,
        execute_invocation_id: str,
        loop_invocation_id: str,
        input_artifacts: list[str],
        http_request_id: str,
    ) -> dict[str, Any]:
        """Attach a non-authority proof packet to a failed workspace-loop attempt."""

        from polisyos.runtime.quality.authority import ProductionLoopRunProof

        failure_ref = self._put_json_artifact(
            {
                "state": progress.get("state"),
                "phase": progress.get("phase"),
                "authority_path": progress.get("authority_path"),
                "authority_result": progress.get("authority_result"),
                "legacy_path_disposition": progress.get("legacy_path_disposition"),
                "failure": progress.get("failure"),
            },
            kind="pdc.gy.workflow_failure_non_authority",
            schema_name="polisyos.pdc.gy.WorkflowFailureNonAuthority",
        )
        output_cas_refs = [failure_ref]
        boundary = progress.get("authority_boundary")
        if isinstance(boundary, Mapping):
            boundary_ref = self._put_json_artifact(
                dict(boundary),
                kind="pdc.gy.workflow_failure_authority_boundary",
                schema_name="polisyos.pdc.gy.WorkflowFailureAuthorityBoundary",
            )
            output_cas_refs.append(boundary_ref)
        packet = progress.get("authority_surface_packet")
        if isinstance(packet, Mapping):
            packet_ref = self._put_json_artifact(
                dict(packet),
                kind="pdc.gy.workflow_failure_authority_surface_packet",
                schema_name="polisyos.pdc.gy.WorkflowFailureAuthoritySurfacePacket",
            )
            output_cas_refs.append(packet_ref)
        proof = ProductionLoopRunProof(
            run_id=str(job.run_id or progress.get("run_id") or ""),
            job_id=job.job_id,
            endpoint=endpoint,
            http_request_id=http_request_id,
            job_kind=job.kind,
            enqueued_at=job.created_at.isoformat() if job.created_at else None,
            worker_lease_id=job.lease_owner,
            worker_id=job.lease_owner,
            execute_workflow_invocation_id=execute_invocation_id,
            workspace_loop_invocation_id=loop_invocation_id,
            control_store_state_transitions=self._control_store.list_job_state_transitions(
                job.job_id
            ),
            input_artifacts=input_artifacts,
            output_search_exit_contract_ref=failure_ref,
            output_cas_refs=output_cas_refs,
            artifacts_index_refs=[
                "workflow_failure_ref",
                "authority_boundary",
                "authority_surface_packet",
            ],
            surface_reads_checked=[
                "control_worker_precompletion",
                "served_control_job_status_not_established",
            ],
            legacy_path_disposition=str(
                progress.get("legacy_path_disposition") or "blocked_workflow_failure_ring2_withheld"
            ),
        )
        proof_payload = proof.model_dump(mode="json", by_alias=True)
        proof_ref = self._put_json_artifact(
            proof_payload,
            kind="pdc.gy.production_loop_run_proof",
            schema_name="polisyos.runtime.ProductionLoopRunProof",
            schema_version="2.0",
        )
        progress["production_loop_run_proof"] = proof_payload
        progress["production_loop_run_proof_ref"] = proof_ref
        artifacts_index = progress.get("artifacts_index")
        base_index = dict(artifacts_index) if isinstance(artifacts_index, Mapping) else {}
        progress["artifacts_index"] = {
            **base_index,
            "workflow_failure_ref": failure_ref,
            "production_loop_run_proof_ref": proof_ref,
        }
        quality_scorecard = progress.get("quality_scorecard")
        if isinstance(quality_scorecard, Mapping):
            scorecard = dict(quality_scorecard)
            evidence_refs = scorecard.get("evidence_refs")
            evidence_refs = dict(evidence_refs) if isinstance(evidence_refs, Mapping) else {}
            evidence_refs["workflow_failure_ref"] = failure_ref
            evidence_refs["production_loop_run_proof_ref"] = proof_ref
            scorecard["evidence_refs"] = evidence_refs
            progress["quality_scorecard"] = scorecard
        return progress

    def _run_workspace_production_case(
        self,
        *,
        job: ControlJobRecord,
        execution_scope_binding: MeasurementRootExecutionBinding,
        request_ref: object,
        input_artifacts: list[str],
        fixture_id: str,
    ) -> WorkspaceSearchExitContract:
        from polisyos.core.artifacts import ArtifactRef as CoreArtifactRef
        from polisyos.runtime.quality.workspace.loop import WorkspaceLoop

        try:
            if isinstance(request_ref, CoreArtifactRef):
                request_artifact_id = str(request_ref.artifact_id)
                if (
                    request_ref.kind != "gy.loop.proof.root"
                    or request_ref.media_type != "application/json"
                ):
                    raise ValueError("production_case_intake_ref_kind_or_media_type_invalid")
            elif isinstance(request_ref, str):
                request_artifact_id = request_ref
            else:
                raise ValueError("production_case_intake_requires_declared_typed_ref")
            if request_artifact_id not in input_artifacts:
                raise ValueError("production_case_intake_not_actual_request_input")
            return WorkspaceLoop(
                catalog_graph=self._registry_providers.gy_catalog_graph,
                artifact_store=self._artifact_store,
                execution_scope_binding=execution_scope_binding,
                constraint_capacity_profile=self._constraint_store_capacity_profile,
            ).run_production_case(request_ref=request_ref, fixture_id=fixture_id)
        except Exception as exc:
            progress = self._workflow_failure_progress(
                job=job,
                phase="workspace_loop_failed",
                reason=(
                    "Production intake failed before source or graded authority could be emitted."
                ),
                failure_code="production_case_admission_non_authority",
                failure_message=str(exc),
            )
            raise _WorkflowExecutionNonAuthorityError(str(exc), progress=progress) from exc

    def _run_workspace_loop_fixture(
        self,
        *,
        job: ControlJobRecord,
        fixture_id: str,
        execution_scope_binding: MeasurementRootExecutionBinding,
    ) -> tuple[WorkspaceSearchExitContract, tuple[object, ...]]:
        from polisyos.runtime.quality.workspace.loop import WorkspaceLoop

        try:
            loop = WorkspaceLoop(
                catalog_graph=getattr(self._registry_providers, "gy_catalog_graph", None),
                artifact_store=self._artifact_store,
                execution_scope_binding=execution_scope_binding,
                constraint_capacity_profile=self._constraint_store_capacity_profile,
            )
            contract = loop.run_control_plane_fixture(fixture_id)
            return contract, loop.producer_profile_witnesses
        except Exception as exc:
            progress = self._workflow_failure_progress(
                job=job,
                phase="workspace_loop_failed",
                reason="WorkspaceLoop failed before it could produce authority.",
                failure_code="workspace_loop_failed_non_authority",
                failure_message=str(exc),
            )
            raise _WorkflowExecutionNonAuthorityError(str(exc), progress=progress) from exc

    @staticmethod
    def _limit_workspace_contract_authority_for_execution_scope(
        contract: WorkspaceSearchExitContract,
        *,
        execution_scope_status: Literal["established", "not_established"],
    ) -> WorkspaceSearchExitContract:
        """Admit the complete persisted output family under the creating job scope."""
        if execution_scope_status == "established":
            return contract

        payload = contract.model_dump(mode="json")
        authority_paths: set[tuple[object, ...]] = set()
        ring2_paths: set[tuple[object, ...]] = set()

        def collect_admission_paths(value: object, path: tuple[object, ...] = ()) -> None:
            if isinstance(value, BaseModel):
                if isinstance(value, AuthorityBoundary):
                    authority_paths.add(path)
                ring2_paths.update(
                    (*path, field_name)
                    for field_name in getattr(type(value), "ring2_fields", frozenset())
                )
                for field_name in type(value).model_fields:
                    collect_admission_paths(
                        getattr(value, field_name),
                        (*path, field_name),
                    )
            elif isinstance(value, Mapping):
                for key, child in value.items():
                    collect_admission_paths(child, (*path, key))
            elif isinstance(value, list | tuple):
                for index, child in enumerate(value):
                    collect_admission_paths(child, (*path, index))

        collect_admission_paths(contract)

        def limit_output_authority(
            value: object,
            path: tuple[object, ...] = (),
        ) -> object:
            """Remove all typed authority and Ring-2 claims before persistence."""
            if path in authority_paths or path in ring2_paths:
                return None
            if isinstance(value, Mapping):
                limited: dict[str, object] = {}
                for key, item in value.items():
                    if key == "authority_derivation_traces":
                        limited[key] = []
                    else:
                        limited[key] = limit_output_authority(item, (*path, key))
                return limited
            if isinstance(value, list):
                return [
                    limit_output_authority(item, (*path, index)) for index, item in enumerate(value)
                ]
            return value

        limited_payload = limit_output_authority(payload)
        if not isinstance(limited_payload, dict):
            raise TypeError("workspace output admission must produce an object")
        limited_payload["decision_grade"] = "unsupported"
        limited_payload["evidence_kind"] = None
        limited_payload["evidence_ladder_rung"] = "none"
        # Revalidate the same schema version after recursively limiting nested
        # SearchLedger and ArtifactEnvelope boundaries. Proofs and refs are then
        # constructed only from this admitted projection below.
        admitted_contract = type(contract).model_validate(limited_payload)
        assert_ring2_verifier_provenance(
            admitted_contract,
            context={"writer_role": "workspace_candidate_output"},
        )
        return admitted_contract

    @staticmethod
    def _workspace_loop_authority_projection(
        *,
        terminal_kind: str,
        has_authority_boundary: bool,
        authority_withheld_for_execution_scope: bool,
        search_exit_ref: str,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        admissible_terminal = terminal_kind in {
            SearchTerminalKind.GROUNDED_ADMISSIBLE,
            SearchTerminalKind.GROUNDED_PARTIAL_ADMISSIBLE,
            SearchTerminalKind.GROUNDED_ABSTENTION,
        }
        if has_authority_boundary and admissible_terminal:
            gate = {
                "name": "slice0_estimate_scope_only",
                "code": "slice0_estimate_scope_only",
                "status": "warn",
                "layer": "pdc.gy",
                "phase": "workspace_loop",
                "message": (
                    "Slice 0 may carry verifier-stamped estimate-port authority, "
                    "but not design or production authority."
                ),
                "blocking": False,
                "evidence_ref": search_exit_ref,
            }
            return (
                "verifier_stamped",
                {
                    "quality_status": "warn",
                    "approval_state": "candidate_only",
                    "approval_ready": False,
                    "quality_gates": [gate],
                    "blocking_quality_failures": [],
                    "evidence_refs": {},
                },
                {
                    "state": "candidate_only",
                    "eligible": False,
                    "reasons": ["slice0_estimate_scope_only"],
                },
            )

        # The absence of a boundary does not identify a failed search: output
        # admission also removes a valid boundary when execution scope is unknown.
        # Preserve actual repair/acquisition terminals and disclose that distinct
        # cause only for an owner-produced admissible terminal.
        if authority_withheld_for_execution_scope and admissible_terminal:
            code = "control_job_execution_scope_not_established"
            gate = {
                "name": code,
                "code": code,
                "status": "warn",
                "layer": "pdc.gy",
                "phase": "workspace_loop",
                "message": (
                    "Candidate computation completed; authority is withheld because "
                    "the creating job's execution scope is not established."
                ),
                "blocking": False,
                "evidence_ref": search_exit_ref,
            }
            return (
                "candidate_only",
                {
                    "quality_status": "warn",
                    "approval_state": "candidate_only",
                    "approval_ready": False,
                    "quality_gates": [gate],
                    "blocking_quality_failures": [],
                    "evidence_refs": {},
                },
                {"state": "candidate_only", "eligible": False, "reasons": [code]},
            )

        if terminal_kind == SearchTerminalKind.A_SPEC_GAP:
            code = SearchTerminalKind.A_SPEC_GAP.value
            message = (
                "Required method specification or verifier evidence is missing; "
                "the result remains candidate-only."
            )
            next_action = (
                "Supply the specification or verification named by the search exit, "
                "then rerun the search."
            )
        elif terminal_kind == "acquisition_required":
            code = "acquisition_required"
            message = (
                "The loop reached an acquisition_required terminal; Ring-2 authority is withheld "
                "until the named missing distribution is acquired by an approved producer."
            )
            next_action = "Run an approved acquisition producer for the named missing distribution."
        else:
            code = "search_ceiling_repair_required"
            message = "The loop reached a search repair terminal; Ring-2 authority is withheld."
            next_action = "Repair search recall/freshness before authority use."
        gate = {
            "name": code,
            "code": code,
            "status": "fail",
            "layer": "pdc.gy",
            "phase": "workspace_loop",
            "message": message,
            "blocking": True,
            "evidence_ref": search_exit_ref,
            "next_action": next_action,
        }
        return (
            code if code == "acquisition_required" else "repair_required",
            {
                "quality_status": "fail",
                "approval_state": "candidate_only",
                "approval_ready": False,
                "quality_gates": [gate],
                "blocking_quality_failures": [
                    {
                        "gate": code,
                        "code": code,
                        "layer": "pdc.gy",
                        "phase": "workspace_loop",
                        "message": message,
                        "evidence_ref": search_exit_ref,
                    }
                ],
                "evidence_refs": {},
            },
            {
                "state": "candidate_only",
                "eligible": False,
                "reasons": [code],
            },
        )

    def _finalize_workspace_loop_run_proof(self, *, job_id: str, endpoint: str) -> None:
        """Persist this worker's completed control-store observation under its attempt fence.

        This worker finalizer does not observe the later served HTTP job-status GET. The
        proof records that route read as not established; callers and validators retain
        any actual HTTP receipt as a separate observation.
        """

        from polisyos.runtime.quality.authority import ProductionLoopRunProof

        record = self._control_store.current_execution_completed_job_record()
        if record.job_id != job_id:
            raise ValueError("control job final proof identity does not match handler")
        progress = dict(record.progress)
        if progress.get("authority_path") != "workspace_loop":
            return
        proof_payload = progress.get("production_loop_run_proof")
        if not isinstance(proof_payload, Mapping):
            return
        proof = ProductionLoopRunProof.model_validate(proof_payload)
        if endpoint != proof.endpoint:
            raise ValueError("control job final proof endpoint does not match request")
        observed_search_exit_ref = str(progress.get("search_exit_contract_ref") or "")
        contract_payload = progress.get("search_exit_contract")
        terminal_kind = None
        if isinstance(contract_payload, Mapping):
            terminal_state = contract_payload.get("terminal_state")
            if isinstance(terminal_state, Mapping):
                terminal_kind = terminal_state.get("kind")
        readback = {
            "surface": "control_plane_store",
            "read_method": "ControlPlaneStore.current_execution_completed_job_record",
            "requested_endpoint": endpoint,
            "job_id": record.job_id,
            "run_id": record.run_id,
            "observed_job_state": record.state,
            "observed_authority_path": progress.get("authority_path"),
            "observed_authority_result": progress.get("authority_result"),
            "observed_terminal_kind": terminal_kind,
            "observed_search_exit_contract_ref": observed_search_exit_ref,
            "matched_search_exit_contract_ref": (
                observed_search_exit_ref == proof.output_search_exit_contract_ref
            ),
        }
        if any(
            item.get("surface") == "control_plane_store"
            and item.get("read_method")
            == "ControlPlaneStore.current_execution_completed_job_record"
            and item.get("requested_endpoint") == endpoint
            and item.get("job_id") == record.job_id
            and item.get("run_id") == record.run_id
            and item.get("observed_job_state") == record.state
            and item.get("observed_search_exit_contract_ref") == observed_search_exit_ref
            for item in proof.surface_readbacks
        ):
            return
        surface_reads_checked = [
            name
            for name in proof.surface_reads_checked
            if name not in {"control_job_status", "runs_readback"}
        ]
        for observation in (
            "control_store_current_execution_completed_job_record",
            "served_control_job_status_not_established",
        ):
            if observation not in surface_reads_checked:
                surface_reads_checked.append(observation)
        final_proof = proof.model_copy(
            update={
                "control_store_state_transitions": (
                    self._control_store.list_job_state_transitions(job_id)
                ),
                "surface_reads_checked": surface_reads_checked,
                # The only read performed here is the worker's control-store read.
                # Replace any legacy route-labelled row instead of carrying it forward.
                "surface_readbacks": [readback],
            }
        )
        final_payload = final_proof.model_dump(mode="json", by_alias=True)
        final_ref = self._put_json_artifact(
            final_payload,
            kind="pdc.gy.production_loop_run_proof",
            schema_name="polisyos.runtime.ProductionLoopRunProof",
            schema_version="2.0",
        )
        self._control_store.publish_completed_job_proof(
            job_id=record.job_id,
            expected_progress=progress,
            proof_payload=final_payload,
            proof_ref=final_ref,
        )

    def _execute_legacy_shadow_workflow(
        self,
        state_payload: dict[str, Any],
        checkpoint_policy: str,
        *,
        job: ControlJobRecord,
    ) -> _LegacyShadowWorkflowResult:
        try:
            workflow_run = self._run_legacy_scientist_workflow(state_payload, job=job)
            graph_output_refs = workflow_run.graph_output_refs
        except _LegacyScientistWorkflowError as exc:
            progress = self._workflow_failure_progress(
                job=job,
                phase="legacy_workflow_failed",
                reason="Legacy workflow failed and cannot produce authority.",
                failure_code="legacy_workflow_failed_non_authority",
                failure_message=str(exc),
            )
            receipt = exc.graph_producer_receipt
            if receipt is not None:
                from polisyos.runtime.http.services.control.run_lifecycle import (
                    _RuntimeGraphProducerReceipt,
                )

                if type(receipt) is _RuntimeGraphProducerReceipt and receipt.is_runtime_minted():
                    diagnostic = receipt.diagnostic_model()
                    if diagnostic.emissions or diagnostic.inventory_truncated:
                        progress["method_execution_producer_diagnostic"] = diagnostic.model_dump(
                            mode="json"
                        )
            raise _WorkflowExecutionNonAuthorityError(
                str(exc),
                progress=progress,
            ) from exc
        except Exception as exc:
            progress = self._workflow_failure_progress(
                job=job,
                phase="legacy_workflow_failed",
                reason="Legacy workflow failed and cannot produce authority.",
                failure_code="legacy_workflow_failed_non_authority",
                failure_message=str(exc),
            )
            raise _WorkflowExecutionNonAuthorityError(str(exc), progress=progress) from exc
        progress = self._legacy_shadow_progress(
            job=job,
            phase="legacy_workflow_shadow",
            reason="Legacy workflow path is candidate-only until migrated behind WorkspaceLoop.",
        )
        return _LegacyShadowWorkflowResult(
            progress=progress,
            graph_output_refs=graph_output_refs,
            source_experiment_state_ref=workflow_run.source_experiment_state_ref,
            graph_producer_receipt=workflow_run.graph_producer_receipt,
        )

    def _legacy_shadow_progress(
        self,
        *,
        job: ControlJobRecord,
        phase: str,
        reason: str,
    ) -> dict[str, Any]:
        quality_scorecard = {
            "quality_status": "fail",
            "approval_state": "candidate_only",
            "approval_ready": False,
            "quality_gates": [
                {
                    "name": "legacy_shadow_candidate_only",
                    "code": "legacy_shadow_candidate_only",
                    "status": "fail",
                    "layer": "pdc.gy",
                    "phase": phase,
                    "message": reason,
                    "blocking": True,
                    "evidence_ref": None,
                    "next_action": (
                        "Route this entrypoint through WorkspaceLoop before authority use."
                    ),
                    "next_diagnostic_command": (
                        "uv run pytest tests/unit/runtime/http/test_workspace_loop_transition.py -q"
                    ),
                }
            ],
            "blocking_quality_failures": [
                {
                    "gate": "legacy_shadow_candidate_only",
                    "code": "legacy_shadow_candidate_only",
                    "layer": "pdc.gy",
                    "phase": phase,
                    "message": reason,
                    "next_action": (
                        "Route this entrypoint through WorkspaceLoop before authority use."
                    ),
                }
            ],
            "evidence_refs": {},
        }
        progress = {
            "state": "completed",
            "phase": phase,
            "runtime_state": "candidate_only",
            "authority_path": "legacy_shadow",
            "authority_result": "candidate_only",
            "legacy_path_disposition": "candidate_only_ring2_withheld",
            "run_id": job.run_id,
            "quality_scorecard": quality_scorecard,
            "approval_projection": {
                "state": "candidate_only",
                "eligible": False,
                "reasons": ["legacy_shadow_candidate_only"],
            },
        }
        return self._with_authority_surface_packet(
            progress,
            job=job,
            phase=phase,
            reason=reason,
            gate_code="legacy_shadow_candidate_only",
            authority_result="candidate_only",
            surface_result="candidate_only",
        )

    @staticmethod
    def _workflow_result_failed(result: Mapping[str, Any]) -> bool:
        failure_values = {
            str(result.get(key) or "").strip().casefold()
            for key in (
                "status",
                "state",
                "runtime_state",
                "execution_status",
                "workflow_status",
                "verdict",
            )
        }
        if failure_values & {"fail", "failed", "error", "errored"}:
            return True
        if result.get("ok") is False or result.get("success") is False:
            return True
        failure_payload = result.get("failure") or result.get("error")
        return isinstance(failure_payload, Mapping) or bool(str(failure_payload or "").strip())

    @staticmethod
    def _workflow_failure_message(result: Mapping[str, Any]) -> str:
        failure = result.get("failure")
        if isinstance(failure, Mapping):
            message = failure.get("message") or failure.get("error") or failure.get("code")
            if message:
                return str(message)
        for key in ("message", "error", "status", "state"):
            value = result.get(key)
            if value:
                return f"Workflow failed: {value}"
        return "Workflow failed."

    def _workflow_failure_progress(
        self,
        *,
        job: ControlJobRecord,
        phase: str,
        reason: str,
        failure_code: str,
        failure_message: str,
    ) -> dict[str, Any]:
        next_action = "Repair the workflow failure before any authority surface can consume it."
        quality_scorecard = {
            "quality_status": "fail",
            "approval_state": "candidate_only",
            "approval_ready": False,
            "quality_gates": [
                {
                    "name": failure_code,
                    "code": failure_code,
                    "status": "fail",
                    "layer": "pdc.gy",
                    "phase": phase,
                    "message": reason,
                    "blocking": True,
                    "evidence_ref": None,
                    "next_action": next_action,
                    "next_diagnostic_command": (
                        "uv run pytest tests/unit/runtime/http/test_workspace_loop_transition.py -q"
                    ),
                }
            ],
            "blocking_quality_failures": [
                {
                    "gate": failure_code,
                    "code": failure_code,
                    "layer": "pdc.gy",
                    "phase": phase,
                    "message": reason,
                    "next_action": next_action,
                }
            ],
            "evidence_refs": {},
        }
        progress = {
            "state": "failed",
            "phase": phase,
            "runtime_state": "blocked",
            "authority_path": "workflow_failure",
            "authority_result": "repair_required",
            "legacy_path_disposition": "blocked_workflow_failure_ring2_withheld",
            "run_id": job.run_id,
            "failure": {
                "code": failure_code,
                "layer": "scientist_workflow",
                "phase": phase,
                "message": failure_message,
                "retryable": False,
                "artifact_refs": {},
                "next_action": next_action,
            },
            "quality_scorecard": quality_scorecard,
            "approval_projection": {
                "state": "candidate_only",
                "eligible": False,
                "reasons": [failure_code],
            },
        }
        return self._with_authority_surface_packet(
            progress,
            job=job,
            phase=phase,
            reason=reason,
            gate_code=failure_code,
            authority_result="repair_required",
            surface_result="blocked",
        )

    @staticmethod
    def _non_authority_boundary(
        *,
        job: ControlJobRecord,
        gate_code: str,
        phase: str,
        reason: str,
    ) -> dict[str, Any]:
        boundary = AuthorityBoundary(
            boundary_id=f"runtime.{gate_code}.{job.job_id}",
            authoritative_for=["runtime_surface_downgrade"],
            may_not_use_for=[
                "approval_authority",
                "decision_authority",
                "design_recommendation_authority",
                "publication_authority",
                "runtime_closeout_authority",
                "scorecard_authority",
                "workflow_success_authority",
            ],
            source_authority="deterministic_producer",
            posture="shadow",
            rule_version_refs=["policyos.runtime.surface_authority_boundary.v1"],
            evidence_kind="elicitation",
            decision_grade="unsupported",
            evidence_basis=EvidenceBasis(
                method_refs=["runtime.control.workflow_transition", phase],
            ),
            known_limits=[reason],
        )
        return boundary.model_dump(mode="json")

    @staticmethod
    def _surface_packet(
        *,
        boundary: Mapping[str, Any],
        gate_code: str,
        phase: str,
        reason: str,
        authority_result: str,
        surface_result: str,
    ) -> dict[str, Any]:
        boundary_id = str(boundary.get("boundary_id") or "")
        may_not_use_for = list(boundary.get("may_not_use_for") or [])
        decision_grade = str(boundary.get("decision_grade") or "unsupported")
        evidence_kind = str(boundary.get("evidence_kind") or "elicitation")
        surface_names = (
            "run",
            "artifact",
            "lineage",
            "export",
            "dashboard",
            "public_packet",
        )
        surfaces = {
            surface: {
                "surface": surface,
                "status": surface_result,
                "authority_result": surface_result,
                "consumed_boundary_id": boundary_id,
                "boundary_source": "AuthorityBoundary",
                "decision_grade": decision_grade,
                "evidence_kind": evidence_kind,
                "may_not_use_for": may_not_use_for,
                "reason": reason,
            }
            for surface in surface_names
        }
        return {
            "schema_version": "policyos.runtime.authority_surface_packet.v1",
            "phase": phase,
            "gate_code": gate_code,
            "authority_result": authority_result,
            "boundary": dict(boundary),
            "surfaces": surfaces,
        }

    def _with_authority_surface_packet(
        self,
        progress: dict[str, Any],
        *,
        job: ControlJobRecord,
        phase: str,
        reason: str,
        gate_code: str,
        authority_result: str,
        surface_result: str,
    ) -> dict[str, Any]:
        boundary = self._non_authority_boundary(
            job=job,
            gate_code=gate_code,
            phase=phase,
            reason=reason,
        )
        packet = self._surface_packet(
            boundary=boundary,
            gate_code=gate_code,
            phase=phase,
            reason=reason,
            authority_result=authority_result,
            surface_result=surface_result,
        )
        progress["authority_boundary"] = boundary
        progress["authority_surface_packet"] = packet
        progress["surface_authority"] = packet["surfaces"]
        progress["public_packet"] = {
            "authority_boundary": boundary,
            "projection": packet["surfaces"]["public_packet"],
        }
        progress["export_projection"] = packet["surfaces"]["export"]
        progress["lineage_projection"] = packet["surfaces"]["lineage"]
        progress["artifact_projection"] = packet["surfaces"]["artifact"]
        artifacts_index = progress.get("artifacts_index")
        if isinstance(artifacts_index, Mapping):
            progress["artifacts_index"] = {
                **dict(artifacts_index),
                "authority_boundary": str(boundary["boundary_id"]),
                "authority_surface_packet": "progress.authority_surface_packet",
            }
        else:
            progress["artifacts_index"] = {
                "authority_boundary": str(boundary["boundary_id"]),
                "authority_surface_packet": "progress.authority_surface_packet",
            }

        quality_scorecard = progress.get("quality_scorecard")
        if isinstance(quality_scorecard, Mapping):
            scorecard = dict(quality_scorecard)
            scorecard["authority_boundary"] = boundary
            scorecard["authority_surface_packet"] = packet
            scorecard["approval_ready"] = False
            scorecard["approval_state"] = "candidate_only"
            for field in ("quality_gates", "blocking_quality_failures"):
                rows = scorecard.get(field)
                if isinstance(rows, list):
                    scorecard[field] = [
                        {
                            **dict(row),
                            "authority_refs": {
                                **dict(row.get("authority_refs") or {}),
                                "authority_boundary": str(boundary["boundary_id"]),
                            },
                        }
                        if isinstance(row, Mapping)
                        else row
                        for row in rows
                    ]
            progress["quality_scorecard"] = scorecard
        failure = progress.get("failure")
        if isinstance(failure, Mapping):
            progress["failure"] = {
                **dict(failure),
                "authority_refs": {
                    **dict(failure.get("authority_refs") or {}),
                    "authority_boundary": str(boundary["boundary_id"]),
                },
            }
        return progress

    @staticmethod
    def _input_artifact_refs(state_payload: dict[str, Any]) -> list[str]:
        refs: list[str] = []
        inputs = state_payload.get("inputs")
        if not isinstance(inputs, Mapping):
            return refs
        for value in inputs.values():
            if isinstance(value, Mapping):
                artifact_id = value.get("artifact_id")
                if isinstance(artifact_id, str):
                    refs.append(artifact_id)
            elif isinstance(value, str):
                refs.append(value)
            else:
                artifact_id = getattr(value, "artifact_id", None)
                if artifact_id is not None:
                    refs.append(str(artifact_id))
        return refs

    @staticmethod
    def _typed_workflow_input_refs(
        state_payload: dict[str, Any],
    ) -> list[tuple[str, ArtifactRef, str]]:
        """Keep each workflow input bound to its declared slot and selected view."""
        from polisyos.core.artifacts import ArtifactRef
        from polisyos.runtime.http.services._control_contracts import (
            _DATA_SOURCE_KEYS,
            _OPTIONAL_INPUT_KEYS,
        )

        inputs = state_payload.get("inputs")
        if not isinstance(inputs, Mapping):
            return []
        declared_kinds = {**_DATA_SOURCE_KEYS, **_OPTIONAL_INPUT_KEYS}
        typed_refs: list[tuple[str, ArtifactRef, str]] = []
        for slot, raw_ref in inputs.items():
            expected_kind = declared_kinds.get(slot)
            if expected_kind is None:
                raise ValueError("workspace_loop_input_slot_unknown")
            try:
                if isinstance(raw_ref, ArtifactRef):
                    ref = raw_ref
                elif isinstance(raw_ref, Mapping):
                    ref = ArtifactRef.model_validate(raw_ref)
                else:
                    raise TypeError("workflow input ref must be a typed ArtifactRef")
            except (TypeError, ValueError) as exc:
                raise ValueError("workspace_loop_input_ref_invalid") from exc
            if ref.kind != expected_kind:
                raise ValueError("workspace_loop_input_kind_mismatch")
            if ref.media_type != "application/json":
                raise ValueError("workspace_loop_input_media_type_mismatch")
            typed_refs.append((str(slot), ref, expected_kind))
        return typed_refs

    def _resolved_input_artifact_payloads(
        self,
        state_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Resolve typed workflow inputs from their exact, content-verified CAS views."""
        from polisyos.core.artifacts import validate_core_model_json_artifact
        from polisyos.core.contracts import DataSnapshot

        payloads: dict[str, Any] = {}
        for slot, artifact_ref, expected_kind in self._typed_workflow_input_refs(state_payload):
            manifest, payload = self._read_verified_workflow_input_payload(
                slot=slot,
                artifact_ref=artifact_ref,
                expected_kind=expected_kind,
            )
            if slot == "data_snapshot_ref":
                try:
                    snapshot = validate_core_model_json_artifact(
                        DataSnapshot, self._artifact_store, artifact_ref
                    )
                except (TypeError, ValueError) as exc:
                    raise ValueError("workspace_loop_data_snapshot_invalid") from exc
                from polisyos.runtime.quality.data_snapshot_lineage import (
                    validate_data_snapshot_owner_lineage,
                )

                try:
                    validate_data_snapshot_owner_lineage(
                        self._artifact_store,
                        artifact_ref,
                        snapshot,
                    )
                except (OSError, TypeError, ValueError, RuntimeError) as exc:
                    raise ValueError("workspace_loop_data_snapshot_owner_lineage_invalid") from exc
                source_ref = snapshot.data_ref
                source_manifest = self._artifact_store.get_manifest(source_ref)
                if (
                    source_manifest.artifact_schema is None
                    or not source_manifest.artifact_schema.name
                ):
                    raise ValueError("workspace_loop_data_snapshot_source_schema_missing")
                source_verification = self._artifact_store.verify(source_ref)
                if not source_verification.ok:
                    raise ValueError("workspace_loop_data_snapshot_source_integrity_failed")
                if source_ref.manifest_profile_sha256 is not None and not any(
                    edge.artifact_id == source_ref.artifact_id
                    and edge.manifest_profile_sha256 == source_ref.manifest_profile_sha256
                    for edge in manifest.inputs
                ):
                    raise ValueError("workspace_loop_data_snapshot_source_profile_unbound")
            payloads[str(artifact_ref.artifact_id)] = dict(payload)
        return payloads

    def _read_verified_workflow_input_payload(
        self,
        *,
        slot: str,
        artifact_ref: ArtifactRef,
        expected_kind: str,
    ) -> tuple[ArtifactManifest, Mapping[str, Any]]:
        """Admit one workflow input using its exact selected CAS view."""

        manifest = read_core_manifest_profile(self._artifact_store, artifact_ref)[0]
        if manifest.kind != expected_kind:
            raise ValueError("workspace_loop_input_kind_mismatch")
        if manifest.media_type != artifact_ref.media_type:
            raise ValueError("workspace_loop_input_media_type_mismatch")
        schema = manifest.artifact_schema
        if slot == "registry_bundle_ref":
            if schema is not None:
                raise ValueError("workspace_loop_registry_bundle_schema_unexpected")
            # The registry builder deliberately emits an unversioned bundle
            # of typed selected registry refs. Require its real owner contract
            # and reopen the selected children before passing it downstream.
            from polisyos.core.registry import (
                load_registry_bundle_content,
                load_registry_bundle_payload,
            )

            if (
                artifact_ref.manifest_profile_sha256 is None
                or manifest.kind != "core.registry_bundle"
            ):
                raise ValueError("workspace_loop_registry_bundle_unselected")
            bundle = load_registry_bundle_payload(self._artifact_store, artifact_ref)
            for role in type(bundle).model_fields:
                child = getattr(bundle, role)
                if child is None:
                    continue
                edges = [edge for edge in manifest.inputs if edge.role == role]
                if (
                    child.manifest_profile_sha256 is None
                    or len(edges) != 1
                    or edges[0].artifact_id != child.artifact_id
                    or edges[0].manifest_profile_sha256 != child.manifest_profile_sha256
                ):
                    raise ValueError("workspace_loop_registry_bundle_child_unbound")
            load_registry_bundle_content(self._artifact_store, artifact_ref)
        elif schema is None or not schema.name or not schema.version:
            raise ValueError("workspace_loop_input_schema_missing")
        if slot == "data_snapshot_ref":
            from polisyos.core.contracts.fabric import DATA_SNAPSHOT_LINEAGE_SCHEMA_VERSION

            if schema.name != "polisyos.core.DataSnapshot" or schema.version not in {
                "0.2.0",
                DATA_SNAPSHOT_LINEAGE_SCHEMA_VERSION,
            }:
                raise ValueError("workspace_loop_input_schema_mismatch")
        verification = self._artifact_store.verify(artifact_ref)
        if not verification.ok:
            raise ValueError("workspace_loop_input_integrity_failed")
        payload = read_core_json_artifact(self._artifact_store, artifact_ref).value
        if not isinstance(payload, Mapping):
            raise ValueError("workspace_loop_input_payload_invalid")
        return manifest, payload
