from __future__ import annotations

# ruff: noqa: S101
from datetime import UTC, datetime

import polisyos.runtime.quality as runtime_quality
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.policy_design_case_projection import PolicyDesignCaseAudience
from polisyos.pdc import (
    RuntimePolicyDesignCase,
    compile_runtime_policy_design_case,
    persist_runtime_policy_design_case_graph,
)
from polisyos.runtime.quality.argument_graph import (
    ARGUMENT_GRAPH_EXPORT_SCHEMA_VERSION,
    ARGUMENT_GRAPH_INSPECTION_SCHEMA_VERSION,
    ARGUMENT_GRAPH_SCHEMA_VERSION,
    build_argument_graph,
    build_argument_graph_quality_evidence_surfaces,
    export_argument_graph,
    inspect_argument_graph,
)
from polisyos.runtime.quality.projection_semantics import (
    build_policy_design_case_projection_from_runtime_graph,
)
from polisyos.scientist.methods.search.readiness import DecisionReadiness
from polisyos.scientist.validation.claim_support import (
    ClaimPublishability,
    SupportStrength,
    evaluate_claim_support,
)
from tests._helpers.hds_quality import sha
from tests._helpers.policy_design_case_projection import policy_design_case


def test_argument_graph_builder_emits_claim_to_readiness_path_and_exports_profiles() -> None:
    case = _argument_graph_case()

    graph = build_argument_graph(case)

    assert graph["schema_version"] == ARGUMENT_GRAPH_SCHEMA_VERSION
    assert graph["status"] == "pass"
    assert graph["capability_reality_label"] == "implemented"
    assert graph["authority_boundary"]["authoritative_for"] == [
        "argument_graph_structure",
        "warrant_inspection",
    ]
    assert "claim_authority" in graph["authority_boundary"]["may_not_use_for"]

    edge_kinds = [edge["edge_kind"] for edge in graph["edges"]]
    assert edge_kinds == [
        "claim_supported_by_argument",
        "argument_justified_by_warrant",
        "warrant_grounded_in_evidence",
        "evidence_bounded_by_authority",
        "authority_feeds_readiness",
    ]

    warrant = graph["warrants"][0]
    assert warrant["semantics"] == {
        "assumptions": [
            {
                "assumption_id": "assumption.parallel-trends",
                "statement": "Parallel-trends sensitivity remains bounded.",
                "source_refs": [sha("1")],
            }
        ],
        "applicability_predicates": [
            {
                "predicate_id": "applicability.ua-msme",
                "expression": "jurisdiction == 'UA' and population == 'wartime MSMEs'",
                "source_refs": [sha("2")],
            }
        ],
        "confidence_refs": [sha("3")],
        "reliability_refs": [sha("4")],
        "berl_refs": [sha("5")],
        "limits": [
            {
                "limit_id": "limit.no-postwar-extrapolation",
                "statement": "No extrapolation outside wartime credit observations.",
                "severity": "blocking_outside_scope",
                "source_refs": [sha("6")],
            }
        ],
    }

    inspection = inspect_argument_graph(graph)
    assert inspection["schema_version"] == ARGUMENT_GRAPH_INSPECTION_SCHEMA_VERSION
    assert inspection["status"] == "pass"
    assert inspection["summary"]["complete_claim_path_count"] == 1
    assert inspection["warrant_inspection"][0]["machine_inspectable"] is True

    exported = export_argument_graph(graph)
    assert exported["schema_version"] == ARGUMENT_GRAPH_EXPORT_SCHEMA_VERSION
    assert exported["standards"] == ["SACM", "CAE", "GSN"]
    assert exported["claims"][0]["sacm"]["claim"] == "claim-node-rec-1"
    assert exported["claims"][0]["sacm"]["argument_reasoning"] == ["arg-rec-1"]
    assert exported["claims"][0]["sacm"]["asserted_inference"] == ["warrant-rec-1"]
    assert exported["claims"][0]["cae"]["warrant"] == ["warrant-rec-1"]
    assert exported["claims"][0]["gsn"]["solution"] == ["evidence-rec-1"]
    assert exported["claims"][0]["gsn"]["context"] == ["authority-evidence-rec-1"]


