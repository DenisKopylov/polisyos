"""Public decide run translator compliance module API."""

from __future__ import annotations

from dataclasses import dataclass

from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.scientist.nodes.builtins import errors as node_errors
from polisyos.scientist.nodes.builtins.decide.build_policy_output_bundle import (
    _is_policy_mode,
    _parse_model,
    _prepare_policy_candidate_state_for_direct_consumer,
    _resolve_candidate,
    _resolve_readiness_contract,
)
from polisyos.scientist.nodes.builtins.decide.policy_runtime_support import (
    _CURRENT_POLICY_PROJECTION_WRITE_PATHS,
    _CURRENT_POLICY_PROMOTION_PARAM_KEYS,
    _resolve_current_policy_promotion_result,
)
from polisyos.scientist.nodes.builtins.decide.run_policy_translation import (
    _brief_required,
    _policy_build_input,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_DECISION_READINESS_CONTRACT_REF,
    ARTIFACT_DISTRIBUTIONAL_REPORT_REF,
    ARTIFACT_POLICY_FRONTIER_REPORT_REF,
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
from polisyos.scientist.policy_design.output import (
    PolicyArtifactBuilder,
    PolicyBrief,
    TranslatorComplianceDiagnosticReport,
    _resolve_run_local_candidate_frontier_report_ref,
    load_policy_frontier_report,
    persist_translator_compliance_diagnostic_report,
)
from polisyos.scientist.policy_design.translator import (
    TranslatorCompliancePass,
    TranslatorComplianceResult,
)

REPORT_TRANSLATOR_COMPLIANCE_DIAGNOSTIC_REF = "translator_compliance_diagnostic_ref"

_METADATA = ComponentMetadata(
    component_id=ComponentId.parse("scientist.node_run_translator_compliance@1.0.0"),
    kind=ComponentKind.SCIENTIST_NODE,
    abi_targets={"world_abi": "1.x"},
    display_name="Run Translator Compliance",
    description="Apply anti-spin TranslatorCompliancePass to a generated PolicyBrief.",
    tags=["builtin", "decide", "policy_design", "translator"],
    capabilities=Capability.SCIENTIST_NODE,
)

_SPEC = NodeSpec(
    metadata=_METADATA,
    state_reads=[
        "run_id",
        "params.workflow_id",
        "params.policy_mode",
        "params.policy_candidate_schema",
        "params.policy_candidate_ref",
        "params.policy_candidate_id",
        "inputs",
        "params.policy_brief",
        "params.policy_promotion_result",
        *_CURRENT_POLICY_PROMOTION_PARAM_KEYS,
        "params.reported_policy_promotion_history",
        f"artifacts_index.{ARTIFACT_DECISION_READINESS_CONTRACT_REF}",
        f"artifacts_index.{ARTIFACT_DISTRIBUTIONAL_REPORT_REF}",
        f"artifacts_index.{ARTIFACT_POLICY_FRONTIER_REPORT_REF}",
        "params.policy_loop_id",
    ],
    state_writes=list(
        dict.fromkeys(
            [
                "params.translator_compliance",
                f"reports_index.{REPORT_TRANSLATOR_COMPLIANCE_DIAGNOSTIC_REF}",
                *_CURRENT_POLICY_PROJECTION_WRITE_PATHS,
            ]
        )
    ),
)


@dataclass(frozen=True)
class RunTranslatorComplianceNode:
    """Run translator compliance node implementation."""

    @property
    def spec(self) -> NodeSpec:
        return _SPEC

    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        if not _is_policy_mode(state):
            return NodeOutcome(status="skip", state=state)
        # Projection clears promotion state, while this immutable source report remains
        # needed to build a candidate-only compliance result after a diagnostic receipt.
        readiness_ref = state.artifacts_index.get(ARTIFACT_DECISION_READINESS_CONTRACT_REF)
        distributional_ref = state.artifacts_index.get(ARTIFACT_DISTRIBUTIONAL_REPORT_REF)
        frontier_source_ref = state.artifacts_index.get(ARTIFACT_POLICY_FRONTIER_REPORT_REF)
        frontier_loop_id = str(
            state.params.get("policy_loop_id") or f"{state.run_id}:policy_search"
        )
        brief_payload = state.params.get("policy_brief")
        state = _prepare_policy_candidate_state_for_direct_consumer(
            ctx, state, preserve_source_bound_candidate_bundle=True
        )
        promotion_result, promotion_reason = _resolve_current_policy_promotion_result(state)
        if promotion_result is None:
            return NodeOutcome(
                status="skip",
                state=state,
                events=[
                    NodeEvent(
                        level="info",
                        message="Translator compliance remains candidate-only without a protected owner receipt.",
                        attrs={"reason": promotion_reason},
                    )
                ],
            )

        readiness = _resolve_readiness_contract(ctx, state, readiness_ref)
        if not _brief_required(readiness):
            return NodeOutcome(status="skip", state=state)

        brief = _parse_model(brief_payload, PolicyBrief)
        if brief is None:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_MISSING_INPUT,
                    message="Translator compliance requires a translated PolicyBrief.",
                ),
            )

        candidate, candidate_ref = _resolve_candidate(ctx, state)
        if candidate is None or readiness is None or promotion_result is None:
            return NodeOutcome(
                status="fail",
                state=state,
                error=NodeError(
                    code=node_errors.ERROR_MISSING_INPUT,
                    message="Translator compliance requires candidate, readiness, and promotion inputs.",
                ),
            )

        build_input = _policy_build_input(
            ctx, state, candidate, candidate_ref, readiness, promotion_result
        )
        builder = PolicyArtifactBuilder()
        constraint_report = builder._build_constraint_report(build_input)
        subgroup_report = builder._build_subgroup_report(build_input)
        uncertainty_report = builder._build_uncertainty_report(build_input)
        transport_report = builder._build_transportability_report(build_input)
        gate_packet = builder._build_governance_gate_packet(build_input)
        implementation_plan = builder._build_implementation_plan(build_input)
        dossier = builder._build_dossier(
            source=build_input,
            constraint_report=constraint_report,
            subgroup_report=subgroup_report,
            uncertainty_report=uncertainty_report,
            transport_report=transport_report,
            gate_packet=gate_packet,
            implementation_plan=implementation_plan,
        )
        compliance = TranslatorCompliancePass().evaluate(
            brief,
            dossier=dossier,
            readiness_contract=readiness,
            constraint_report=constraint_report,
            subgroup_report=subgroup_report,
            uncertainty_report=uncertainty_report,
        )
        frontier_ref, _ = _resolve_run_local_candidate_frontier_report_ref(
            ctx.store,
            frontier_source_ref,
            expected_run_id=state.run_id,
            expected_loop_id=frontier_loop_id,
        )
        frontier_report = (
            load_policy_frontier_report(ctx.store, frontier_ref)
            if frontier_ref is not None
            else None
        )

        source_refs = {}
        if candidate_ref is not None:
            source_refs["candidate"] = candidate_ref
        if readiness_ref is not None:
            source_refs["readiness_contract"] = readiness_ref
        if distributional_ref is not None:
            source_refs["distributional_report"] = distributional_ref
        if frontier_ref is not None:
            source_refs["frontier_report"] = frontier_ref
        diagnostic = TranslatorComplianceDiagnosticReport(
            run_id=state.run_id,
            candidate_id=candidate.candidate_id,
            candidate_hash=candidate.candidate_hash(),
            candidate=candidate,
            candidate_audience=brief.audience,
            outcome="candidate" if compliance.passed else "blocked",
            compliance_passed=compliance.passed,
            candidate_brief=brief,
            constraint_report=constraint_report,
            subgroup_report=subgroup_report,
            uncertainty_report=uncertainty_report,
            frontier_report=frontier_report,
            claim_basis=compliance.claim_basis,
            candidate_sections=compliance.candidate_sections,
            findings=compliance.findings,
            source_refs=source_refs,
        )
        diagnostic_ref = persist_translator_compliance_diagnostic_report(ctx.store, diagnostic)
        compliance = compliance.model_copy(update={"diagnostic_artifact_ref": diagnostic_ref})
        new_state = branch_state(state, write_paths=_SPEC.state_writes).state
        new_state.params["translator_compliance"] = compliance.model_dump(mode="json")
        new_state.reports_index[REPORT_TRANSLATOR_COMPLIANCE_DIAGNOSTIC_REF] = diagnostic_ref
        return NodeOutcome(
            status="ok",
            state=new_state,
            events=[
                NodeEvent(
                    level="info" if compliance.passed else "warn",
                    message="Translator compliance evaluated.",
                    attrs={
                        "passed": compliance.passed,
                        "findings": len(compliance.findings),
                        "diagnostic_artifact_id": str(diagnostic_ref.artifact_id),
                        "diagnostic_manifest_profile_sha256": (
                            diagnostic_ref.manifest_profile_sha256
                        ),
                        "diagnostic_authority": "translator_compliance_diagnostic_only",
                    },
                )
            ],
        )


__all__ = ["RunTranslatorComplianceNode", "TranslatorComplianceResult"]
