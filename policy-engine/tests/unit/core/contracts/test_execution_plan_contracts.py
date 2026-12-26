from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest

from polisyos.core.canon import to_canonical_bytes
from polisyos.core.canon.canon_json import CanonSpec
from polisyos.core.contracts import GraphIdentificationOutcome
from polisyos.core.contracts.execution_plan import (
    ExecutionPlan,
    IterationState,
    MethodCatalogSnapshot,
    MethodCompositionGroup,
    MethodCompositionMember,
    MethodDagNode,
    MethodPreconditionOutcome,
    MethodPreconditionSpec,
    PlanDataNeed,
    PreflightReport,
    ReproducibilityManifest,
)
from polisyos.core.contracts.scientist import (
    DiscoveryTaskProfileRef,
    GraphHypothesisRef,
    GraphHypothesisSetRef,
)
from polisyos.ir.analytics.causal_queries import CausalQuery, QueryType


def test_execution_plan_stable_hash_is_deterministic() -> None:
    plan = ExecutionPlan(
        plan_id="plan_test",
        run_id="R_test",
        data_needs=[PlanDataNeed(metric="macro.gdp", geography="PL")],
        method_dag=[
            MethodDagNode(
                node_id="m1",
                method_fqn="causal.inference.synthetic_control@1.0.0",
            )
        ],
    )
    left = plan.stable_hash()
    right = plan.stable_hash()
    assert left == right
    assert isinstance(left, str)
    assert len(left) >= 32


def test_method_dag_node_requires_fqn() -> None:
    with pytest.raises(Exception):
        MethodDagNode(node_id="m1", method_fqn="")


def test_execution_plan_defaults_are_aware_utc() -> None:
    plan = ExecutionPlan(plan_id="plan_utc")
    snapshot = MethodCatalogSnapshot(snapshot_id="snapshot_utc")
    state = IterationState(run_id="R_utc")
    manifest = ReproducibilityManifest(run_id="R_utc")

    assert plan.created_at.tzinfo is not None
    assert snapshot.generated_at.tzinfo is not None
    assert state.started_at.tzinfo is not None
    assert state.updated_at.tzinfo is not None
    assert manifest.created_at.tzinfo is not None


def test_execution_plan_rejects_naive_datetime_inputs() -> None:
    with pytest.raises(ValueError, match="Naive datetimes are not allowed"):
        ExecutionPlan(plan_id="plan_naive", created_at=datetime(2026, 1, 1, 12, 0, 0))