def test_argument_graph_rejects_projection_only_authority_for_evidence() -> None:
    case = _argument_graph_case()
    case["evidence_records"][0]["runtime_authority_envelope"].update(
        {
            "authority_role": "projection_only",
            "provenance_kind": "runtime_projection",
        }
    )

    graph = build_argument_graph(case)
    inspection = inspect_argument_graph(graph)

    assert graph["status"] == "blocked"
    assert "argument_graph_evidence_authority_boundary_invalid" in {
        issue["code"] for issue in graph["issues"]
    }
    assert inspection["status"] == "blocked"
    assert inspection["claim_paths"][0]["complete"] is False


def test_argument_graph_blocks_warrant_without_typed_semantics() -> None:
    case = _argument_graph_case()
    warrant = case["warrants"][0]
    warrant["assumptions"] = []
    warrant["applicability_predicates"] = []
    warrant["confidence_refs"] = []
    warrant["reliability_refs"] = []
    warrant["berl_reliability_refs"] = []
    warrant["limits"] = []

    graph = build_argument_graph(case)

    assert graph["status"] == "blocked"
    assert {
        "argument_graph_warrant_assumptions_missing",
        "argument_graph_warrant_applicability_predicates_missing",
        "argument_graph_warrant_confidence_or_reliability_refs_missing",
        "argument_graph_warrant_limits_missing",
    } <= {issue["code"] for issue in graph["issues"]}
    assert inspect_argument_graph(graph)["warrant_inspection"][0]["machine_inspectable"] is False


def test_argument_graph_quality_surfaces_are_runtime_quality_api() -> None:
    graph = build_argument_graph(_argument_graph_case())
    surfaces = build_argument_graph_quality_evidence_surfaces(graph)

    assert runtime_quality.build_argument_graph is build_argument_graph
    assert runtime_quality.inspect_argument_graph is inspect_argument_graph
    assert runtime_quality.export_argument_graph is export_argument_graph
    assert surfaces["argument_graph"] == graph
    assert surfaces["argument_graph_inspection"]["status"] == "pass"
    assert surfaces["argument_graph_export"]["standards"] == ["SACM", "CAE", "GSN"]


def test_argument_graph_builds_from_runtime_pdc_graph_source() -> None:
    runtime_graph = compile_runtime_policy_design_case(
        run_id="run-w8b-runtime-graph",
        job_id="job-w8b-runtime-graph",
        claims=[
            {
                "claim_id": "claim-w8b",
                "claim_type": "recommendation",
                "claim_use": "decision_support",
                "text": "Graph-backed claim has a runtime warrant path.",
                "argument_refs": ["argument:claim-w8b"],
                "warrant_refs": ["warrant:claim-w8b"],
                "limitation_refs": ["limitation:claim-w8b"],
                "accepted_deficit_refs": ["deficit:claim-w8b"],
            }
        ],
        claim_registry={
            "claims": [
                {
                    "claim_id": "claim-w8b",
                    "data_refs": ["data:claim-w8b"],
                    "selected_norm_refs": ["norm:claim-w8b"],
                    "method_output_refs": ["method:claim-w8b"],
                }
            ],
        },
        closeout_verdict={
            "status": "closed",
            "verdict": "can_closeout",
            "can_closeout": True,
        },
    )

    graph = build_argument_graph(runtime_graph.model_dump(mode="json"))
    inspection = inspect_argument_graph(graph)
    exported = export_argument_graph(graph)

    assert graph["status"] == "pass"
    assert graph["summary"]["claim_count"] == 1
    assert graph["summary"]["warrant_count"] == 1
    assert inspection["status"] == "pass"
    assert exported["claims"][0]["cae"]["warrant"] == ["warrant:claim-w8b"]


