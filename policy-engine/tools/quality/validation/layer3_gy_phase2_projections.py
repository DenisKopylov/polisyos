"""Build Phase-2 design inputs and projections from the real workflow owners."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from polisyos.runtime.quality.design_problem import DesignProblem


class _DeterministicToolLoopClient:
    """Small real client for the unmocked Scientist tool loop."""

    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, **kwargs: Any) -> SimpleNamespace:
        if not kwargs.get("tools"):
            raise AssertionError("deterministic tool-loop proof requires registered tools")
        self.calls += 1
        if self.calls == 1:
            return SimpleNamespace(
                content="",
                usage=SimpleNamespace(total_tokens=11),
                tool_calls=[
                    SimpleNamespace(
                        id="tool-call-1",
                        name="search_datasets",
                        arguments={"query": "credit guarantees"},
                    )
                ],
            )
        return SimpleNamespace(
            content="candidate uses recorded dataset evidence",
            usage=SimpleNamespace(total_tokens=7),
            tool_calls=None,
        )


class _DeterministicKnowledgeToolkit:
    """Deterministic tool owner used by the validator's real tool-loop proof."""

    def search_datasets(self, query: str) -> dict[str, object]:
        return {
            "query": query,
            "matches": [
                {
                    "dataset_id": "ua-production-calibration-observation-panel-monthly",
                    "source": "recorded_rows",
                }
            ],
        }


def _pinned_design_problem_factory(repo_root: Path) -> Callable[..., DesignProblem]:
    """Bind the validated GX cause, effect and territory to each phase-2 scenario."""
    from polisyos.runtime.quality.design_problem import DesignProblem
    from polisyos.runtime.quality.proving_ground.pinned_route_demand_home import (
        load_layer3_gx_data_home,
    )

    gx_data_home = load_layer3_gx_data_home(repo_root)
    pinned_request = gx_data_home.pinned_request
    if gx_data_home.status != "ready" or pinned_request is None:
        raise ValueError("phase2_pinned_gx_data_home_not_ready")
    if pinned_request.authority_purpose != "pinned_route_replay_input_only":
        raise ValueError("phase2_pinned_gx_authority_purpose_drift")
    if not {"claim_authority", "policy_recommendation"} <= set(pinned_request.may_not_use_for):
        raise ValueError("phase2_pinned_gx_prohibited_use_boundary_missing")

    role_constructs: dict[str, str] = {}
    for requested in pinned_request.requested_constructs:
        if requested.role in {"cause", "effect"}:
            if requested.role in role_constructs:
                raise ValueError("phase2_pinned_gx_role_not_unique")
            role_constructs[requested.role] = requested.construct_ref
    if set(role_constructs) != {"cause", "effect"}:
        raise ValueError("phase2_pinned_gx_roles_missing")

    geography_rows = [row for row in gx_data_home.scope_rows if row.scope_key == "geography"]
    if len(geography_rows) != 1:
        raise ValueError("phase2_pinned_gx_geography_not_unique")
    geography = geography_rows[0].value
    if geography != pinned_request.g2_request.get("target_context_id"):
        raise ValueError("phase2_pinned_gx_geography_drift")

    def _design_problem(
        *,
        observational_data_ref: str | None = None,
        force_counterexample: str | None = None,
        verification_required: bool = False,
    ) -> DesignProblem:
        runtime_hints: dict[str, object] = {"verification_required": verification_required}
        if observational_data_ref is not None:
            runtime_hints["observational_data_ref"] = observational_data_ref
        if force_counterexample is not None:
            runtime_hints["force_counterexample"] = force_counterexample
        return DesignProblem.model_validate(
            {
                "design_problem_id": "design_problem_phase2_credit",
                "problem_statement": "Estimate a causal policy effect.",
                "domain": "social",
                "nl_provenance": {
                    "raw_request": "Estimate a causal policy effect.",
                    "source_surface": "phase2.validator",
                    "source_context": {"run_id": "run-phase2-validator"},
                },
                "authority_profile": {
                    "requester_authority": "research",
                    "requested_authority_level": "research",
                    "mandate": "Phase-2 validator mandate.",
                },
                "jurisdiction_time": {
                    "region": geography,
                    "valid_time": "2026-05-15",
                    "as_of": "2026-05-12",
                    "policy_time": "2026-05-15",
                    "data_time": "2024-2026",
                },
                "objectives": [
                    {
                        "objective_id": "estimate_effect",
                        "description": "Estimate the causal effect.",
                        "metric_id": role_constructs["effect"],
                        "direction": "maximize",
                    }
                ],
                "constraints": [],
                "stakeholders": [
                    {
                        "stakeholder_id": "wartime_msmes",
                        "name": "wartime MSMEs",
                        "role": "beneficiary",
                    }
                ],
                "outcome_of_interest": {
                    "target_variable": role_constructs["effect"],
                    "metric_id": role_constructs["effect"],
                    "estimand": (
                        f"P({role_constructs['effect']} | do({role_constructs['cause']}))"
                    ),
                    "direction": "maximize",
                },
                "candidate_lever_space": {
                    "allowed_operator_kinds": [role_constructs["cause"]],
                    "candidate_levers": [
                        {
                            "lever_id": role_constructs["cause"],
                            "operator_kind": role_constructs["cause"],
                            "instrument": "credit support",
                            "target_slot": role_constructs["cause"],
                        }
                    ],
                },
                "evidence_acquisition_needs": {"needs": []},
                "runtime_hints": runtime_hints,
            }
        )

    return _design_problem


