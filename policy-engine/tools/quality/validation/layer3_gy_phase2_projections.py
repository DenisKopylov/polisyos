"""Build Phase-2 design inputs and projections from the real workflow owners."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import sys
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


_AUDIT_LINEAGE_KNOWLEDGE_TOOL_NAMES = frozenset(
    {
        "find_causal_evidence_v1_audit",
        "get_mechanism_evidence_v1_audit",
        "audit_academic_claim_lineage",
    }
)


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
    from polisyos.scientist.agent.tools.knowledge_tools_adapter import (
        _INCLUDE_METHODS,
        build_knowledge_tool_registry,
    )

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
    registered_tool_names = [definition.name for definition in toolkit_registry.list_definitions()]
    if len(registered_tool_names) != len(set(registered_tool_names)):
        raise AssertionError("phase2_knowledge_tool_registry_duplicate_tool_identity")
    registered_tool_name_set = set(registered_tool_names)
    if registered_tool_name_set != _INCLUDE_METHODS:
        raise AssertionError(
            "phase2_knowledge_tool_registry_membership_mismatch:"
            f"missing={sorted(_INCLUDE_METHODS - registered_tool_name_set)}:"
            f"extra={sorted(registered_tool_name_set - _INCLUDE_METHODS)}"
        )
    core_tool_names = sorted(registered_tool_name_set - _AUDIT_LINEAGE_KNOWLEDGE_TOOL_NAMES)
    audit_lineage_tool_names = sorted(
        registered_tool_name_set & _AUDIT_LINEAGE_KNOWLEDGE_TOOL_NAMES
    )
    return {
        "schema_version": "policyos.policy_design_case.layer3_gy_phase2.agent_event_audit.v3",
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
            "knowledge_tool_registry_tool_names": sorted(registered_tool_names),
            "knowledge_tool_registry_tool_count": len(registered_tool_names),
            "knowledge_tool_registry_core_tool_names": core_tool_names,
            "knowledge_tool_registry_core_tool_count": len(core_tool_names),
            "knowledge_tool_registry_audit_lineage_tool_names": audit_lineage_tool_names,
            "knowledge_tool_registry_audit_lineage_tool_count": len(audit_lineage_tool_names),
            "knowledge_tool_registry_missing_audit_lineage_tool_names": sorted(
                _AUDIT_LINEAGE_KNOWLEDGE_TOOL_NAMES - registered_tool_name_set
            ),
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


_LEX_COMPATIBILITY_ALLOWLIST = [
    "tests/unit/scientist/policy_design/test_phase_b_hierarchical_search.py"
]
_LEGACY_FLAGS = {
    "require_explicit_parameter_bounds": False,
    "allow_legacy_shadow_inferred_bounds": True,
}


def _build_lex_bounds_strangle_receipt(repo_root: Path) -> dict[str, Any]:
    src_false_assignments, source_scope = _find_flag_assignments(repo_root, "src")
    compatibility_test_assignments, test_scope = _find_flag_assignments(repo_root, "tests")
    unexpected_compatibility_assignments = [
        item
        for item in compatibility_test_assignments
        if item.split(":", maxsplit=1)[0] not in _LEX_COMPATIBILITY_ALLOWLIST
    ]
    return {
        "schema_version": "policyos.policy_design_case.layer3_gy_phase2.strangle_receipt.v2",
        "strangle_receipt": {
            "receipt_id": "layer3-gy-phase2-lex-bounds-strangle",
            "pattern_id": "P28",
            "predecessor_ref": "scientist.policy_design.search._derive_bounds",
            "replacement_ref": "scientist.policy_design.search.derive_phase2_parameter_bounds",
            "replaced_behavior": "optional_bounds_none_to_inferred_legacy_shadow_bounds",
            "default_flipped": True,
            "assignment_census": {
                "inputs": [source_scope, test_scope],
                "selector": "Python keyword or named assignment of a literal legacy boolean",
                "unresolved_by_construction": [
                    "dynamic values",
                    "mapping expansion",
                    "starred unpacking",
                ],
            },
            "src_false_assignments": src_false_assignments,
            "compatibility_allowlist": list(_LEX_COMPATIBILITY_ALLOWLIST),
            "compatibility_test_assignments": compatibility_test_assignments,
            "unexpected_compatibility_assignments": unexpected_compatibility_assignments,
            "fence_status": "fenced_compatibility_only",
            "runtime_state_param_fence_status": "rejects_legacy_flags_before_adapter",
            "runtime_injection_path_ref": (
                "polisyos.scientist.nodes.builtins.planning."
                "run_hierarchical_policy_search.RunHierarchicalPolicySearchNode"
            ),
            "runtime_state_param_disallowed_flags": [
                "require_explicit_parameter_bounds=False",
                "allow_legacy_shadow_inferred_bounds=True",
            ],
            "runtime_guard_tests": [
                "tests/unit/scientist/nodes/builtins/planning/"
                "test_run_hierarchical_policy_search.py::"
                "test_run_hierarchical_policy_search_rejects_runtime_legacy_inferred_bounds_config"
            ],
            "deletion_status": "pending_compatibility_tests_only",
            "deletion_condition": (
                "Remove compatibility tests and the legacy inferred-bounds branch after "
                "downstream callers have migrated to explicit bounds."
            ),
            "guard_tests": [
                "tests/repo_quality/architecture/test_layer3_gy_artifact_lifecycle.py::"
                "test_layer3_gy_legacy_inferred_bounds_are_fenced_out_of_src",
                "tests/repo_quality/architecture/test_layer3_gy_artifact_lifecycle.py::"
                "test_layer3_gy_lex_bounds_strangle_receipt_is_committed_and_fenced",
            ],
        },
    }


def _literal_flag_lines(source: str) -> list[int]:
    """Count actual literal assignments, including inline and split keywords."""
    hits = []

    def record(target: ast.expr | ast.keyword, value: ast.expr | None) -> None:
        if isinstance(target, (ast.List, ast.Tuple)) and isinstance(value, (ast.List, ast.Tuple)):
            if len(target.elts) == len(value.elts):
                for left, right in zip(target.elts, value.elts, strict=True):
                    record(left, right)
            return
        if isinstance(target, ast.keyword):
            name = target.arg
        elif isinstance(target, ast.Name):
            name = target.id
        elif isinstance(target, ast.Attribute):
            name = target.attr
        else:
            return
        if (
            name in _LEGACY_FLAGS
            and isinstance(value, ast.Constant)
            and value.value is _LEGACY_FLAGS[name]
        ):
            hits.append(target.lineno)

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.keyword):
            record(node, node.value)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            record(node.target, node.value)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                record(target, node.value)
    return sorted(hits)


def _find_flag_assignments(repo_root: Path, folder: str) -> tuple[list[str], dict[str, Any]]:
    """Read every Python member and refuse incomplete traversal or parsing."""
    root = repo_root / folder
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f"phase2_lex_missing_source_root:{folder}")

    def unreadable(error: OSError) -> None:
        raise error

    paths = []
    for parent, directories, files in os.walk(root, onerror=unreadable):
        directory = Path(parent)
        if any((directory / name).is_symlink() for name in directories):
            raise ValueError(f"phase2_lex_unresolved_directory:{directory}")
        paths.extend(directory / name for name in files if name.endswith(".py"))
    if not paths:
        raise ValueError(f"phase2_lex_empty_source_root:{folder}")
    findings = []
    inputs = {}
    reads = {}
    for path in sorted(paths):
        relative = path.relative_to(repo_root).as_posix()
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"phase2_lex_unresolved_file:{relative}")
        raw = path.read_bytes()
        reads[relative] = "sha256:" + hashlib.sha256(raw).hexdigest()
        source = raw.decode("utf-8")
        if not any(name in source for name in _LEGACY_FLAGS):
            continue
        inputs[relative] = reads[relative]
        findings.extend(f"{relative}:{line}" for line in _literal_flag_lines(source))
    if set(paths) != set(root.rglob("*.py")):
        raise ValueError(f"phase2_lex_source_membership_changed:{folder}")
    # Retain the full input population in the command evidence, as with
    # admission manifests. Bind it without duplicating the file list in Git.
    raw_reads = json.dumps(reads, sort_keys=True)
    print(json.dumps({"phase2_lex_reads": reads, "root": folder}, sort_keys=True), file=sys.stderr)
    return findings, {
        "root": folder,
        "selector": "**/*.py",
        "files_read": len(reads),
        "read_set_sha256": "sha256:" + hashlib.sha256(raw_reads.encode()).hexdigest(),
        "files_with_flag_names": inputs,
        "files_without_flag_names": len(reads) - len(inputs),
    }