def test_execution_plan_legacy_input_port_wire_omits_new_field() -> None:
    plan = ExecutionPlan(
        plan_id="legacy-byte-control",
        method_dag=[
            MethodDagNode(
                node_id="method-a",
                method_fqn="policy.example@1.0.0",
                reads_slots=["ledger.flow"],
            )
        ],
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert plan.model_dump(mode="json")["schema_version"] == "1.0"
    assert "input_ports" not in plan.model_dump(mode="json")["method_dag"][0]
    assert (
        hashlib.sha256(to_canonical_bytes(plan, CanonSpec(forbid_floats=False))).hexdigest()
        == "d9e8c2f93073f5bcd3828f59890a1661c4d5b4cc6931fde39da32bf35435cec1"
    )


def test_execution_plan_graph_hypothesis_binding_is_versioned_and_optional() -> None:
    task_profile_ref = DiscoveryTaskProfileRef(
        artifact_id="sha256:" + "a" * 64,
        manifest_profile_sha256="sha256:" + "b" * 64,
    )
    hypothesis_set_ref = GraphHypothesisSetRef(
        artifact_id="sha256:" + "c" * 64,
        manifest_profile_sha256="sha256:" + "d" * 64,
    )
    causal_query = CausalQuery(
        query_type=QueryType.INTERVENTIONAL,
        treatment_variable="T",
        treatment_value=1.0,
        outcome_variable="Y",
    )

    legacy = ExecutionPlan(plan_id="legacy-without-graphs", schema_version="1.4")
    legacy_payload = legacy.model_dump(mode="json")
    assert "discovery_task_profile_ref" not in legacy_payload
    assert "causal_query" not in legacy_payload
    assert "graph_hypothesis_set_ref" not in legacy_payload
    assert set(ExecutionPlan.model_json_schema()["required"]).isdisjoint(
        {"discovery_task_profile_ref", "causal_query", "graph_hypothesis_set_ref"}
    )

    plan = ExecutionPlan(
        plan_id="graph-bound-v15",
        run_id="run-graph-bound",
        schema_version="1.5",
        discovery_task_profile_ref=task_profile_ref,
        causal_query=causal_query,
        graph_hypothesis_set_ref=hypothesis_set_ref,
        method_dag=[
            MethodDagNode(
                node_id="causal-method",
                method_fqn="causal.estimate@1.0.0",
                execution_strategy="custom",
                is_nuisance=True,
                dataset_ref="sha256:" + "e" * 64,
                reads_slots=["period_flow"],
                writes_slots=["effect"],
                state_writes=[],
                input_ports={
                    "period_flow": {
                        "source_kind": "registry_slot",
                        "slot_id": "ledger.flow",
                    }
                },
            )
        ],
    )
    assert ExecutionPlan.model_validate(plan.model_dump(mode="json")) == plan

    for field_name in ("discovery_task_profile_ref", "graph_hypothesis_set_ref"):
        with pytest.raises(ValueError, match="execution_plan_graph_hypothesis_binding_incomplete"):
            ExecutionPlan(
                plan_id=f"missing-{field_name}",
                schema_version="1.5",
                **{
                    field_name: task_profile_ref
                    if field_name == "discovery_task_profile_ref"
                    else hypothesis_set_ref
                },
            )

    with pytest.raises(
        ValueError,
        match="execution_plan_graph_hypothesis_refs_version_mismatch",
    ):
        ExecutionPlan(
            plan_id="graphs-on-old-version",
            schema_version="1.4",
            discovery_task_profile_ref=task_profile_ref,
            graph_hypothesis_set_ref=hypothesis_set_ref,
        )

    with pytest.raises(
        ValueError,
        match="execution_plan_graph_hypothesis_refs_require_exact_profiles",
    ):
        ExecutionPlan(
            plan_id="unbound-graph-profile",
            run_id="run-graph-bound",
            schema_version="1.5",
            discovery_task_profile_ref=task_profile_ref.model_copy(
                update={"manifest_profile_sha256": None}
            ),
            causal_query=causal_query,
            graph_hypothesis_set_ref=hypothesis_set_ref,
        )

    with pytest.raises(
        ValueError,
        match="execution_plan_graph_hypothesis_binding_incomplete",
    ):
        ExecutionPlan(
            plan_id="graph-bound-without-query",
            run_id="run-graph-bound",
            schema_version="1.5",
            discovery_task_profile_ref=task_profile_ref,
            graph_hypothesis_set_ref=hypothesis_set_ref,
        )

    legacy_report = PreflightReport(schema_version="1.2")
    legacy_report_payload = legacy_report.model_dump(mode="json")
    assert "discovery_task_profile_ref" not in legacy_report_payload
    assert "graph_hypothesis_set_ref" not in legacy_report_payload
    assert "graph_identification_status" not in legacy_report_payload
    report_schema = PreflightReport.model_json_schema()
    assert set(report_schema.get("required", [])).isdisjoint(
        {
            "discovery_task_profile_ref",
            "graph_hypothesis_set_ref",
            "graph_identification_status",
        }
    )
    bound_report = PreflightReport(
        schema_version="1.3",
        discovery_task_profile_ref=task_profile_ref,
        graph_hypothesis_set_ref=hypothesis_set_ref,
        graph_identification_status="not_established",
    )
    assert PreflightReport.model_validate(bound_report.model_dump(mode="json")) == bound_report

    candidate_ref = GraphHypothesisRef(
        artifact_id="sha256:" + "e" * 64,
        manifest_profile_sha256="sha256:" + "f" * 64,
    )
    candidate_outcome = GraphIdentificationOutcome(
        graph_hypothesis_ref=candidate_ref,
        hypothesis_id="hypothesis-one",
        identification_algorithm_version="causal_engine_identification_projection_v2",
        identification_status="identified",
        identifiability_score=1.0,
    )
    candidate_report = PreflightReport(
        schema_version="1.4",
        discovery_task_profile_ref=task_profile_ref,
        graph_hypothesis_set_ref=hypothesis_set_ref,
        graph_identification_status="all_retained_candidates_identified",
        graph_identification_scope="retained_candidate_hypotheses_only",
        graph_identification_outcomes=[candidate_outcome],
        ready_to_run=True,
    )
    assert PreflightReport.model_validate(candidate_report.model_dump(mode="json")) == (
        candidate_report
    )
    with pytest.raises(
        ValueError,
        match="preflight_limited_graph_identification_cannot_be_ready",
    ):
        PreflightReport(
            schema_version="1.4",
            discovery_task_profile_ref=task_profile_ref,
            graph_hypothesis_set_ref=hypothesis_set_ref,
            graph_identification_status="no_retained_candidate_fully_identified",
            graph_identification_scope="retained_candidate_hypotheses_only",
            graph_identification_outcomes=[
                candidate_outcome.model_copy(
                    update={"identification_status": "hedge_found", "identifiability_score": 0.0}
                )
            ],
            ready_to_run=True,
        )


def test_compiler_method_metadata_is_v14_and_legacy_defaults_keep_wire_shape() -> None:
    legacy = MethodDagNode(node_id="legacy", method_fqn="policy.example@1.0.0")
    assert set(legacy.model_dump(mode="json")) == {
        "node_id",
        "method_fqn",
        "method_version",
        "backend",
        "params",
        "depends_on",
        "reads_slots",
        "writes_slots",
        "incompatibilities",
        "deprecations",
        "notes",
    }
    with pytest.raises(ValueError, match="execution_plan_compiler_fields_version_mismatch"):
        ExecutionPlan(
            plan_id="compiler-fields-v13",
            schema_version="1.3",
            method_dag=[
                legacy.model_copy(update={"execution_strategy": "custom", "is_nuisance": True})
            ],
        )

    plan = ExecutionPlan(
        plan_id="compiler-fields-v14",
        schema_version="1.4",
        method_dag=[
            MethodDagNode(
                node_id="compiler-node",
                method_fqn="causal.nuisance.outcome_model@1.0.0",
                execution_strategy="custom",
                backend_target=None,
                is_nuisance=True,
                dataset_ref="sha256:" + "a" * 64,
                skip_if_failed=["upstream"],
            )
        ],
    )
    assert ExecutionPlan.model_validate(plan.model_dump(mode="json")) == plan


def test_execution_plan_input_ports_require_v12_and_exact_abi_keys() -> None:
    source = {"source_kind": "registry_slot", "slot_id": "ledger.flow"}
    node = MethodDagNode(
        node_id="method-a",
        method_fqn="policy.example@1.0.0",
        reads_slots=["period_flow"],
        input_ports={"period_flow": source},
    )

    with pytest.raises(ValueError, match="execution_plan_input_ports_version_mismatch"):
        ExecutionPlan(plan_id="legacy-map", method_dag=[node])
    with pytest.raises(ValueError, match="execution_plan_input_ports_abi_coverage_mismatch"):
        ExecutionPlan(
            plan_id="incomplete-map",
            schema_version="1.2",
            method_dag=[node.model_copy(update={"input_ports": {"other": source}})],
        )

    plan = ExecutionPlan(plan_id="mapped", schema_version="1.2", method_dag=[node])
    assert plan.model_dump(mode="json")["method_dag"][0]["input_ports"] == {"period_flow": source}


def test_nested_method_composition_lowers_and_hashes_parallel_permutations_equally() -> None:
    def build(
        *, reverse_nodes: bool, reverse_branches: bool, reverse_groups: bool
    ) -> ExecutionPlan:
        nodes = [MethodDagNode(node_id=name, method_fqn=f"policy.{name}@1.0.0") for name in "abcd"]
        if reverse_nodes:
            nodes.reverse()
        branches = MethodCompositionGroup(
            group_id="parallel-branches",
            parent_ref="pipeline",
            mode="parallel",
            participants=tuple(
                MethodCompositionMember(member_kind="method_node", ref=name)
                for name in ("ba" if reverse_branches else "ab")
            ),
        )
        pipeline = MethodCompositionGroup(
            group_id="pipeline",
            parent_ref=None,
            mode="sequence",
            participants=(
                MethodCompositionMember(member_kind="group", ref="parallel-branches"),
                MethodCompositionMember(member_kind="method_node", ref="c"),
                MethodCompositionMember(member_kind="method_node", ref="d"),
            ),
        )
        groups = (pipeline, branches) if reverse_groups else (branches, pipeline)
        return ExecutionPlan(
            plan_id="nested-method-plan",
            schema_version="1.3",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            method_dag=nodes,
            composition_groups=groups,
        )

    first = build(reverse_nodes=False, reverse_branches=False, reverse_groups=False)
    second = build(reverse_nodes=True, reverse_branches=True, reverse_groups=True)

    assert first.normalized_method_edges() == second.normalized_method_edges()
    assert [(edge.src, edge.dst) for edge in first.normalized_method_edges()] == [
        ("a", "c"),
        ("b", "c"),
        ("c", "d"),
    ]
    assert first.stable_hash() == second.stable_hash()
    assert first.composition_groups[0].join_policy == "all"


def test_empty_method_composition_is_refused_before_execution() -> None:
    with pytest.raises(ValueError, match="at least 2"):
        MethodCompositionGroup(
            group_id="empty",
            parent_ref=None,
            mode="parallel",
            participants=(),
        )


def test_unknown_method_composition_member_is_refused_before_execution() -> None:
    group = MethodCompositionGroup(
        group_id="unknown-member",
        parent_ref=None,
        mode="parallel",
        participants=(
            MethodCompositionMember(member_kind="method_node", ref="missing-a"),
            MethodCompositionMember(member_kind="method_node", ref="missing-b"),
        ),
    )
    with pytest.raises(ValueError, match="method_node_missing"):
        ExecutionPlan(
            plan_id="invalid-composition",
            schema_version="1.3",
            method_dag=[
                MethodDagNode(node_id=name, method_fqn=f"policy.{name}@1.0.0") for name in "ab"
            ],
            composition_groups=[group],
        )


def test_composition_group_id_collision_is_refused() -> None:
    group = MethodCompositionGroup(
        group_id="method-a",
        parent_ref=None,
        mode="parallel",
        participants=(
            MethodCompositionMember(member_kind="method_node", ref="method-b"),
            MethodCompositionMember(member_kind="method_node", ref="method-c"),
        ),
    )
    with pytest.raises(ValueError, match="group_id_collision"):
        ExecutionPlan(
            plan_id="composition-collision",
            schema_version="1.3",
            method_dag=[
                MethodDagNode(node_id="method-a", method_fqn="policy.a@1.0.0"),
                MethodDagNode(node_id="method-b", method_fqn="policy.b@1.0.0"),
                MethodDagNode(node_id="method-c", method_fqn="policy.c@1.0.0"),
            ],
            composition_groups=[group],
        )


def test_method_precondition_spec_is_typed_and_rejects_freeform_authority() -> None:
    spec = MethodPreconditionSpec(
        requirement_id="positivity",
        version="1.0.0",
        input_ports=("design",),
        checker_fqn="causal.check_positivity@1.2.0",
        evidence_kind="method.diagnostic",
        unknown_disposition="blocked",
        violated_disposition="limited",
    )

    assert spec.input_ports == ("design",)
    with pytest.raises(ValueError, match="checker_fqn_must_be_versioned"):
        MethodPreconditionSpec(
            requirement_id="positivity",
            version="1.0.0",
            checker_fqn="causal.check_positivity",
            evidence_kind="method.diagnostic",
            unknown_disposition="blocked",
            violated_disposition="blocked",
        )
    with pytest.raises(ValueError, match="extra_forbidden"):
        MethodPreconditionSpec.model_validate(
            {
                **spec.model_dump(mode="python"),
                "llm_claimed_satisfied": True,
            }
        )


def test_precondition_outcome_requires_independent_content_bound_verifier() -> None:
    unknown = MethodPreconditionOutcome(
        requirement_id="positivity",
        requirement_version="1.0.0",
        method_fqn="causal.estimate@1.0.0",
        method_version="1.0.0",
        method_signature_digest="a" * 64,
        status="unknown",
        reason_code="evidence_not_available",
    )
    assert unknown.status == "unknown"

    selected_ref = {
        "artifact_id": "sha256:" + "b" * 64,
        "kind": "method.evidence",
        "media_type": "application/json",
        "manifest_profile_sha256": "sha256:" + "c" * 64,
    }
    resolved = {
        "requirement_id": "positivity",
        "requirement_version": "1.0.0",
        "method_fqn": "causal.estimate@1.0.0",
        "method_version": "1.0.0",
        "method_signature_digest": "a" * 64,
        "status": "satisfied",
        "evidence_ref": selected_ref,
        "evidence_content_hash": "d" * 64,
        "evidence_kind": "method.diagnostic",
        "evidence_producer_fqn": "causal.diagnostic@1.0.0",
        "evidence_producer_version": "1.0.0",
        "verifier_fqn": "causal.verify_diagnostic@1.0.0",
        "verifier_version": "1.0.0",
        "verifier_provenance_ref": {
            **selected_ref,
            "artifact_id": "sha256:" + "e" * 64,
            "kind": "method.verifier_provenance",
        },
        "verifier_identity": "causal.verify_diagnostic@1.0.0",
    }
    assert MethodPreconditionOutcome.model_validate(resolved).status == "satisfied"
    forged = {**resolved, "verifier_fqn": resolved["evidence_producer_fqn"]}
    with pytest.raises(ValueError, match="evidence_verifier_not_independent"):
        MethodPreconditionOutcome.model_validate(forged)
    with pytest.raises(ValueError, match="preflight_resolved_precondition_requires_cas_verifier"):
        PreflightReport(
            schema_version="1.2",
            method_precondition_outcomes=[
                MethodPreconditionOutcome.model_validate({**resolved, "method_node_id": "estimate"})
            ],
        )