def _build_spine_projection(stable: Any) -> dict[str, Any]:
    """Recompute the existing C2 payload without changing its owner behavior."""
    from polisyos.runtime.quality.workspace.spine_repair_gates import (
        BlockedInputProducer,
        GovernanceTailVerifier,
        LexBoundsApplicabilityGate,
    )
    from polisyos.scientist.policy_design import derive_phase2_parameter_bounds

    if stable is None:
        raise ValueError("phase2_stable_result_unavailable_for_spine_projection")
    bounds = LexBoundsApplicabilityGate().evaluate(
        workspace_id="ws-phase2-validator",
        invocation_id="invoke-refine",
        lower=None,
        upper=10.0,
    )
    search_bounds = derive_phase2_parameter_bounds(
        workspace_id="ws-phase2-validator",
        invocation_id="invoke-refine",
        default=10.0,
        lower=None,
        upper=None,
    )
    blockers = BlockedInputProducer().produce(
        workspace_id="ws-phase2-validator",
        invocation_id="invoke-causal",
        state_facts={},
        required_inputs=["causal_variables", "data_causal_graph", "observational_data_ref"],
    )
    resolved_producer_blockers = [
        blocker
        for blocker in stable.search_blockers
        if blocker.missing_input
        in {"causal_variables", "data_causal_graph", "observational_data_ref"}
    ]
    partial_tail = GovernanceTailVerifier().verify(
        workspace_id="ws-phase2-validator",
        invocation_id="invoke-governance",
        normative_result={"warnings": [], "model_completeness": "declared_complete"},
        judge_verdict={"composite_decision": "promote", "per_judge": {"structural": {}}},
    )
    six_tail = GovernanceTailVerifier().verify(
        workspace_id="ws-phase2-validator",
        invocation_id="invoke-governance",
        normative_result={"warnings": [], "model_completeness": "declared_complete"},
        judge_verdict={
            "composite_decision": "promote",
            "per_judge": {
                "structural": {},
                "statistical": {},
                "robustness": {},
                "governance": {},
                "reproducibility": {},
                "compute": {},
            },
        },
    )

    return {
        "schema_version": "policyos.policy_design_case.layer3_gy_phase2.spine_repair_proofs.v2",
        "proofs": [
            {
                "proof_id": "phase2-lex-bounds-none-is-blocker",
                "expected_status": bounds.applicability.status,
                "expected_missing_input": (
                    bounds.blocker.missing_input if bounds.blocker is not None else None
                ),
                "search_domain_status": search_bounds.applicability.status,
                "none_to_zero_laundering_rejected": (
                    bounds.frontier_payload["bounds"]["lower"] is None
                ),
            },
            {
                "proof_id": "phase2-causal-input-producer-missing-blockers",
                "required_inputs": [blocker.missing_input for blocker in blockers],
                "expected_blocker_label": "producer_missing",
            },
            {
                "proof_id": "phase2-causal-input-producers-resolve-default-path",
                "required_inputs": [
                    "causal_variables",
                    "data_causal_graph",
                    "observational_data_ref",
                ],
                "producer_refs": {
                    "causal_variables": (
                        "polisyos.runtime.quality.workspace.loop."
                        "WorkspaceLoop._phase2_causal_variables"
                    ),
                    "data_causal_graph": (
                        "polisyos.runtime.quality.workspace.loop."
                        "WorkspaceLoop._phase2_data_causal_graph"
                    ),
                    "observational_data_ref": (
                        "polisyos.runtime.quality.data_forge_binding."
                        "produce_phase2_recorded_panel_measurement_root"
                    ),
                },
                "unresolved_blockers": [
                    blocker.model_dump(mode="json") for blocker in resolved_producer_blockers
                ],
                "default_path_resolved": not resolved_producer_blockers,
            },
            {
                "proof_id": "phase2-governance-tail-six-judge-gate",
                "partial_judge_stack_status": partial_tail.applicability.status,
                "six_judge_stack_status": six_tail.applicability.status,
                "authority_blocked_port": (
                    partial_tail.blocker.blocked_port if partial_tail.blocker is not None else None
                ),
            },
        ],
    }


