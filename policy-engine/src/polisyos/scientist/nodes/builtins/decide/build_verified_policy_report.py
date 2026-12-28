"""Public decide build verified policy report module API."""

from __future__ import annotations

from dataclasses import dataclass

from polisyos.core.artifacts.manifest import ArtifactRef, InputRef
from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.core.contracts.scientist import (
    PolicyOptionSetRef,
    PolicyRequestFrameRef,
    SourceVerificationReportRef,
)
from polisyos.scientist.nodes.builtins.decide.policy_runtime_support import (
    _CURRENT_POLICY_PROJECTION_WRITE_PATHS,
    _CURRENT_POLICY_PROMOTION_PARAM_KEYS,
    project_policy_promotion_state,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_JUDGE_VERDICT_REF,
    ARTIFACT_POLICY_OPTION_SET_REF,
    ARTIFACT_POLICY_REQUEST_FRAME_REF,
    ARTIFACT_SOURCE_VERIFICATION_REPORT_REF,
    ARTIFACT_VALIDATION_REPORT_REF,
    ARTIFACT_VERIFIED_POLICY_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import (
    NodeError,
    NodeEvent,
    NodeOutcome,
    NodeSpec,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.state_branching import branch_state
from polisyos.scientist.validation.phase5_preflight import (
    Phase5ArtifactPreflightInput,
    Phase5PublicationNode,
    Phase5PublicationResult,
    Phase5ValidationBlocked,
    enforce_phase5_publication,
    fairness_intersection_requirements_for_state,
    reissue_phase5_artifact_preflight,
    selected_phase5_validation_report_for_target,
)
from polisyos.scientist.validation.policy_verified import (
    load_policy_option_set,
    load_policy_request_frame,
    load_source_verification_report,
    persist_verified_policy_report,
)
from polisyos.scientist.validation.policy_verified.currentness import (
    VERIFIED_POLICY_REPORT_SOURCE_READ_PATHS,
    resolve_current_verified_policy_report,
)
from polisyos.scientist.validation.policy_verified.models import VerifiedPolicyReport
from polisyos.scientist.validation.policy_verified.service import (
    build_verified_policy_report,
)

_METADATA = ComponentMetadata(
    component_id=ComponentId.parse("scientist.node_build_verified_policy_report@1.0.0"),
    kind=ComponentKind.SCIENTIST_NODE,
    abi_targets={"world_abi": "1.x"},
    display_name="Build Verified Policy Report",
    description="Compose the final verified-plus-hypotheses policy report for Scientist production mode.",
    tags=["builtin", "decide", "policy_verified"],
    capabilities=Capability.SCIENTIST_NODE,
)

_SPEC = NodeSpec(
    metadata=_METADATA,
    state_reads=list(
        dict.fromkeys(
            [
                *VERIFIED_POLICY_REPORT_SOURCE_READ_PATHS,
                "params.fairness_intersection_requirements",
            ]
        )
    ),
    state_writes=list(
        dict.fromkeys(
            [
                "verified_policy_report_ref",
                f"artifacts_index.{ARTIFACT_VERIFIED_POLICY_REPORT_REF}",
                f"artifacts_index.{ARTIFACT_VALIDATION_REPORT_REF}",
                f"artifacts_index.{ARTIFACT_JUDGE_VERDICT_REF}",
                *_CURRENT_POLICY_PROJECTION_WRITE_PATHS,
            ]
        )
    ),
    produces=[
        ARTIFACT_VERIFIED_POLICY_REPORT_REF,
        ARTIFACT_VALIDATION_REPORT_REF,
        ARTIFACT_JUDGE_VERDICT_REF,
    ],
)


@dataclass(frozen=True)
class BuildVerifiedPolicyReportNode(Phase5PublicationNode):
    """Build verified policy report node implementation."""

    @property
    def spec(self) -> NodeSpec:
        return _SPEC

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        phase5_prior_state = state
        state = project_policy_promotion_state(
            state,
            ctx=ctx,
            branch_write_paths=_SPEC.state_writes,
        )
        existing_ref = state.verified_policy_report_ref or state.artifacts_index.get(
            ARTIFACT_VERIFIED_POLICY_REPORT_REF
        )
        if existing_ref is not None:
            admission = resolve_current_verified_policy_report(ctx, state, existing_ref)
            if admission.is_current and admission.report is not None:
                publication = _reissue_verified_policy_report_phase5(
                    ctx,
                    state,
                    existing_ref,
                    admission.report,
                    prior_state=phase5_prior_state,
                )
                try:
                    enforce_phase5_publication(
                        publication, ctx=ctx, state=state, target_ref=existing_ref
                    )
                except Phase5ValidationBlocked:
                    return _phase5_blocked_outcome(
                        state,
                        publication,
                        message="Phase 5 reissue blocked cached verified policy report",
                    )
                new_state = branch_state(
                    state,
                    write_paths=(
                        f"artifacts_index.{ARTIFACT_VALIDATION_REPORT_REF}",
                        f"artifacts_index.{ARTIFACT_JUDGE_VERDICT_REF}",
                    ),
                ).state
                validation_ref = ArtifactRef.model_validate(dict(publication.validation_ref))
                new_state.artifacts_index[ARTIFACT_VALIDATION_REPORT_REF] = validation_ref
                if publication.judge_verdict_ref is not None:
                    new_state.artifacts_index[ARTIFACT_JUDGE_VERDICT_REF] = (
                        publication.judge_verdict_ref
                    )
                else:
                    new_state.artifacts_index.pop(ARTIFACT_JUDGE_VERDICT_REF, None)
                return NodeOutcome(
                    status="ok",
                    state=new_state,
                    artifacts=[
                        ref
                        for ref in (existing_ref, validation_ref, publication.judge_verdict_ref)
                        if ref is not None
                    ],
                )
            state = branch_state(state, write_paths=_SPEC.state_writes).state
            state.verified_policy_report_ref = None
            state.artifacts_index.pop(ARTIFACT_VERIFIED_POLICY_REPORT_REF, None)
        request_ref = state.policy_request_ref or state.artifacts_index.get(
            ARTIFACT_POLICY_REQUEST_FRAME_REF
        )
        option_ref = state.policy_option_set_ref or state.artifacts_index.get(
            ARTIFACT_POLICY_OPTION_SET_REF
        )
        report_ref = state.source_verification_report_ref or state.artifacts_index.get(
            ARTIFACT_SOURCE_VERIFICATION_REPORT_REF
        )
        if request_ref is None or option_ref is None or report_ref is None:
            return NodeOutcome(status="skip", state=state)
        frame = load_policy_request_frame(
            ctx.store, PolicyRequestFrameRef.model_validate(request_ref.model_dump())
        )
        option_set = load_policy_option_set(
            ctx.store, PolicyOptionSetRef.model_validate(option_ref.model_dump())
        )
        verification_report = load_source_verification_report(
            ctx.store, SourceVerificationReportRef.model_validate(report_ref.model_dump())
        )
        payload = build_verified_policy_report(state, frame, verification_report, option_set)
        payload_ref = persist_verified_policy_report(
            ctx.store,
            payload,
            inputs=[
                InputRef(
                    artifact_id=request_ref.artifact_id,
                    role="policy_request_frame",
                    manifest_profile_sha256=request_ref.manifest_profile_sha256,
                ),
                InputRef(
                    artifact_id=option_ref.artifact_id,
                    role="policy_option_set",
                    manifest_profile_sha256=option_ref.manifest_profile_sha256,
                ),
                InputRef(
                    artifact_id=report_ref.artifact_id,
                    role="source_verification_report",
                    manifest_profile_sha256=report_ref.manifest_profile_sha256,
                ),
            ],
        )
        publication = _reissue_verified_policy_report_phase5(
            ctx, state, payload_ref, payload, prior_state=phase5_prior_state
        )
        try:
            enforce_phase5_publication(publication, ctx=ctx, state=state, target_ref=payload_ref)
        except Phase5ValidationBlocked:
            return _phase5_blocked_outcome(
                state,
                publication,
                message="Phase 5 validation blocked verified policy report publication",
            )
        new_state = branch_state(state, write_paths=_SPEC.state_writes).state
        new_state.verified_policy_report_ref = payload_ref
        new_state.artifacts_index[ARTIFACT_VERIFIED_POLICY_REPORT_REF] = payload_ref
        validation_ref = ArtifactRef.model_validate(dict(publication.validation_ref))
        new_state.artifacts_index[ARTIFACT_VALIDATION_REPORT_REF] = validation_ref
        if publication.judge_verdict_ref is not None:
            new_state.artifacts_index[ARTIFACT_JUDGE_VERDICT_REF] = publication.judge_verdict_ref
        return NodeOutcome(
            status="ok",
            state=new_state,
            artifacts=[
                artifact
                for artifact in (payload_ref, validation_ref, publication.judge_verdict_ref)
                if artifact is not None
            ],
            events=[
                NodeEvent(
                    level="info",
                    message="Verified policy report created.",
                    attrs={
                        "verified_findings": len(payload.verified_findings),
                        "needs_expert_review": payload.needs_expert_review,
                    },
                )
            ],
        )


def _reissue_verified_policy_report_phase5(
    ctx: ExecutionContext,
    state: ExperimentState,
    artifact_ref: ArtifactRef,
    report: VerifiedPolicyReport,
    *,
    prior_state: ExperimentState,
) -> Phase5PublicationResult:
    """Recompute Phase-5 against the selected persisted VerifiedPolicyReport."""
    previous_ref = selected_phase5_validation_report_for_target(ctx, prior_state, artifact_ref)
    return reissue_phase5_artifact_preflight(
        ctx,
        state,
        Phase5ArtifactPreflightInput(
            artifact_ref=artifact_ref,
            artifact_kind="scientist.verified_policy_report",
            artifact_payload=report,
            generated_for="scientist.verified_policy_report",
            analyst_facing=True,
            base_readiness="ready",
            fairness_intersection_requirements=fairness_intersection_requirements_for_state(state),
        ),
        previous_ref=previous_ref,
    )


def _phase5_blocked_outcome(
    state: ExperimentState,
    publication: Phase5PublicationResult,
    *,
    message: str,
) -> NodeOutcome:
    """Remove a previous positive report from state after a failed fresh Phase-5 result."""
    validation_ref = ArtifactRef.model_validate(dict(publication.validation_ref))
    new_state = branch_state(
        state,
        write_paths=(
            "verified_policy_report_ref",
            f"artifacts_index.{ARTIFACT_VERIFIED_POLICY_REPORT_REF}",
            f"artifacts_index.{ARTIFACT_VALIDATION_REPORT_REF}",
            f"artifacts_index.{ARTIFACT_JUDGE_VERDICT_REF}",
        ),
    ).state
    new_state.verified_policy_report_ref = None
    new_state.artifacts_index.pop(ARTIFACT_VERIFIED_POLICY_REPORT_REF, None)
    new_state.artifacts_index[ARTIFACT_VALIDATION_REPORT_REF] = validation_ref
    if publication.judge_verdict_ref is not None:
        new_state.artifacts_index[ARTIFACT_JUDGE_VERDICT_REF] = publication.judge_verdict_ref
    else:
        new_state.artifacts_index.pop(ARTIFACT_JUDGE_VERDICT_REF, None)
    return NodeOutcome(
        status="fail",
        state=new_state,
        artifacts=[
            ref for ref in (validation_ref, publication.judge_verdict_ref) if ref is not None
        ],
        error=NodeError(
            code="phase5_validation_failed",
            message=message,
            details={
                "validation_report_ref": str(publication.validation_ref.artifact_id),
                "verdict": publication.validation_report.verdict,
                "readiness": publication.validation_report.readiness,
                "gate_failures": list(publication.validation_report.gate_failures),
                "phase5_currentness": publication.currentness,
                "phase5_reissue_comparison": publication.reissue_comparison,
            },
        ),
    )


__all__ = ["BuildVerifiedPolicyReportNode"]