def test_runtime_pdc_consumers_do_not_recover_removed_claim_evidence(tmp_path) -> None:
    claim_id = "claim-causal-evidence"
    data_ref = "data:msme-survival-panel"
    method_ref = "method:did-estimate"
    support_claim = {
        "claim_id": claim_id,
        "claim_family": "causal",
        "claim_type": "causal",
        "claim_use": "decision_support",
        "text": "Credit guarantees improve MSME survival.",
        "data_refs": [data_ref],
        "method_refs": [method_ref],
        "identification_strategy": "difference_in_differences",
    }
    supported_assessment = evaluate_claim_support(
        support_claim,
        base_readiness=DecisionReadiness.EXTERNAL_BRIEFING,
    )
    assert supported_assessment.support_strength is SupportStrength.SUPPORTED
    assert supported_assessment.publishability is ClaimPublishability.PUBLISHABLE
    assert supported_assessment.missing_predicates == []

    graph_claim = {
        key: support_claim[key]
        for key in ("claim_id", "claim_type", "claim_family", "claim_use", "text")
    }
    graph_claim.update(
        {
            "argument_refs": [f"argument:{claim_id}"],
            "warrant_refs": [f"warrant:{claim_id}"],
            "limitation_refs": [f"limitation:{claim_id}"],
        }
    )
    policy_case = policy_design_case()
    generated_at = datetime(2026, 5, 24, 12, 0, tzinfo=UTC)
    supported_graph = compile_runtime_policy_design_case(
        run_id="run-24",
        job_id="job-24",
        tenant_id="tenant-sensitive",
        policy_design_case=policy_case,
        claims=[graph_claim],
        claim_registry={
            "runtime_claim_registry_ref": "cas://claim-registry/run-24",
            "claims": [
                {
                    "claim_id": claim_id,
                    "data_refs": [data_ref],
                    "method_output_refs": [method_ref],
                }
            ],
        },
        generated_at=generated_at,
    )
    assert supported_graph.authority_envelope.authoritative_for == ("pdc_graph_structure",)
    assert {"claim_authority", "projection_authority"} <= set(
        supported_graph.authority_envelope.may_not_use_for
    )
    assert supported_graph.closeout_refs == ()
    assert supported_graph.closeout_verdict is None

    cas_root = tmp_path / "policy-cas"

    def persist_and_reopen(graph: RuntimePolicyDesignCase) -> RuntimePolicyDesignCase:
        artifact_ref = persist_runtime_policy_design_case_graph(
            graph,
            store=FileSystemCAS(cas_root),
        )
        return RuntimePolicyDesignCase.model_validate_json(
            FileSystemCAS(cas_root).get_bytes(artifact_ref)
        )

    reopened_supported_graph = persist_and_reopen(supported_graph)
    assert isinstance(reopened_supported_graph, RuntimePolicyDesignCase)
    supported_argument_graph = build_argument_graph(
        reopened_supported_graph.model_dump(mode="json")
    )
    supported_projection = build_policy_design_case_projection_from_runtime_graph(
        runtime_pdc_graph=reopened_supported_graph,
        surface="reviewer_detail",
        audience=PolicyDesignCaseAudience.REVIEWER,
        generated_at=generated_at,
    )

    assert supported_argument_graph["readiness"][0]["status"] != "pass"
    assert {
        "claim_authority",
        "readiness_authority",
        "runtime_closeout_authority",
    } <= set(supported_argument_graph["authority_boundary"]["may_not_use_for"])
    assert supported_projection["authority_role"] == "projection_only"
    assert supported_projection["authoritative_for"] == []
    assert supported_projection["closeout_truth"]["can_closeout"] is False
    assert "publishable" not in supported_projection["states"]

    relabelled = {**support_claim, "text": "MSME survival improves with credit guarantees."}
    assert (
        evaluate_claim_support(
            relabelled,
            base_readiness=DecisionReadiness.EXTERNAL_BRIEFING,
        ).publishability
        is supported_assessment.publishability
    )

    removed_support_claim = {
        **support_claim,
        "data_refs": [],
        "method_refs": [],
        "identification_strategy": "",
    }
    removed_assessment = evaluate_claim_support(
        removed_support_claim,
        base_readiness=DecisionReadiness.EXTERNAL_BRIEFING,
    )
    assert removed_assessment.support_strength is SupportStrength.UNSUPPORTED
    assert removed_assessment.publishability is ClaimPublishability.REVIEW_REQUIRED
    assert removed_assessment.issues[0]["severity"] == "fail"
    assert removed_assessment.issues[0]["code"] == "claim_support_missing_required_predicates"

    scoped_issue = {
        **removed_assessment.issues[0],
        "module_id": "claim_support",
        "owner": "team-scientist-evidence",
    }
    removed_graph = compile_runtime_policy_design_case(
        run_id="run-24",
        job_id="job-24",
        tenant_id="tenant-sensitive",
        policy_design_case=policy_case,
        claims=[graph_claim],
        claim_registry={
            "runtime_claim_registry_ref": "cas://claim-registry/run-24",
            "claims": [{"claim_id": claim_id, "data_refs": [], "method_output_refs": []}],
        },
        closeout_verdict={
            "status": "blocked",
            "verdict": "cannot_closeout",
            "can_closeout": False,
            "issues": [scoped_issue],
        },
        generated_at=generated_at,
    )
    assert removed_graph.claim_graph.claims[0].producer_binding_refs == ()
    assert removed_graph.closeout_verdict is not None
    assert removed_graph.closeout_verdict["issues"][0]["claim_id"] == claim_id

    reopened_removed_graph = persist_and_reopen(removed_graph)
    removed_argument_graph = build_argument_graph(reopened_removed_graph.model_dump(mode="json"))
    removed_projection = build_policy_design_case_projection_from_runtime_graph(
        runtime_pdc_graph=reopened_removed_graph,
        surface="reviewer_detail",
        audience=PolicyDesignCaseAudience.REVIEWER,
        generated_at=generated_at,
    )

    assert removed_argument_graph["status"] == "blocked"
    # No evidence edge reaches authority, so there is no reachable readiness node.
    assert removed_argument_graph["readiness"] == []
    assert "argument_graph_evidence_missing" in {
        issue["code"] for issue in removed_argument_graph["issues"]
    }
    assert removed_projection["authority_role"] == "projection_only"
    assert removed_projection["authoritative_for"] == []
    assert removed_projection["closeout_truth"]["can_closeout"] is False
    blocker = next(
        row
        for row in removed_projection["closeout_truth"]["blockers"]
        if row["code"] == scoped_issue["code"]
    )
    assert blocker["module_id"] == "claim_support"
    assert blocker["owner"] == "team-scientist-evidence"
    assert any(
        gap["gap_code"] == scoped_issue["code"] and gap["gap_family"] == "closeout"
        for gap in removed_projection["projection_gaps"]
    )


