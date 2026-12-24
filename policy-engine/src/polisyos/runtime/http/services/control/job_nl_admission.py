"""Natural-language control-job admission facet."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import nullcontext
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from polisyos.runtime.http.services.control.job_nl_context import _ControlNLJobContext
from polisyos.runtime.quality.evaluation_modes import ExecutionIntentBand
from polisyos.scientist.orchestration.engine import BudgetLedgerProducerRunBinding

from ..control_plane_store import ControlJobLeaseLostError
from .job_scope_admission import _NL_JOB_OWNER_CONTEXT_KEYS
from .selected_llm_profile import (
    AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY,
    RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY,
    SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY,
    RetainedUserLLMProfileChoice,
)

if TYPE_CHECKING:
    from collections.abc import AbstractContextManager
    from pathlib import Path

    from polisyos.core import run
    from polisyos.core.artifacts import ArtifactRef
    from polisyos.runtime.quality import DesignProblem
    from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContext
    from polisyos.scientist import AuthorizedNLAdvisoryMemoryRequest

    from ..control_plane_store import (
        ControlJobExecutionAdmission,
        ControlJobExecutionScope,
        ControlJobRecord,
    )
    from .job_scope_admission import _ControlEvaluationSafetyResult


def _resolve_nl_job_execution_intent(
    *,
    intent_band: ExecutionIntentBand,
    execution_intent_binding: Mapping[str, Any],
    evaluation_safety: _ControlEvaluationSafetyResult | None,
) -> str:
    """Resolve the already-admitted execution band without changing its owner."""
    if intent_band is ExecutionIntentBand.EVAL_SAFETY_REQUIRED:
        if evaluation_safety is None:
            raise RuntimeError("nl_job_execution_intent_not_established")
        if evaluation_safety.execution_context is None:
            raise RuntimeError("eval_safety_execution_context_not_established")
        execution_intent = evaluation_safety.execution_context.evaluation_mode
        if execution_intent_binding.get("canonical_mode") != execution_intent:
            raise RuntimeError("nl_job_execution_intent_not_established")
    elif intent_band is ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT:
        if execution_intent_binding.get("canonical_mode") != "simulate_only":
            raise RuntimeError("nl_job_execution_intent_not_established")
        execution_intent = "simulate_only"
    elif intent_band in {
        ExecutionIntentBand.CANDIDATE_ONLY,
        ExecutionIntentBand.DATA_TRUST_REQUIRED,
    }:
        if intent_band is ExecutionIntentBand.CANDIDATE_ONLY and (
            execution_intent_binding.get("canonical_mode") is not None
        ):
            raise RuntimeError("nl_job_execution_intent_not_established")
        if intent_band is ExecutionIntentBand.DATA_TRUST_REQUIRED and (
            execution_intent_binding.get("canonical_mode")
            not in {"retrospective", "measurement_audit"}
        ):
            raise RuntimeError("nl_job_execution_intent_not_established")
        execution_intent = "candidate_only"
    else:
        raise RuntimeError("nl_job_execution_intent_not_established")
    return execution_intent


def _candidate_simulation_is_current(
    *,
    candidate_simulation_context_binding: dict[str, object],
    admission_owner: object,
    configured_candidate_owner: bool,
    bound_tenant_id: str | None,
    bound_cell_id: str | None,
    job: ControlJobRecord,
    repo_root: Path | None,
) -> bool:
    """Recompute the selected profile/context under the live worker lease."""

    from polisyos.core.artifacts import (
        ArtifactRef,
        artifact_ref_identity_key,
    )
    from polisyos.runtime.quality import DesignProblem
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateSimulationContextHandoff,
        CandidateSimulationContextOffer,
        candidate_simulation_profile_ref,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        ConfiguredCandidateSimulationContextAdmissionOwner,
        CycleSubstrateContextArtifactOwner,
        VerifiedNLJobScope,
        cycle_job_design_problem_ref,
        cycle_job_profile_selection_ref,
        is_supported_cycle_substrate_context_job_artifact,
    )

    binding = candidate_simulation_context_binding
    handoff = binding.get("handoff")
    context_owner = binding.get("context_owner")
    context_ref = binding.get("context_ref")
    problem = binding.get("problem")
    verified_scope = binding.get("verified_nl_job_scope")
    admitted_offer = binding.get("offer")
    if (
        not configured_candidate_owner
        or type(admission_owner) is not ConfiguredCandidateSimulationContextAdmissionOwner
        or type(handoff) is not CandidateSimulationContextHandoff
        or type(context_owner) is not CycleSubstrateContextArtifactOwner
        or type(context_ref) is not ArtifactRef
        or type(problem) is not DesignProblem
        or type(verified_scope) is not VerifiedNLJobScope
        or not verified_scope._was_issued_by_verified_nl_execution_owner
        or type(admitted_offer) is not CandidateSimulationContextOffer
    ):
        return False
    try:
        current_context_job = context_owner.resolve_for_current_job(
            context_ref,
            problem=problem,
            repo_root=repo_root,
            verified_nl_job_scope=verified_scope,
        )
    except ControlJobLeaseLostError:
        return False
    current_offer = admission_owner.admit_context(
        problem=problem,
        job_id=str(job.job_id),
        run_id=str(job.run_id),
        tenant_id=bound_tenant_id,
        cell_id=bound_cell_id,
    )
    if (
        type(current_offer) is not CandidateSimulationContextOffer
        or not is_supported_cycle_substrate_context_job_artifact(current_context_job)
    ):
        return False
    expected_problem_ref = cycle_job_design_problem_ref(problem)
    return (
        cycle_job_profile_selection_ref(problem) == handoff.profile.profile_selection_ref
        and current_offer.profile == admitted_offer.profile
        and current_offer.profile == handoff.profile
        and current_offer.profile_config_ref
        == admitted_offer.profile_config_ref
        == handoff.profile_config_ref
        == candidate_simulation_profile_ref(handoff.profile)
        and current_offer.context == admitted_offer.context
        and current_offer.context == handoff.context
        and current_offer.model_declaration
        == admitted_offer.model_declaration
        == handoff.model_declaration
        and current_offer.model_declaration_ref
        == admitted_offer.model_declaration_ref
        == handoff.model_declaration_ref
        and current_offer.ncm_ref == admitted_offer.ncm_ref == handoff.ncm_ref
        and current_context_job.design_problem_ref == expected_problem_ref
        and current_context_job.problem == problem
        and current_context_job.context == current_offer.context
        and current_context_job.job_id == handoff.job_id == str(job.job_id)
        and current_context_job.run_id == handoff.run_id == str(job.run_id)
        and current_context_job.tenant_id == handoff.tenant_id == bound_tenant_id
        and current_context_job.cell_id == handoff.cell_id == bound_cell_id
        and artifact_ref_identity_key(context_ref)
        == artifact_ref_identity_key(handoff.context_job_ref)
    )


class ControlNLJobAdmissionMixin:
    """Prepare typed inputs and currentness callbacks for NL job execution."""

    def _prepare_control_nl_advisory_memory_request(
        self,
        *,
        job: ControlJobRecord,
        execution_scope: ControlJobExecutionScope,
        payload: Mapping[str, Any],
        execution_intent_binding: Mapping[str, Any],
    ) -> AuthorizedNLAdvisoryMemoryRequest | None:
        """Carry an explicit advisory-memory opt-in from the selected request owner."""
        memory_use_intent = payload.get("memory_use_intent")
        if memory_use_intent is None:
            return None
        if memory_use_intent != "advisory_run_memory.v1":
            raise ValueError("nl_advisory_memory_request_not_established")

        from polisyos.core.artifacts import ArtifactRef
        from polisyos.scientist import AuthorizedNLAdvisoryMemoryRequest

        if (
            execution_scope.status != "established"
            or not execution_scope.tenant_id
            or not execution_scope.cell_id
            or not execution_scope.actor_subject
            or execution_scope.actor_authenticated is not True
            or execution_scope.actor_subject != job.submitted_by
            or not job.run_id
            or payload.get("run_id") != job.run_id
            or payload.get("tenant_id") != execution_scope.tenant_id
            or payload.get("cell_id") != execution_scope.cell_id
        ):
            raise ValueError("nl_advisory_memory_request_scope_not_established")

        request_snapshot = payload.get("nl_request_snapshot")
        snapshot_request = (
            request_snapshot.get("request") if isinstance(request_snapshot, Mapping) else None
        )
        if (
            not isinstance(snapshot_request, Mapping)
            or snapshot_request.get("memory_use_intent") != memory_use_intent
        ):
            raise ValueError("nl_advisory_memory_request_snapshot_not_established")

        raw_roles = execution_intent_binding.get("actor_roles")
        authorization_receipt = execution_intent_binding.get("authorization_receipt")
        if (
            execution_intent_binding.get("job_id") != job.job_id
            or execution_intent_binding.get("run_id") != job.run_id
            or execution_intent_binding.get("admission_status") != "established"
            or execution_intent_binding.get("actor_subject") != execution_scope.actor_subject
            or execution_intent_binding.get("actor_authenticated") is not True
            or execution_intent_binding.get("tenant_id") != execution_scope.tenant_id
            or execution_intent_binding.get("cell_id") != execution_scope.cell_id
            or not isinstance(raw_roles, (tuple, list))
            or tuple(raw_roles) != execution_scope.actor_roles
            or not isinstance(authorization_receipt, Mapping)
            or authorization_receipt != payload.get("nl_authorization_receipt")
        ):
            raise ValueError("nl_advisory_memory_request_authorization_not_established")

        created = self._control_store.get_job_created_event_payload(job.job_id)
        if (
            created.get("job_id") != job.job_id
            or created.get("run_id") != job.run_id
            or created.get("job_kind") != "natural_language_run"
            or created.get("payload_ref") != job.payload_ref
            or created.get("submitted_by") != job.submitted_by
            or created.get("execution_scope") != self._execution_scope_payload(execution_scope)
            or created.get("execution_intent_binding") != payload.get("execution_intent_binding")
            or created.get("intent_digest") != execution_intent_binding.get("intent_digest")
        ):
            raise ValueError("nl_advisory_memory_request_creation_event_mismatch")
        try:
            authorized_request_ref = ArtifactRef.model_validate(
                created["nl_request_payload_artifact_ref"], strict=True
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("nl_advisory_memory_request_selected_ref_not_established") from error
        if (
            str(authorized_request_ref.artifact_id) != job.payload_ref
            or authorized_request_ref.kind != "runtime.control_job_payload.natural_language_run"
            or authorized_request_ref.media_type != "application/json"
            or authorized_request_ref.manifest_profile_sha256 is None
            or not self._artifact_store.verify(authorized_request_ref).ok
        ):
            raise ValueError("nl_advisory_memory_request_selected_ref_not_established")

        return AuthorizedNLAdvisoryMemoryRequest(
            control_job_id=job.job_id,
            job_run_id=job.run_id,
            tenant_id=execution_scope.tenant_id,
            cell_id=execution_scope.cell_id,
            actor_subject=execution_scope.actor_subject,
            authorized_request_ref=authorized_request_ref,
        )

    def _prepare_control_nl_job_context(
        self,
        *,
        job: ControlJobRecord,
        admission: ControlJobExecutionAdmission,
        execution_scope: ControlJobExecutionScope,
        payload: dict[str, Any],
        capability_manifest_ref: str,
        execution_intent_binding: dict[str, Any],
        core_run_id: str | None,
        core_run_context: run.RunContext | None,
        start_core_attempt_callback: Callable[[], tuple[str, run.RunContext]],
    ) -> _ControlNLJobContext | None:
        """Build all stages of the admitted NL worker context in order."""
        context = self._prepare_control_nl_job_intent(
            job=job,
            admission=admission,
            execution_scope=execution_scope,
            payload=payload,
            capability_manifest_ref=capability_manifest_ref,
            execution_intent_binding=execution_intent_binding,
            core_run_id=core_run_id,
            core_run_context=core_run_context,
            start_core_attempt_callback=start_core_attempt_callback,
        )
        if context is None:
            return None
        self._prepare_control_nl_temporal_context(context)
        self._prepare_control_nl_candidate_context(context)
        self._prepare_control_nl_budget_context(context)
        return context

    def _prepare_control_nl_job_intent(
        self,
        *,
        job: ControlJobRecord,
        admission: ControlJobExecutionAdmission,
        execution_scope: ControlJobExecutionScope,
        payload: dict[str, Any],
        capability_manifest_ref: str,
        execution_intent_binding: dict[str, Any],
        core_run_id: str | None,
        core_run_context: run.RunContext | None,
        start_core_attempt_callback: Callable[[], tuple[str, run.RunContext]],
    ) -> _ControlNLJobContext | None:
        """Resolve policy intent, evaluation-safety admission, and compiler inputs."""
        from polisyos.core.contracts import NaturalLanguageRunRequest

        raw_selection = payload.get("exploratory_question_selection")
        case_opening = None
        raw_snapshot = payload.get("nl_request_snapshot")
        raw_request = raw_snapshot.get("request") if isinstance(raw_snapshot, Mapping) else None
        from polisyos.runtime.quality.problem_framing import (
            FRAMING_CONTEXT_KEY,
            ProblemFramingRepository,
        )

        stored_context = payload.get("context")
        submitted_context = raw_request.get("context") if isinstance(raw_request, Mapping) else None
        if any(
            isinstance(item, Mapping) and FRAMING_CONTEXT_KEY in item
            for item in (stored_context, submitted_context)
        ):
            from .framing_proposals import FramingProposals

            FramingProposals(
                ProblemFramingRepository(self._artifact_store),
                self._control_store,
                execution_scope.tenant_id,
                execution_scope.cell_id,
                execution_scope.actor_subject,
                live_profiles=self._registry_providers.framing_live_profiles,
            ).require_queued_selection(stored_context, raw_request=raw_request)
        if raw_selection is not None:
            if not isinstance(raw_request, Mapping):
                raise ValueError("nl_o2_case_authorized_request_snapshot_missing")
            request = NaturalLanguageRunRequest.model_validate(dict(raw_request))
            selection = request.exploratory_question_selection
            if (
                selection is None
                or selection.model_dump(mode="json") != raw_selection
                or execution_intent_binding.get("intent_band")
                != ExecutionIntentBand.CANDIDATE_ONLY.value
                or job.effective_execution_profile != "dev"
            ):
                raise ValueError("nl_o2_case_candidate_only_binding_mismatch")
            self._validate_exploratory_question_request_shape(request)
            case_opening = self._resolve_exploratory_question_case_opening(
                selection,
                recipient_identity=execution_scope.actor_subject,
                tenant_id=execution_scope.tenant_id,
                cell_id=execution_scope.cell_id,
            )
            if request.request != case_opening.question.display_label:
                raise ValueError("nl_o2_case_opening_request_text_mismatch")
            self._validate_exploratory_question_context(
                request.context,
                selected_question=case_opening.question.display_label,
            )
        else:
            raw_context = payload.get("context")
            self._validate_exploratory_question_context(
                raw_context if isinstance(raw_context, Mapping) else {},
                selected_question=None,
            )
        advisory_memory_request = self._prepare_control_nl_advisory_memory_request(
            job=job,
            execution_scope=execution_scope,
            payload=payload,
            execution_intent_binding=execution_intent_binding,
        )
        context: _ControlNLJobContext | None = None

        def record_advisory_memory_request(run_context: run.RunContext) -> None:
            if advisory_memory_request is None:
                return
            request_ref = advisory_memory_request.authorized_request_ref
            if request_ref not in run_context.run_manifest.inputs:
                run_context.add_input(request_ref)

        def start_core_attempt_for_nl() -> tuple[str, run.RunContext]:
            nonlocal core_run_id, core_run_context
            core_run_id, core_run_context = start_core_attempt_callback()
            record_advisory_memory_request(core_run_context)
            if context is not None:
                context.core_run_id = core_run_id
                context.core_run_context = core_run_context
            return core_run_id, core_run_context

        intent_band = ExecutionIntentBand(str(execution_intent_binding["intent_band"]))
        evaluation_safety = None
        if intent_band is ExecutionIntentBand.EVAL_SAFETY_REQUIRED:
            start_core_attempt_for_nl()
            evaluation_safety = self._admit_evaluation_safety_attempt(
                extension_payload=cast("Mapping[str, Any]", payload.get("context") or {}),
                job=job,
                payload=payload,
                execution_scope=execution_scope,
            )
            if evaluation_safety is not None and evaluation_safety.blocked:
                self._finish_blocked_evaluation_safety_attempt(
                    result=evaluation_safety,
                    job=job,
                    payload=payload,
                    execution_scope=execution_scope,
                    capability_manifest_ref=capability_manifest_ref,
                    core_run_id=core_run_id,
                    core_run_context=core_run_context,
                )
                return None
        execution_intent = _resolve_nl_job_execution_intent(
            intent_band=intent_band,
            execution_intent_binding=execution_intent_binding,
            evaluation_safety=evaluation_safety,
        )
        execution_intent_limitation = (
            "data_trust_owner_not_established"
            if intent_band is ExecutionIntentBand.DATA_TRUST_REQUIRED
            else None
        )
        model_rows = payload.get("llm_models")
        model_name = str(model_rows[0]) if isinstance(model_rows, list) and model_rows else ""
        if not model_name:
            raise RuntimeError("llm_model_unconfigured")
        selected_profile_payload = payload.get("selected_llm_profile")
        selected_profile_context: dict[str, str] | None = None
        selected_profile_registry: object | None = None
        retained_profile_choice: RetainedUserLLMProfileChoice | None = None
        from .nl_fixture_bridge import (
            LOCAL_FIXTURE_CONTEXT,
            LocalNLAuthenticatedJob,
            LocalNLFixtureJob,
            local_fixture_issuer,
        )

        fixture_job = None
        if selected_profile_payload is None:
            from polisyos.scientist import is_llm_simulation_mode_enabled

            if not is_llm_simulation_mode_enabled():
                raise RuntimeError("llm_profile_selection_required")
        if selected_profile_payload is not None:
            from polisyos.scientist import GatewayLLMConfig, is_llm_simulation_mode_enabled

            from .._control_llm_queue import PROFILE_KEY
            from .selected_llm_profile import (
                gateway_config_for_selected_profile,
                retain_user_llm_profile_choice,
                verify_selected_profile_payload,
            )

            try:
                selected_profile, profile = verify_selected_profile_payload(
                    selected_profile_payload,
                    self._registry_providers.model_profiles,
                    model_id=model_name,
                )
                creation = self._control_store.get_job_created_event_payload(job.job_id)
                if creation.get(PROFILE_KEY) != selected_profile.profile_fingerprint:
                    raise ValueError("nl_queue_profile_binding_mismatch")
                request_snapshot = payload.get("nl_request_snapshot")
                snapshot_request = (
                    request_snapshot.get("request")
                    if isinstance(request_snapshot, Mapping)
                    else None
                )
                snapshot_profile_ids = (
                    snapshot_request.get("llm_profile_ids")
                    if isinstance(snapshot_request, Mapping)
                    else None
                )
                snapshot_models = (
                    request_snapshot.get("normalized_llm_models")
                    if isinstance(request_snapshot, Mapping)
                    else None
                )
                if snapshot_profile_ids != [selected_profile.profile_id] or snapshot_models != [
                    selected_profile.model_id
                ]:
                    raise ValueError("llm_profile_selection_request_snapshot_mismatch")
                if not isinstance(request_snapshot, Mapping):
                    raise ValueError("llm_profile_selection_request_snapshot_mismatch")
                retained_profile_choice = retain_user_llm_profile_choice(
                    selected_profile,
                    request_snapshot,
                )
                config = GatewayLLMConfig.from_env()
                if not is_llm_simulation_mode_enabled():
                    resolved_config = gateway_config_for_selected_profile(
                        selected_profile,
                        profile,
                        config,
                        profile_registry=self._registry_providers.model_profiles,
                    )
                    question = payload.get("request")
                    issuer = local_fixture_issuer(
                        self,
                        selected_profile,
                        resolved_config,
                        profile=job.effective_execution_profile,
                        question=question,
                    )
                    if (
                        issuer is None
                        or type(question) is not str
                        or not isinstance(snapshot_request, Mapping)
                        or snapshot_request.get("request") != question
                        or not execution_scope.actor_roles
                    ):
                        raise ValueError("llm_profile_dispatch_admission_not_established")
                    fixture_job = LocalNLFixtureJob(
                        issuer,
                        LocalNLAuthenticatedJob(
                            tenant_id=execution_scope.tenant_id,
                            cell_id=execution_scope.cell_id,
                            job_id=str(job.job_id),
                            run_id=str(job.run_id),
                            actor_id=execution_scope.actor_subject,
                            role=",".join(sorted(execution_scope.actor_roles)),
                        ),
                        question,
                    )
            except (TypeError, ValueError) as exc:
                raise RuntimeError(str(exc) or "llm_profile_selection_not_current") from exc
            selected_profile_context = selected_profile.as_payload()
            selected_profile_registry = self._registry_providers.model_profiles
        raw_candidate_context = payload.get("context")
        candidate_context = (
            dict(raw_candidate_context) if isinstance(raw_candidate_context, Mapping) else {}
        )
        if case_opening is not None:
            candidate_context["research_question"] = case_opening.question.display_label
            candidate_context["exploratory_question_case_opening"] = case_opening.model_dump(
                mode="json"
            )
        candidate_context = {
            key: value
            for key, value in candidate_context.items()
            if key not in _NL_JOB_OWNER_CONTEXT_KEYS
            and key
            not in {
                "_policyos_selected_llm_profile",
                "_policyos_selected_llm_dispatch",
                AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY,
                RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY,
                LOCAL_FIXTURE_CONTEXT,
                SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY,
            }
        }
        trusted_source_context: dict[str, object | None] = {
            "tenant_id": execution_scope.tenant_id,
            "cell_id": execution_scope.cell_id,
            "job_id": str(job.job_id),
            "run_id": str(job.run_id),
        }
        compiler_context: dict[str, object] = dict(candidate_context)
        # Persisted request context retains the submitted values. The
        # compiler sees only non-identity candidate inputs; scope IDs
        # enter through the replay-validated job/actor binding below.
        compiler_context["candidate_context"] = dict(candidate_context)
        compiler_context.update(
            {key: value for key, value in trusted_source_context.items() if value is not None}
        )
        if selected_profile_context is not None:
            compiler_context["_policyos_selected_llm_profile"] = selected_profile_context
        if retained_profile_choice is not None:
            compiler_context[RETAINED_USER_LLM_PROFILE_CHOICE_CONTEXT_KEY] = retained_profile_choice
            compiler_context[AUTHORIZED_NL_REQUEST_SNAPSHOT_CONTEXT_KEY] = (
                retained_profile_choice.request_snapshot_payload
            )
        if selected_profile_registry is not None:
            compiler_context[SELECTED_LLM_PROFILE_REGISTRY_CONTEXT_KEY] = selected_profile_registry
        if fixture_job is not None:
            compiler_context[LOCAL_FIXTURE_CONTEXT] = fixture_job
        profile_id = payload.get("target_world_scope_profile_id")
        context = _ControlNLJobContext(
            job=job,
            admission=admission,
            execution_scope=execution_scope,
            payload=payload,
            capability_manifest_ref=capability_manifest_ref,
            execution_intent_binding=execution_intent_binding,
            intent_band=intent_band,
            evaluation_safety=evaluation_safety,
            execution_intent=execution_intent,
            execution_intent_limitation=execution_intent_limitation,
            model_name=model_name,
            compiler_context=compiler_context,
            trusted_source_context=trusted_source_context,
            profile_id=profile_id,
            advisory_memory_request=advisory_memory_request,
            start_core_attempt_callback=start_core_attempt_for_nl,
            core_run_id=core_run_id,
            core_run_context=core_run_context,
        )
        if core_run_context is not None:
            record_advisory_memory_request(core_run_context)
        return context

    def _prepare_control_nl_temporal_context(self, context: _ControlNLJobContext) -> None:
        """Materialize selected caller intent under the current admitted worker lease."""
        if "temporal_scope" not in context.payload:
            return
        from .temporal_scope import materialize_temporal_scope_for_job

        self._require_current_generation_job_attempt(context.job)
        admission = self._control_store.current_execution_job_admission()
        if admission.scope != context.execution_scope:
            raise ControlJobLeaseLostError("nl_temporal_scope_execution_scope_changed")
        if context.execution_scope.status != "established":
            # Unknown owner scope can support unclaimed candidate work only.
            context.compiler_context["temporal_scope_limitation"] = (
                "nl_temporal_scope_execution_scope_not_established"
            )
            return
        created = self._control_store.get_job_created_event_payload(context.job.job_id)
        binding = materialize_temporal_scope_for_job(
            store=self._artifact_store,
            job=admission.job,
            scope=admission.scope,
            created=created,
            payload=context.payload,
            persisted_binding=admission.job.progress.get("temporal_scope_request_binding"),
        )
        self._require_current_generation_job_attempt(context.job)
        current = self._control_store.current_execution_job_admission()
        if current.scope != admission.scope:
            raise ControlJobLeaseLostError("nl_temporal_scope_execution_scope_changed")
        refs = dict(current.job.progress.get("runtime_quality_artifact_refs") or {})
        ref_values = binding.temporal_scope_ref.model_dump(mode="json")
        if "time_context_ref" in refs and refs["time_context_ref"] != ref_values:
            raise ValueError("nl_temporal_scope_progress_ref_conflict")
        refs["time_context_ref"] = ref_values
        binding_values = binding.model_dump(mode="json")
        progress = {
            **current.job.progress,
            "state": "running",
            "temporal_scope_request_binding": binding_values,
            "runtime_quality_artifact_refs": refs,
        }
        # The existing transaction emits the real job_progress event and outbox
        # together with the binding; interrupted CAS writes remain unlinked.
        self._control_store.update_progress_state(
            job_id=context.job.job_id,
            state="running",
            progress=progress,
            expected_lease_owner=current.job.lease_owner,
            expected_attempt=current.attempt,
        )
        readback = self._control_store.current_execution_job_admission()
        if (
            readback.job.progress.get("temporal_scope_request_binding") != binding_values
            or readback.job.progress.get("runtime_quality_artifact_refs", {}).get(
                "time_context_ref"
            )
            != ref_values
        ):
            raise ValueError("nl_temporal_scope_linkage_readback_mismatch")
        selected_context = {
            "temporal_scope": dict(context.payload["temporal_scope"]),
            "temporal_scope_artifact_ref": ref_values,
            "temporal_scope_request_binding": binding_values,
        }
        context.trusted_source_context.update(selected_context)
        context.compiler_context.update(selected_context)

    def _prepare_control_nl_temporal_world_read(
        self,
        context: _ControlNLJobContext,
        *,
        selected_context: object,
        selected_context_ref: object,
    ) -> bool:
        """Fence and expose an actual context-owner read before context use."""
        if "temporal_scope" not in context.payload:
            return True
        from polisyos.core.artifacts import ArtifactRef
        from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContext

        from .temporal_scope import (
            TemporalScopeRequestBinding,
            resolve_temporal_scope_context_world_read,
        )

        if type(selected_context) is not CycleSubstrateContext or not isinstance(
            selected_context_ref, ArtifactRef
        ):
            raise TypeError("nl_temporal_scope_context_input_untyped")
        self._require_current_generation_job_attempt(context.job)
        admission = self._control_store.current_execution_job_admission()
        if admission.scope != context.execution_scope:
            raise ControlJobLeaseLostError("nl_temporal_scope_execution_scope_changed")
        request_binding = TemporalScopeRequestBinding.model_validate(
            admission.job.progress.get("temporal_scope_request_binding")
        )
        read_binding = resolve_temporal_scope_context_world_read(
            store=self._artifact_store,
            job=admission.job,
            scope=admission.scope,
            created=self._control_store.get_job_created_event_payload(context.job.job_id),
            payload=context.payload,
            request_binding=request_binding,
            context_job_ref=selected_context_ref,
            context=selected_context,
        )
        self._require_current_generation_job_attempt(context.job)
        current = self._control_store.current_execution_job_admission()
        if current.scope != admission.scope:
            raise ControlJobLeaseLostError("nl_temporal_scope_execution_scope_changed")
        values = read_binding.model_dump(mode="json")
        invocation_key = read_binding.invocation_key
        existing_bindings = current.job.progress.get(
            "temporal_scope_context_world_read_bindings", {}
        )
        if not isinstance(existing_bindings, Mapping):
            raise ValueError("nl_temporal_scope_context_world_read_set_invalid")
        bindings = dict(existing_bindings)
        prior = bindings.get(invocation_key)
        if prior is not None and prior != values:
            raise ValueError("nl_temporal_scope_context_world_read_replay_changed")
        bindings[invocation_key] = values
        refs = dict(current.job.progress.get("runtime_quality_artifact_refs") or {})
        ref_key = "temporal_context_candidate:" + invocation_key
        ref_values = selected_context_ref.model_dump(mode="json")
        prior_ref = refs.get(ref_key)
        if prior_ref is not None and prior_ref != ref_values:
            raise ValueError("nl_temporal_scope_context_world_ref_replay_changed")
        refs[ref_key] = ref_values
        self._control_store.update_progress_state(
            job_id=context.job.job_id,
            state="running",
            progress={
                **current.job.progress,
                "temporal_scope_context_world_read_bindings": bindings,
                "runtime_quality_artifact_refs": refs,
            },
            expected_lease_owner=current.job.lease_owner,
            expected_attempt=current.attempt,
        )
        readback = self._control_store.current_execution_job_admission()
        if (
            readback.job.progress.get("temporal_scope_context_world_read_bindings") != bindings
            or readback.job.progress.get("runtime_quality_artifact_refs", {}).get(ref_key)
            != ref_values
        ):
            raise ValueError("nl_temporal_scope_context_world_read_linkage_mismatch")
        # NL problem compilation has already consumed trusted_source_context.
        # This later fact belongs to context admission and durable job progress;
        # mutating that earlier compiler dictionary cannot prove consumption.
        return read_binding.status == "verified"

    def _prepare_control_nl_candidate_context(self, context: _ControlNLJobContext) -> None:
        """Bind candidate simulation callbacks to the admitted job and scope."""
        job = context.job
        execution_scope = context.execution_scope
        execution_intent_binding = context.execution_intent_binding
        intent_band = context.intent_band
        cycle_substrate_context_resolver = None
        generic_cycle_simulation_handoff_resolver = None
        generic_cycle_simulation_currentness_resolver = None
        candidate_simulation_context_binding = context.candidate_simulation_context_binding
        recursive_leaf_context_owner = None
        profile_id = context.profile_id
        admission_owner = self._cycle_substrate_context_admission_owner
        generic_admission_owner = self._generic_cycle_simulation_admission_owner
        generic_root_profile_id = self._generic_cycle_simulation_root_profile_id
        context_artifact_owner = None
        temporal_context_refs: dict[str, ArtifactRef] = {}

        def verify_temporal_context(
            selected_ref: ArtifactRef, selected_context: CycleSubstrateContext
        ) -> bool:
            admitted = self._prepare_control_nl_temporal_world_read(
                context,
                selected_context=selected_context,
                selected_context_ref=selected_ref,
            )
            if admitted:
                temporal_context_refs[selected_context.content_hash] = selected_ref
            return admitted

        temporal_verifier = verify_temporal_context if "temporal_scope" in context.payload else None
        from polisyos.runtime.quality.cycle_substrate import (
            ConfiguredCandidateSimulationContextAdmissionOwner,
        )

        configured_candidate_owner = (
            type(admission_owner) is ConfiguredCandidateSimulationContextAdmissionOwner
        )
        bound_tenant_id = execution_scope.tenant_id
        bound_cell_id = execution_scope.cell_id

        def assert_candidate_simulation_currentness() -> bool:
            return _candidate_simulation_is_current(
                candidate_simulation_context_binding=candidate_simulation_context_binding,
                admission_owner=admission_owner,
                configured_candidate_owner=configured_candidate_owner,
                bound_tenant_id=bound_tenant_id,
                bound_cell_id=bound_cell_id,
                job=job,
                repo_root=self._repo_root,
            )

        # Compilation calls the context resolver only after this
        # callback is passed downstream. Prebind one fail-closed
        # predicate so every admitted handoff reaches N6 paired.
        candidate_simulation_currentness_resolver = assert_candidate_simulation_currentness
        if (
            intent_band is ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT
            and admission_owner is not None
            and (configured_candidate_owner or (isinstance(profile_id, str) and profile_id.strip()))
            and isinstance(bound_tenant_id, str)
            and bound_tenant_id.strip()
            and isinstance(bound_cell_id, str)
            and bound_cell_id.strip()
            and job.run_id is not None
        ):
            from polisyos.runtime.quality.candidate_simulation import (
                CandidateSimulationContextHandoff,
                CandidateSimulationContextOffer,
            )
            from polisyos.runtime.quality.cycle_substrate import (
                CycleSubstrateContext,
                CycleSubstrateContextArtifactOwner,
                VerifiedNLJobScope,
            )

            verified_nl_job_scope = execution_intent_binding.get("_verified_nl_job_scope")
            if (
                type(verified_nl_job_scope) is not VerifiedNLJobScope
                or not verified_nl_job_scope._was_issued_by_verified_nl_execution_owner
            ):
                raise RuntimeError("cycle_substrate_context_verified_worker_scope_not_established")
            # Retain the very same admitted owner for compilation and any
            # same-attempt partial-result preservation after a later failure.
            context.verified_nl_job_scope = verified_nl_job_scope
            context_artifact_owner = CycleSubstrateContextArtifactOwner(
                store=self._artifact_store,
                control_store=self._control_store,
                context_admission_verifier=temporal_verifier,
            )
            if configured_candidate_owner:
                from polisyos.runtime.quality.recursive_generation_cycle import (
                    RecursiveLeafContextOwner,
                )

                recursive_leaf_context_owner = RecursiveLeafContextOwner(
                    store=self._artifact_store,
                    context_owner=context_artifact_owner,
                    admission_owner=admission_owner,
                    generic_admission_owner=generic_admission_owner,
                    verified_nl_job_scope=verified_nl_job_scope,
                    repo_root=self._repo_root,
                )

            def resolve_cycle_substrate_context(
                problem: DesignProblem,
            ) -> object | None:
                if configured_candidate_owner:
                    admitted = admission_owner.admit_context(
                        problem=problem,
                        job_id=job.job_id,
                        run_id=str(job.run_id),
                        tenant_id=bound_tenant_id,
                        cell_id=bound_cell_id,
                    )
                else:
                    admitted = admission_owner.admit_context(
                        target_world_scope_profile_id=profile_id,
                        problem=problem,
                        job_id=job.job_id,
                        run_id=str(job.run_id),
                        tenant_id=bound_tenant_id,
                        cell_id=bound_cell_id,
                    )
                if admitted is None:
                    return None
                offer = admitted if type(admitted) is CandidateSimulationContextOffer else None
                admitted_context = offer.context if offer is not None else admitted
                if type(admitted_context) is not CycleSubstrateContext:
                    raise RuntimeError("cycle_substrate_context_admission_owner_returned_untyped")
                context_owner = context_artifact_owner
                context_ref = context_owner.persist_for_current_job(
                    admitted_context,
                    problem=problem,
                    verified_nl_job_scope=verified_nl_job_scope,
                    return_selected_profile=True,
                )
                from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContextOwnerError

                if context_ref.manifest_profile_sha256 is None:
                    raise CycleSubstrateContextOwnerError(
                        "cycle_substrate_context_selected_profile_not_returned"
                    )
                try:
                    replayed = context_owner.resolve_for_current_job(
                        context_ref,
                        problem=problem,
                        repo_root=self._repo_root,
                        verified_nl_job_scope=verified_nl_job_scope,
                    )
                except CycleSubstrateContextOwnerError as exc:
                    if exc.code == "cycle_substrate_context_temporal_read_not_established":
                        return None
                    raise
                if replayed.context.content_hash != admitted_context.content_hash:
                    raise RuntimeError("cycle_substrate_context_job_replay_changed_content")
                if temporal_verifier is not None:
                    selected_ref = temporal_context_refs.get(replayed.context.content_hash)
                    if selected_ref is None:
                        raise RuntimeError("nl_temporal_scope_context_owner_gate_not_observed")
                    context_ref = selected_ref
                cycle_substrate_context_job_ref = str(context_ref.artifact_id)
                context.cycle_substrate_context_job_ref = cycle_substrate_context_job_ref
                context.cycle_substrate_context_job_selected_ref = context_ref
                if offer is not None:
                    handoff = CandidateSimulationContextHandoff(
                        context=replayed.context,
                        context_job_ref=context_ref,
                        profile=offer.profile,
                        profile_config_ref=offer.profile_config_ref,
                        job_id=job.job_id,
                        run_id=str(job.run_id),
                        tenant_id=bound_tenant_id,
                        cell_id=bound_cell_id,
                        model_declaration=offer.model_declaration,
                        model_declaration_ref=offer.model_declaration_ref,
                        ncm_ref=offer.ncm_ref,
                    )

                    candidate_simulation_context_binding.update(
                        {
                            "handoff": handoff,
                            "context_owner": context_owner,
                            "context_ref": context_ref,
                            "problem": problem,
                            "verified_nl_job_scope": verified_nl_job_scope,
                            "offer": offer,
                        }
                    )
                    # The executable Core interval begins once the
                    # configured context has passed store replay and
                    # current-job owner admission, before recursive N4/N5.
                    context.start_core_attempt()
                    return handoff
                context.start_core_attempt()
                return replayed.context

            cycle_substrate_context_resolver = resolve_cycle_substrate_context

        if (
            intent_band is ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT
            and generic_admission_owner is not None
            and isinstance(generic_root_profile_id, str)
            and generic_root_profile_id.strip()
            and isinstance(bound_tenant_id, str)
            and bound_tenant_id.strip()
            and isinstance(bound_cell_id, str)
            and bound_cell_id.strip()
            and job.run_id is not None
        ):
            from polisyos.runtime.quality.cycle_substrate import (
                CycleSubstrateContextArtifactOwner,
                VerifiedNLJobScope,
                cycle_job_profile_selection_ref,
            )
            from polisyos.runtime.quality.generic_simulation_admission import (
                GenericCycleSimulationAdmissionOwner,
                GenericCycleSimulationContextHandoffV1,
            )

            verified_nl_job_scope = execution_intent_binding.get("_verified_nl_job_scope")
            if (
                type(generic_admission_owner) is not GenericCycleSimulationAdmissionOwner
                or type(verified_nl_job_scope) is not VerifiedNLJobScope
                or not verified_nl_job_scope._was_issued_by_verified_nl_execution_owner
            ):
                raise RuntimeError("generic_cycle_simulation_verified_worker_scope_not_established")
            root_profiles = tuple(
                profile
                for profile in generic_admission_owner.profiles
                if profile.profile_id == generic_root_profile_id
            )
            if len(root_profiles) != 1 or root_profiles[0].profile_selection_kind != "problem":
                raise RuntimeError("generic_cycle_simulation_root_profile_not_configured")
            root_profile = root_profiles[0]
            if context_artifact_owner is None:
                context_artifact_owner = CycleSubstrateContextArtifactOwner(
                    store=self._artifact_store,
                    control_store=self._control_store,
                    context_admission_verifier=temporal_verifier,
                )
            if recursive_leaf_context_owner is None:
                from polisyos.runtime.quality.recursive_generation_cycle import (
                    RecursiveLeafContextOwner,
                )

                recursive_leaf_context_owner = RecursiveLeafContextOwner(
                    store=self._artifact_store,
                    context_owner=context_artifact_owner,
                    admission_owner=(admission_owner if configured_candidate_owner else None),
                    generic_admission_owner=generic_admission_owner,
                    verified_nl_job_scope=verified_nl_job_scope,
                    repo_root=self._repo_root,
                )

            def resolve_generic_cycle_simulation_handoff(
                problem: DesignProblem,
            ) -> GenericCycleSimulationContextHandoffV1 | None:
                """Issue the configured generic parent handoff for an exact problem key."""
                if cycle_job_profile_selection_ref(problem) != root_profile.profile_selection_ref:
                    return None
                from polisyos.runtime.quality.cycle_substrate import CycleSubstrateContextOwnerError

                try:
                    offer = generic_admission_owner.admit_context(
                        generic_simulation_profile_id=generic_root_profile_id,
                        problem=problem,
                        job_id=job.job_id,
                        run_id=str(job.run_id),
                        tenant_id=bound_tenant_id,
                        cell_id=bound_cell_id,
                        verified_nl_job_scope=verified_nl_job_scope,
                    )
                    handoff = generic_admission_owner.persist_handoff(
                        offer=offer,
                        problem=problem,
                        job_id=job.job_id,
                        run_id=str(job.run_id),
                        tenant_id=bound_tenant_id,
                        cell_id=bound_cell_id,
                        verified_nl_job_scope=verified_nl_job_scope,
                        context_owner=context_artifact_owner,
                        repo_root=self._repo_root,
                    )
                    replayed = generic_admission_owner.resolve_handoff(
                        handoff=handoff,
                        problem=problem,
                        verified_nl_job_scope=verified_nl_job_scope,
                        context_owner=context_artifact_owner,
                        repo_root=self._repo_root,
                    )
                    if replayed != handoff:
                        raise RuntimeError("generic_cycle_simulation_handoff_replay_changed")
                    if handoff.n4_child_profile_family_ref is not None:
                        generic_admission_owner.resolve_child_profile_family(
                            handoff.n4_child_profile_family_ref,
                            parent_handoff=handoff,
                            parent_problem=problem,
                            verified_nl_job_scope=verified_nl_job_scope,
                            context_owner=context_artifact_owner,
                            repo_root=self._repo_root,
                        )
                except CycleSubstrateContextOwnerError as exc:
                    if exc.code == "cycle_substrate_context_temporal_read_not_established":
                        return None
                    raise
                context.start_core_attempt()
                return handoff

            def assert_generic_cycle_simulation_currentness() -> bool:
                """Require this worker lease; each consumer replays its current handoff."""
                try:
                    context_artifact_owner.require_current_job_scope(
                        verified_nl_job_scope=verified_nl_job_scope
                    )
                except Exception:
                    return False
                return True

            generic_cycle_simulation_handoff_resolver = resolve_generic_cycle_simulation_handoff
            generic_cycle_simulation_currentness_resolver = (
                assert_generic_cycle_simulation_currentness
            )
            context.verified_nl_job_scope = verified_nl_job_scope
        context.candidate_simulation_currentness_resolver = (
            candidate_simulation_currentness_resolver
        )
        context.cycle_substrate_context_resolver = cycle_substrate_context_resolver
        context.generic_cycle_simulation_handoff_resolver = (
            generic_cycle_simulation_handoff_resolver
        )
        context.generic_cycle_simulation_currentness_resolver = (
            generic_cycle_simulation_currentness_resolver
        )
        context.recursive_leaf_context_owner = recursive_leaf_context_owner

    def _prepare_control_nl_budget_context(self, context: _ControlNLJobContext) -> None:
        """Resolve recursive budget and producer settlement binding for the job."""
        job = context.job
        payload = context.payload
        execution_scope = context.execution_scope
        intent_band = context.intent_band
        from polisyos.runtime.http.services.control.generation_cycle import (
            _resolve_http_recursive_budget,
        )

        max_cycles, recursive_budget_resolution = _resolve_http_recursive_budget(
            payload.get("max_iterations")
        )
        raw_budget_usd = payload.get("run_budget_usd")
        budget_usd = Decimal("5" if raw_budget_usd is None else str(raw_budget_usd))
        if intent_band is ExecutionIntentBand.EVAL_SAFETY_REQUIRED:
            # Core's leading RUN_STARTED precedes its protected
            # Evaluation Safety computation.
            context.start_core_attempt()
        elif (
            intent_band
            in {
                ExecutionIntentBand.CANDIDATE_ONLY,
                ExecutionIntentBand.SIMULATE_ONLY_ATTEMPT,
            }
            and execution_scope.status == "established"
            and execution_scope.tenant_id is not None
            and execution_scope.cell_id is not None
        ):
            # Candidate runs also need a Core-owned output root so
            # their persisted N4 source and producer events can be
            # served by the ordinary run readers.
            context.start_core_attempt()
        producer_run_binding_scope: AbstractContextManager[Any] = nullcontext()
        producer_run_binding: BudgetLedgerProducerRunBinding | None = None
        producer_settlement_store = self._llm_producer_settlement_store
        if (
            producer_settlement_store is not None
            and job.kind == "natural_language_run"
            and job.run_id is not None
            and execution_scope.status == "established"
            and execution_scope.tenant_id is not None
            and execution_scope.cell_id is not None
        ):
            producer_run_binding = BudgetLedgerProducerRunBinding(
                run_id=str(job.run_id),
                tenant_id=execution_scope.tenant_id,
                cell_id=execution_scope.cell_id,
                profile_id=job.effective_execution_profile,
                control_job_id=job.job_id,
            )
            producer_run_binding_scope = producer_settlement_store.producer_run_binding_scope(
                producer_run_binding,
                control_job_attempt=job.attempt,
            )
        context.recursive_budget_resolution = recursive_budget_resolution
        context.max_cycles = max_cycles
        context.budget_usd = budget_usd
        context.producer_run_binding_scope = producer_run_binding_scope
        context.producer_run_binding = producer_run_binding