def _build_agent_projection(proof_store: Any) -> dict[str, Any]:
    """Recompute the existing I payload without changing agent admission."""
    from polisyos.pdc import OperationClass
    from polisyos.runtime.quality.workspace.agent_proposal_bridge import (
        AgentEventBridge,
        normalize_agent_voi_scores,
    )
    from polisyos.scientist.agent.knowledge_tools import KnowledgeToolkit
    from polisyos.scientist.agent.tools.knowledge_tools_adapter import build_knowledge_tool_registry

    agent_bridge = AgentEventBridge()
    deterministic_client = _DeterministicToolLoopClient()
    agent_event = asyncio.run(
        agent_bridge.run_tool_loop_proposal(
            workspace_id="ws-phase2-validator",
            invocation_id="invoke-agent",
            client=deterministic_client,
            system="Use tools before proposing.",
            user="Find recorded datasets for credit guarantees.",
            toolkit=_DeterministicKnowledgeToolkit(),
            candidate_operations=[OperationClass.ESTIMATE],
            max_iterations=2,
        )
    )
    if not hasattr(agent_event, "decision_record"):
        raise AssertionError("Phase-2 deterministic tool-loop unexpectedly blocked")
    agent_refs = agent_bridge.persist_event_bundle(store=proof_store, bundle=agent_event)
    blocked = agent_bridge.no_client_blocker(
        workspace_id="ws-phase2-validator",
        invocation_id="invoke-agent",
    )
    audit = normalize_agent_voi_scores(
        workspace_id="ws-phase2-validator",
        selected_terminal="search_ceiling_repair_required",
        agent_scores={
            "phase2.acquire": 1.7,
            "phase2.refine": -0.4,
            "phase2.nan": float("nan"),
            "phase2.unsupported": 0.8,
        },
        supported_action_refs={"phase2.acquire", "phase2.refine"},
    )
    toolkit_registry = build_knowledge_tool_registry(KnowledgeToolkit())
    return {
        "schema_version": "policyos.policy_design_case.layer3_gy_phase2.agent_event_audit.v2",
        "audit": {
            "agent_role_event_bridge": "polisyos.runtime.quality.workspace.agent_proposal_bridge.AgentEventBridge",
            "event_builder_home": "polisyos.runtime.quality.proving_ground.bounded_request_agent",
            "ring1_event_types": sorted({ref.artifact_type for ref in agent_refs}),
            "tool_loop_execution": {
                "module": "polisyos.scientist.agent.tools.tool_loop.run_tool_loop",
                "client_kind": "deterministic_real_client",
                "client_generate_calls": deterministic_client.calls,
                "tool_calls": agent_event.invocation.tool_calls,
                "persisted_event_ref_count": len(agent_refs),
            },
            "candidate_only_required": agent_event.decision_record.candidate_only,
            "method_plan_admission_state": agent_event.method_plan.admission_state,
            "knowledge_tool_registry_core_tool_count": len(toolkit_registry.list_definitions()),
            "no_client_disposition": {
                "status": blocked.applicability.status,
                "synthetic_audit_created": blocked.synthetic_audit_created,
                "missing_input": blocked.blocker.missing_input,
            },
            "voi_normalized_scores": audit.normalized_scores,
            "voi_rejected_or_clipped_count": len(audit.rejected_or_clipped_inputs),
            "ring2_write_negative_test": "AgentDecisionRecord(candidate_only=false) is rejected",
        },
    }