def _argument_graph_case() -> dict[str, object]:
    return {
        "case_id": "pdc-run-1",
        "run_id": "run-1",
        "job_id": "job-1",
        "tenant_id": "tenant-1",
        "effective_execution_profile": "production",
        "final_major_claims": [
            {
                "claim_id": "rec_1",
                "claim_text": "Targeted credit support is conditionally admissible.",
                "assurance_node_id": "claim-node-rec-1",
                "claim_ref": sha("a"),
                "major": True,
                "argument_refs": ["arg-rec-1"],
                "warrant_refs": ["warrant-rec-1"],
                "evidence_refs": ["evidence-rec-1"],
                "readiness_refs": ["readiness-rec-1"],
            }
        ],
        "arguments": [
            {
                "argument_id": "arg-rec-1",
                "claim_id": "rec_1",
                "strategy": "triangulated_policy_design_case",
                "evidence_refs": ["evidence-rec-1"],
                "warrant_refs": ["warrant-rec-1"],
            }
        ],
        "warrants": [
            {
                "warrant_id": "warrant-rec-1",
                "claim_id": "rec_1",
                "warrant_text": (
                    "Legal, data, method, and scholar evidence jointly bound the claim."
                ),
                "argument_refs": ["arg-rec-1"],
                "evidence_refs": ["evidence-rec-1"],
                "assumptions": [
                    {
                        "assumption_id": "assumption.parallel-trends",
                        "statement": "Parallel-trends sensitivity remains bounded.",
                        "source_refs": [sha("1")],
                    }
                ],
                "applicability_predicates": [
                    {
                        "predicate_id": "applicability.ua-msme",
                        "expression": "jurisdiction == 'UA' and population == 'wartime MSMEs'",
                        "source_refs": [sha("2")],
                    }
                ],
                "confidence_refs": [sha("3")],
                "reliability_refs": [sha("4")],
                "berl_reliability_refs": [sha("5")],
                "limits": [
                    {
                        "limit_id": "limit.no-postwar-extrapolation",
                        "statement": "No extrapolation outside wartime credit observations.",
                        "severity": "blocking_outside_scope",
                        "source_refs": [sha("6")],
                    }
                ],
            }
        ],
        "evidence_records": [
            {
                "evidence_id": "evidence-rec-1",
                "claim_id": "rec_1",
                "evidence_ref": sha("7"),
                "producer_component": "scholar",
                "runtime_event_ref": "event://scholar/support/1",
                "runtime_authority_envelope": {
                    "authority_role": "producer_authority",
                    "provenance_kind": "runtime_emitted",
                    "cas_ref": sha("7"),
                    "runtime_event_ref": "event://scholar/support/1",
                    "authoritative_for": ["evidence_support"],
                    "may_not_use_for": ["projection_authority"],
                },
            }
        ],
        "readiness_records": [
            {
                "readiness_id": "readiness-rec-1",
                "claim_id": "rec_1",
                "status": "publishable",
                "readiness_check": "policy_design_case.argument_graph",
                "authority_refs": ["authority-evidence-rec-1"],
                "blocker_refs": [],
            }
        ],
    }
