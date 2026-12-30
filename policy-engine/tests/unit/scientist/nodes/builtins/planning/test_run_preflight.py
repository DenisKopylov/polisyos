from __future__ import annotations

from unittest.mock import patch

import pytest

from polisyos.scientist.nodes.builtins.planning.build_execution_plan import BuildExecutionPlanNode
from polisyos.scientist.nodes.builtins.planning.build_method_catalog_snapshot import (
    BuildMethodCatalogSnapshotNode,
)
from polisyos.scientist.nodes.builtins.planning.run_preflight import RunPreflightNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_PREFLIGHT_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.state_branching import (
    branch_state as real_branch_state,
)


def _prepare_state(execution_context, minimal_state):
    """Run prerequisite nodes to populate plan + catalog refs."""
    plan_outcome = BuildExecutionPlanNode().execute(execution_context, minimal_state)
    assert plan_outcome.status == "ok"
    catalog_outcome = BuildMethodCatalogSnapshotNode().execute(
        execution_context, plan_outcome.state
    )
    assert catalog_outcome.status == "ok"
    return catalog_outcome.state


def test_preflight_success(execution_context, minimal_state):
    state = _prepare_state(execution_context, minimal_state)
    outcome = RunPreflightNode().execute(execution_context, state)
    # Preflight may pass or fail depending on method bindings, but it should not error
    assert outcome.status in ("ok", "fail")
    assert ARTIFACT_PREFLIGHT_REPORT_REF in outcome.state.artifacts_index
    assert outcome.state.params.get("preflight_ready") is not None
    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.core.contracts.execution_plan import PreflightReport

    report_ref = outcome.state.artifacts_index[ARTIFACT_PREFLIGHT_REPORT_REF]
    report = validate_core_model_json_artifact(PreflightReport, execution_context.store, report_ref)
    assert report.graph_identification_status is None
    assert "graph_hypothesis_set_ref" not in report.model_dump(mode="json")


def test_preflight_missing_binds(execution_context, minimal_state):
    """Missing execution plan and catalog refs causes fail."""
    outcome = RunPreflightNode().execute(execution_context, minimal_state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "node.missing_input"


def test_preflight_partial_only_plan(execution_context, minimal_state):
    """With only the execution plan but no catalog, preflight fails."""
    plan_outcome = BuildExecutionPlanNode().execute(execution_context, minimal_state)
    assert plan_outcome.status == "ok"
    outcome = RunPreflightNode().execute(execution_context, plan_outcome.state)
    assert outcome.status == "fail"
    assert outcome.error.code == "node.missing_input"


def test_preflight_invalid_input_load_returns_typed_fail(
    execution_context, minimal_state, monkeypatch: pytest.MonkeyPatch
):
    state = _prepare_state(execution_context, minimal_state)

    def _boom(*args, **kwargs):
        del args, kwargs
        raise OSError("cas-unavailable")

    monkeypatch.setattr(execution_context.store, "get_bytes", _boom)
    outcome = RunPreflightNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "node.invalid_state"
    assert "cas-unavailable" in outcome.error.message


def test_preflight_uses_branch_state_for_declared_outputs(
    execution_context,
    minimal_state,
):
    state = _prepare_state(execution_context, minimal_state)
    state.params["nested"] = {"baseline": True}
    observed: dict[str, tuple[str, ...]] = {}

    def _spy_branch(base_state, *, write_paths=()):
        observed["write_paths"] = tuple(write_paths)
        return real_branch_state(base_state, write_paths=write_paths)

    with patch(
        "polisyos.scientist.nodes.builtins.planning.run_preflight.branch_state",
        _spy_branch,
    ):
        outcome = RunPreflightNode().execute(execution_context, state)

    assert outcome.status in ("ok", "fail")
    assert observed["write_paths"] == (
        "params.preflight_ready",
        "params.preflight_diagnostics",
        "params.preflight_report_ref",
        "artifacts_index.preflight_report_ref",
        "preflight_report_ref",
    )
    assert state.params["nested"] == {"baseline": True}
    assert ARTIFACT_PREFLIGHT_REPORT_REF not in state.artifacts_index
    assert ARTIFACT_PREFLIGHT_REPORT_REF in outcome.state.artifacts_index


@pytest.mark.parametrize("conditional_law", [True, False], ids=["identified-idc", "unbound-aipw"])
def test_causal_plan_refuses_graph_without_estimation(conditional_law):
    from polisyos.foundry.methods.catalog.causal.estimand_compiler import compile_estimand
    from polisyos.foundry.methods.catalog.causal.id_engine import idc_algorithm
    from polisyos.ir.analytics.causal_graph import CausalEdge, CausalGraphModel, EdgeMark, GraphType
    from polisyos.ir.analytics.estimand import ConditionalInterventionNode, make_backdoor_estimand
    from polisyos.scientist.orchestration.llm.cycle import build_causal_execution_plan

    if conditional_law:
        graph = CausalGraphModel(
            graph_type=GraphType.DAG,
            nodes=["X", "Y", "Z"],
            edges=[
                CausalEdge(src=src, dst=dst, mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW)
                for src, dst in [("X", "Y"), ("Z", "X")]
            ],
        )
        identification = idc_algorithm(
            treatment=frozenset({"X"}),
            outcome=frozenset({"Y"}),
            conditions=frozenset({"Z"}),
            graph=graph,
        )
        estimand = identification.estimand_ast
        assert estimand is not None and estimand.identification_method == "idc"
        warning = "idc_conditional_law_execution_unavailable"
        expected_methods = []
    else:
        backdoor = make_backdoor_estimand(treatment="X", outcome="Y", adjustment_set=("Z",))
        estimand = backdoor.model_copy(
            update={
                "root": ConditionalInterventionNode(
                    treatment="X", outcome="Y", condition_vars=("Z",), inner_do_node=backdoor.root
                )
            }
        )
        warning = "conditional_aipw_requires_bound_stratum"
        expected_methods = ["causal.diagnostics.positivity_check"]

    _, compiled = compile_estimand(estimand, run_id="conditional-plan", n_obs=500)
    assert [node.method_fqn for node in compiled.nodes] == expected_methods
    assert compiled.warnings == (warning,)
    with pytest.raises(ValueError, match=f"^causal_execution_plan_unavailable: {warning}$"):
        build_causal_execution_plan(
            run_id="conditional-plan", estimand_ast=estimand, data_needs=[], n_obs=500
        )


@pytest.mark.parametrize("recovery", [False, True], ids=["backdoor", "limited-recovery"])
def test_catalog_constrained_plan_reaches_preflight_audit_with_exact_sources(
    execution_context,
    minimal_state,
    recovery,
):
    from polisyos.core.artifacts import (
        ArtifactRef,
        ensure_ir_artifact_store,
        validate_core_model_json_artifact,
    )
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref
    from polisyos.core.contracts.execution_plan import (
        ExecutionPlan,
        MethodCatalogSnapshot,
        PreflightReport,
    )
    from polisyos.foundry.methods.catalog.causal.recoverability_engine import ordered_recovery
    from polisyos.ir.analytics.estimand import (
        DistributionDomain,
        DistributionRef,
        EstimandAST,
        ProductNode,
        SumNode,
    )
    from polisyos.ir.analytics.mgraph import MissingnessKind, build_mgraph, extract_mgraph_metadata
    from polisyos.ir.governance.policy_spec import PolicySpec
    from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
    from polisyos.ir.model_layer.model_spec import ModelSpec
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact
    from polisyos.scientist.nodes.builtins.planning.build_method_catalog_snapshot import (
        BuildMethodCatalogSnapshotNode,
    )
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF,
        INPUT_REGISTRY_BUNDLE_REF,
        INPUT_TRINITY_BUNDLE_REF,
    )
    from polisyos.scientist.orchestration.llm.cycle import build_causal_execution_plan

    catalog_state = BuildMethodCatalogSnapshotNode().execute(execution_context, minimal_state)
    assert catalog_state.status == "ok", catalog_state.error
    catalog_ref = catalog_state.state.artifacts_index[ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF]
    catalog = validate_core_model_json_artifact(
        MethodCatalogSnapshot, execution_context.store, catalog_ref
    )
    treatment = DistributionRef(
        domain=DistributionDomain.SOURCE,
        variables=("Y",),
        conditioning=("T", "Z"),
    )
    covariates = DistributionRef(domain=DistributionDomain.SOURCE, variables=("Z",))
    estimand = EstimandAST(
        query_str="P(Y|do(T))",
        outcome="Y",
        treatment="T",
        root=SumNode(
            summation_vars=("Z",),
            operand=ProductNode(factors=(treatment, covariates)),
        ),
        all_variables=("Y", "T", "Z"),
        identification_method="backdoor",
    )
    expected_notes = []
    if recovery:
        missingness_graph = build_mgraph(
            substantive_vars=["X", "Y"],
            directed_edges=[("X", "Y")],
            missingness_map={"X": MissingnessKind.MCAR},
        )
        estimand = ordered_recovery(
            graph=missingness_graph,
            mgraph_meta=extract_mgraph_metadata(missingness_graph),
        )
        expected_notes = ["cross_fitting_unavailable_for_missing_data_recovery"]
    proposal = build_causal_execution_plan(
        run_id=minimal_state.run_id,
        estimand_ast=estimand,
        data_needs=[],
        n_obs=1000 if recovery else 40,
        use_cross_fitting=recovery,
    )
    assert proposal.schema_version == "1.4"
    assert proposal.method_dag
    assert all(node.method_fqn.endswith(f"@{node.method_version}") for node in proposal.method_dag)
    assert all(node.execution_strategy is not None for node in proposal.method_dag)
    registered_fqns = {entry.fqn for entry in catalog.entries}
    uncatalogued_node_ids = {
        node.node_id for node in proposal.method_dag if node.method_fqn not in registered_fqns
    }
    if recovery:
        assert any(
            node.method_fqn == "causal.missing_data.aipw@1.0.0" for node in proposal.method_dag
        )
    else:
        assert not uncatalogued_node_ids
    candidate_ref = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(execution_context.store),
        TrinityBundle(
            problem_frame=ProblemFrame(
                problem_id="preflight_candidate_problem",
                domain=ProblemDomain.CUSTOM,
            ),
            policy_spec=PolicySpec(
                policy_id="preflight_candidate_policy",
                interventions=[],
            ),
            model_spec=ModelSpec(
                model_id="preflight_candidate_model",
                data_snapshot_ref="sha256:" + "a" * 64,
            ),
        ),
    )
    candidate_ref = ArtifactRef.model_validate(candidate_ref.model_dump(mode="python"))

    state = catalog_state.state.model_copy(deep=True)
    state.params["execution_plan"] = proposal
    state.inputs[INPUT_TRINITY_BUNDLE_REF] = candidate_ref
    built = BuildExecutionPlanNode().execute(execution_context, state)
    assert built.status == "ok", built.error
    preflighted = RunPreflightNode().execute(execution_context, built.state)
    report_ref = preflighted.state.preflight_report_ref
    assert report_ref is not None
    report = validate_core_model_json_artifact(PreflightReport, execution_context.store, report_ref)
    plan_ref = preflighted.state.execution_plan_ref
    assert plan_ref is not None and plan_ref.manifest_profile_sha256 is not None
    persisted_plan = validate_core_model_json_artifact(
        ExecutionPlan, execution_context.store, plan_ref
    )
    assert persisted_plan.notes == expected_notes
    assert catalog_ref.manifest_profile_sha256 is not None
    assert report.plan_ref == plan_ref
    assert report.catalog_snapshot_ref == catalog_ref
    assert {
        diagnostic.path[1]
        for diagnostic in report.diagnostics
        if diagnostic.code == "method_catalog.method_missing"
    } == uncatalogued_node_ids
    if uncatalogued_node_ids:
        assert not report.ready_to_run
    report_manifest = execution_context.store.get_manifest(report_ref)
    registry_ref = report.registry_bundle_ref
    assert registry_ref is not None
    assert preflighted.state.inputs[INPUT_REGISTRY_BUNDLE_REF] is not None
    expected_inputs = {
        "execution_plan": input_ref_from_artifact_ref(plan_ref, role="execution_plan"),
        "method_catalog_snapshot": input_ref_from_artifact_ref(
            catalog_ref, role="method_catalog_snapshot"
        ),
        "registry_bundle": input_ref_from_artifact_ref(registry_ref, role="registry_bundle"),
        "policy_candidate": input_ref_from_artifact_ref(candidate_ref, role="policy_candidate"),
    }
    assert {item.role: item for item in report_manifest.inputs} == expected_inputs

    node = proposal.method_dag[0]
    changed_node = node.model_copy(
        update={"method_fqn": node.method_fqn.rsplit("@", 1)[0] + "@99.0.0"}
    )
    changed_proposal = proposal.model_copy(
        update={"plan_id": proposal.plan_id + "_changed_method", "method_dag": [changed_node]}
    )
    changed_state = catalog_state.state.model_copy(deep=True)
    changed_state.params["execution_plan"] = changed_proposal
    changed_state.inputs[INPUT_TRINITY_BUNDLE_REF] = candidate_ref
    changed_built = BuildExecutionPlanNode().execute(execution_context, changed_state)
    assert changed_built.status == "ok", changed_built.error
    changed_preflight = RunPreflightNode().execute(execution_context, changed_built.state)
    changed_report_ref = changed_preflight.state.preflight_report_ref
    assert changed_report_ref is not None
    changed_report = validate_core_model_json_artifact(
        PreflightReport, execution_context.store, changed_report_ref
    )
    assert not changed_report.ready_to_run
    assert any(
        diagnostic.code == "method_catalog.method_missing"
        for diagnostic in changed_report.diagnostics
    )
    changed_manifest = execution_context.store.get_manifest(changed_report_ref)
    assert any(
        item.role == "policy_candidate"
        and item.manifest_profile_sha256 == candidate_ref.manifest_profile_sha256
        for item in changed_manifest.inputs
    )

    invalid_skip_node = proposal.method_dag[0].model_copy(
        update={"skip_if_failed": ["missing-plan-node"]}
    )
    invalid_skip_plan = proposal.model_copy(
        update={
            "plan_id": proposal.plan_id + "_invalid_skip",
            "method_dag": [invalid_skip_node, *proposal.method_dag[1:]],
        }
    )
    invalid_skip_state = catalog_state.state.model_copy(deep=True)
    invalid_skip_state.params["execution_plan"] = invalid_skip_plan
    invalid_skip_state.inputs[INPUT_TRINITY_BUNDLE_REF] = candidate_ref
    invalid_skip_built = BuildExecutionPlanNode().execute(execution_context, invalid_skip_state)
    assert invalid_skip_built.status == "ok", invalid_skip_built.error
    invalid_skip_preflight = RunPreflightNode().execute(execution_context, invalid_skip_built.state)
    invalid_skip_report_ref = invalid_skip_preflight.state.preflight_report_ref
    assert invalid_skip_report_ref is not None
    invalid_skip_report = validate_core_model_json_artifact(
        PreflightReport, execution_context.store, invalid_skip_report_ref
    )
    assert not invalid_skip_report.ready_to_run
    assert any(
        diagnostic.code == "method_plan.skip_if_failed_target_invalid"
        for diagnostic in invalid_skip_report.diagnostics
    )


def test_typed_plan_candidate_is_audited_and_blocked_before_execution(
    execution_context,
    minimal_state,
):
    """Bind a plan candidate to a selected catalog and keep readiness below authority."""
    from polisyos.core.artifacts import (
        ArtifactRef,
        ensure_ir_artifact_store,
        input_ref_from_artifact_ref,
        validate_core_model_json_artifact,
    )
    from polisyos.core.contracts.execution_plan import (
        ExecutionPlan,
        MethodCatalogSnapshot,
        MethodDagNode,
        PreflightReport,
    )
    from polisyos.foundry.methods import get_registry
    from polisyos.ir.governance.policy_spec import PolicySpec
    from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
    from polisyos.ir.model_layer.model_spec import ModelSpec
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact
    from polisyos.scientist.nodes.builtins.planning.ready_to_run import ReadyToRunNode
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF,
        ARTIFACT_PREFLIGHT_REPORT_REF,
        INPUT_TRINITY_BUNDLE_REF,
    )

    catalog_outcome = BuildMethodCatalogSnapshotNode().execute(execution_context, minimal_state)
    assert catalog_outcome.status == "ok", catalog_outcome.error
    catalog_ref = catalog_outcome.state.artifacts_index[ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF]
    catalog = validate_core_model_json_artifact(
        MethodCatalogSnapshot, execution_context.store, catalog_ref
    )
    signature = next(
        item
        for item in get_registry().list_all()
        if item.fqn == "causal.diagnostics.policy_overlap@1.0.0"
    )
    assert signature.fqn in {item.fqn for item in catalog.entries}
    candidate = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(execution_context.store),
        TrinityBundle(
            problem_frame=ProblemFrame(
                problem_id="typed_plan_candidate_problem",
                domain=ProblemDomain.CUSTOM,
            ),
            policy_spec=PolicySpec(
                policy_id="typed_plan_candidate_policy",
                interventions=[],
            ),
            model_spec=ModelSpec(
                model_id="typed_plan_candidate_model",
                data_snapshot_ref="sha256:" + "b" * 64,
            ),
        ),
    )
    candidate_ref = ArtifactRef.model_validate(candidate.model_dump(mode="python"))

    plan = ExecutionPlan(
        schema_version="1.3",
        plan_id="typed_candidate_plan",
        run_id=minimal_state.run_id,
        method_dag=[
            MethodDagNode(
                node_id="diagnostic",
                method_fqn=signature.fqn,
                method_version=signature.version,
                backend=signature.execution_backend.value,
                reads_slots=sorted(signature.input_slot_names),
                writes_slots=sorted(signature.output_slot_names),
            )
        ],
    )

    def build_and_preflight(proposed_plan):
        state = catalog_outcome.state.model_copy(deep=True)
        state.params["execution_plan"] = proposed_plan
        state.inputs[INPUT_TRINITY_BUNDLE_REF] = candidate_ref
        built = BuildExecutionPlanNode().execute(execution_context, state)
        assert built.status == "ok", built.error
        checked = RunPreflightNode().execute(execution_context, built.state)
        assert checked.state.preflight_report_ref is not None
        report = validate_core_model_json_artifact(
            PreflightReport,
            execution_context.store,
            checked.state.preflight_report_ref,
        )
        return checked, report

    accepted, accepted_report = build_and_preflight(plan)
    assert accepted.status == "ok", accepted.error
    assert accepted_report.ready_to_run is True
    assert accepted_report.plan_ref == accepted.state.execution_plan_ref
    assert accepted_report.catalog_snapshot_ref == catalog_ref
    assert "authority_status" not in PreflightReport.model_fields
    accepted_manifest = execution_context.store.get_manifest(
        accepted.state.artifacts_index[ARTIFACT_PREFLIGHT_REPORT_REF]
    )
    expected_inputs = {
        "execution_plan": input_ref_from_artifact_ref(
            accepted.state.execution_plan_ref, role="execution_plan"
        ),
        "method_catalog_snapshot": input_ref_from_artifact_ref(
            catalog_ref, role="method_catalog_snapshot"
        ),
        "policy_candidate": input_ref_from_artifact_ref(candidate_ref, role="policy_candidate"),
    }
    if accepted_report.registry_bundle_ref is not None:
        expected_inputs["registry_bundle"] = input_ref_from_artifact_ref(
            accepted_report.registry_bundle_ref, role="registry_bundle"
        )
    assert {item.role: item for item in accepted_manifest.inputs} == expected_inputs
    assert ReadyToRunNode().execute(execution_context, accepted.state).status == "ok"

    changed_node = plan.method_dag[0].model_copy(update={"method_version": "99.0.0"})
    rejected, rejected_report = build_and_preflight(
        plan.model_copy(
            update={"plan_id": "typed_candidate_plan_stale", "method_dag": [changed_node]}
        )
    )
    assert rejected.status == "fail"
    assert rejected_report.ready_to_run is False
    assert any(
        row.code == "method_catalog.method_version_mismatch" for row in rejected_report.diagnostics
    )
    assert ReadyToRunNode().execute(execution_context, rejected.state).status == "fail"


def _persist_graph_hypothesis_context(
    store,
    *,
    task_id: str,
    run_id: str,
    treatment: str,
    include_nonidentified_candidate: bool = False,
):
    """Persist an exact query profile with one or two linked graph candidates."""
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref
    from polisyos.ir.analytics.causal_graph import (
        CausalEdge,
        CausalGraphModel,
        EdgeMark,
        GraphProjectionStatus,
        GraphType,
        graph_projection_disposition,
    )
    from polisyos.ir.analytics.causal_queries import CausalQuery, QueryType
    from polisyos.scientist.methods.discovery.output import (
        DiscoveryTaskProfile,
        GraphHypothesisSet,
        persist_discovery_task_profile,
        persist_graph_hypothesis_set,
    )
    from polisyos.scientist.methods.discovery.schema import (
        DiscoveryAlgorithmFamily,
        DiscoveryMethod,
        GraphHypothesis,
        persist_graph_hypothesis,
    )

    task_profile_ref = persist_discovery_task_profile(
        store,
        DiscoveryTaskProfile(
            task_id=task_id,
            run_id=run_id,
            variable_names=[treatment, "Y"],
            causal_query=CausalQuery(
                query_type=QueryType.INTERVENTIONAL,
                treatment_variable=treatment,
                treatment_value=1.0,
                outcome_variable="Y",
            ),
        ),
    )
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=[treatment, "Y"],
        edges=[CausalEdge(src=treatment, dst="Y", combined_confidence=0.8)],
        discovery_method="test_discovery",
    )
    candidate_graphs = [(f"hypothesis-{task_id}", graph)]
    if include_nonidentified_candidate:
        candidate_graphs.append(
            (
                f"hypothesis-{task_id}-confounded",
                CausalGraphModel(
                    graph_type=GraphType.ADMG,
                    nodes=[treatment, "Y"],
                    edges=[
                        CausalEdge(src=treatment, dst="Y", combined_confidence=0.8),
                        CausalEdge(
                            src=treatment,
                            dst="Y",
                            mark_src=EdgeMark.ARROW,
                            mark_dst=EdgeMark.ARROW,
                        ),
                    ],
                    discovery_method="test_confounded_discovery",
                ),
            )
        )
    hypothesis_refs = []
    for hypothesis_id, candidate_graph in candidate_graphs:
        hypothesis_refs.append(
            persist_graph_hypothesis(
                store,
                GraphHypothesis(
                    hypothesis_id=hypothesis_id,
                    algorithm_family=DiscoveryAlgorithmFamily.SCORE_BASED,
                    method=DiscoveryMethod.GES,
                    graph=candidate_graph,
                    projection_disposition=graph_projection_disposition(
                        candidate_graph,
                        (candidate_graph if candidate_graph.graph_type is GraphType.DAG else None),
                        status=(
                            GraphProjectionStatus.IDENTITY
                            if candidate_graph.graph_type is GraphType.DAG
                            else GraphProjectionStatus.UNAVAILABLE
                        ),
                        reason_code=(
                            None
                            if candidate_graph.graph_type is GraphType.DAG
                            else "test_candidate_has_no_admitted_dag_projection"
                        ),
                    ),
                ),
            )
        )
    hypothesis_set_ref = persist_graph_hypothesis_set(
        store,
        GraphHypothesisSet(
            graph_hypothesis_refs=hypothesis_refs,
            ranking_order=[hypothesis_id for hypothesis_id, _ in candidate_graphs],
            family_coverage={DiscoveryAlgorithmFamily.SCORE_BASED.value: len(hypothesis_refs)},
            metadata={
                "run_id": run_id,
                "task_id": task_id,
                "n_hypotheses": len(hypothesis_refs),
            },
        ),
        inputs=[input_ref_from_artifact_ref(task_profile_ref, role="discovery_task_profile")],
    )
    return task_profile_ref, hypothesis_set_ref


def _persist_graph_bound_plan(
    execution_context,
    state,
    *,
    task_profile_ref,
    hypothesis_set_ref,
    causal_query_override=None,
):
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref
    from polisyos.core.contracts.execution_plan import ExecutionPlan
    from polisyos.scientist.methods.discovery.output import load_discovery_task_profile
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_EXECUTION_PLAN_REF,
        INPUT_EXECUTION_PLAN_REF,
    )
    from polisyos.scientist.orchestration.llm.cycle import persist_execution_plan

    task_profile = load_discovery_task_profile(execution_context.store, task_profile_ref)
    plan = ExecutionPlan(
        plan_id="graph-hypothesis-preflight-plan",
        run_id=state.run_id,
        schema_version="1.5",
        discovery_task_profile_ref=task_profile_ref,
        causal_query=causal_query_override or task_profile.causal_query,
        graph_hypothesis_set_ref=hypothesis_set_ref,
    )
    plan_ref = persist_execution_plan(
        execution_context.store,
        plan,
        inputs=[
            input_ref_from_artifact_ref(task_profile_ref, role="discovery_task_profile"),
            input_ref_from_artifact_ref(hypothesis_set_ref, role="graph_hypothesis_set"),
        ],
    )
    bound_state = state.model_copy(deep=True)
    bound_state.artifacts_index[ARTIFACT_EXECUTION_PLAN_REF] = plan_ref
    bound_state.inputs[INPUT_EXECUTION_PLAN_REF] = plan_ref
    return bound_state, plan_ref


def test_preflight_preserves_exact_graph_set_and_reports_candidate_scoped_identification(
    execution_context,
    minimal_state,
):
    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref
    from polisyos.core.contracts.execution_plan import PreflightReport
    from polisyos.scientist.nodes.builtins.state_keys import ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF

    state = _prepare_state(execution_context, minimal_state)
    task_profile_ref, hypothesis_set_ref = _persist_graph_hypothesis_context(
        execution_context.store,
        task_id="preflight-task-a",
        run_id=state.run_id,
        treatment="T",
    )
    state, plan_ref = _persist_graph_bound_plan(
        execution_context,
        state,
        task_profile_ref=task_profile_ref,
        hypothesis_set_ref=hypothesis_set_ref,
    )

    outcome = RunPreflightNode().execute(execution_context, state)

    assert outcome.status == "ok", outcome.error
    report_ref = outcome.state.preflight_report_ref
    assert report_ref is not None
    report = validate_core_model_json_artifact(PreflightReport, execution_context.store, report_ref)
    assert report.schema_version == "1.4"
    assert report.plan_ref == plan_ref
    assert report.discovery_task_profile_ref == task_profile_ref
    assert report.graph_hypothesis_set_ref == hypothesis_set_ref
    assert report.graph_identification_status == "all_retained_candidates_identified"
    assert report.graph_identification_scope == "retained_candidate_hypotheses_only"
    assert len(report.graph_identification_outcomes) == 1
    assert report.graph_identification_outcomes[0].identification_status == "identified"
    assert any(
        diagnostic.code == "execution_plan.graph_identification_candidate_scope"
        and diagnostic.severity == "warning"
        for diagnostic in report.diagnostics
    )
    report_manifest = execution_context.store.get_manifest(report_ref)
    registry_ref = report.registry_bundle_ref
    assert registry_ref is not None
    expected_inputs = {
        "execution_plan": input_ref_from_artifact_ref(plan_ref, role="execution_plan"),
        "method_catalog_snapshot": input_ref_from_artifact_ref(
            outcome.state.artifacts_index[ARTIFACT_METHOD_CATALOG_SNAPSHOT_REF],
            role="method_catalog_snapshot",
        ),
        "discovery_task_profile": input_ref_from_artifact_ref(
            task_profile_ref,
            role="discovery_task_profile",
        ),
        "graph_hypothesis_set": input_ref_from_artifact_ref(
            hypothesis_set_ref,
            role="graph_hypothesis_set",
        ),
        "graph_hypothesis": input_ref_from_artifact_ref(
            report.graph_identification_outcomes[0].graph_hypothesis_ref,
            role="graph_hypothesis",
        ),
        "registry_bundle": input_ref_from_artifact_ref(
            registry_ref,
            role="registry_bundle",
        ),
    }
    assert {item.role: item for item in report_manifest.inputs} == expected_inputs


def test_preflight_blocks_a_mixed_identification_result_across_retained_candidates(
    execution_context,
    minimal_state,
):
    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref
    from polisyos.core.contracts.execution_plan import PreflightReport
    from polisyos.core.contracts.runtime import PreflightDiagnosticView
    from polisyos.scientist.methods.discovery.output import load_graph_hypothesis_set

    state = _prepare_state(execution_context, minimal_state)
    task_profile_ref, hypothesis_set_ref = _persist_graph_hypothesis_context(
        execution_context.store,
        task_id="preflight-mixed-graphs",
        run_id=state.run_id,
        treatment="T",
        include_nonidentified_candidate=True,
    )
    state, _ = _persist_graph_bound_plan(
        execution_context,
        state,
        task_profile_ref=task_profile_ref,
        hypothesis_set_ref=hypothesis_set_ref,
    )

    outcome = RunPreflightNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "node.invalid_state"
    report_ref = outcome.state.preflight_report_ref
    assert report_ref is not None
    report = validate_core_model_json_artifact(PreflightReport, execution_context.store, report_ref)
    assert report.ready_to_run is False
    assert report.graph_identification_status == "partially_identified_candidate_set"
    assert report.graph_identification_scope == "retained_candidate_hypotheses_only"
    assert len(report.graph_identification_outcomes) == 2
    hypothesis_set = load_graph_hypothesis_set(execution_context.store, hypothesis_set_ref)
    assert [item.graph_hypothesis_ref for item in report.graph_identification_outcomes] == (
        hypothesis_set.graph_hypothesis_refs
    )
    report_manifest = execution_context.store.get_manifest(report_ref)
    graph_inputs = [item for item in report_manifest.inputs if item.role == "graph_hypothesis"]
    assert graph_inputs == [
        input_ref_from_artifact_ref(item.graph_hypothesis_ref, role="graph_hypothesis")
        for item in report.graph_identification_outcomes
    ]
    statuses = {item.identification_status for item in report.graph_identification_outcomes}
    assert "identified" in statuses
    assert any(status != "identified" for status in statuses)
    scope_diagnostic = next(
        item
        for item in report.diagnostics
        if item.code == "execution_plan.graph_identification_candidate_scope"
    )
    assert scope_diagnostic.data["candidate_count"] == 2
    assert len(scope_diagnostic.data["candidate_outcomes"]) == 2
    consumer_diagnostic = PreflightDiagnosticView.model_validate(
        scope_diagnostic.model_dump(mode="json")
    )
    assert len(consumer_diagnostic.data["candidate_outcomes"]) == 2
    limited_diagnostic = next(
        item
        for item in report.diagnostics
        if item.code == "execution_plan.graph_candidate_identification_limited"
    )
    assert limited_diagnostic.severity == "error"
    assert len(limited_diagnostic.data["limited_candidate_ids"]) == 1


def test_preflight_refuses_graph_set_bound_to_another_query_profile(
    execution_context,
    minimal_state,
):
    state = _prepare_state(execution_context, minimal_state)
    task_profile_ref, hypothesis_set_ref = _persist_graph_hypothesis_context(
        execution_context.store,
        task_id="preflight-task-source",
        run_id=state.run_id,
        treatment="T",
    )
    wrong_task_profile_ref, _ = _persist_graph_hypothesis_context(
        execution_context.store,
        task_id="preflight-task-other",
        run_id=state.run_id,
        treatment="X",
    )
    state, _ = _persist_graph_bound_plan(
        execution_context,
        state,
        task_profile_ref=wrong_task_profile_ref,
        hypothesis_set_ref=hypothesis_set_ref,
    )

    outcome = RunPreflightNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "node.invalid_state"
    assert "preflight_graph_hypothesis_set_task_profile_mismatch" in outcome.error.message
    assert task_profile_ref != wrong_task_profile_ref


def test_preflight_refuses_a_plan_query_that_differs_from_its_discovery_profile(
    execution_context,
    minimal_state,
):
    from polisyos.ir.analytics.causal_queries import CausalQuery, QueryType

    state = _prepare_state(execution_context, minimal_state)
    task_profile_ref, hypothesis_set_ref = _persist_graph_hypothesis_context(
        execution_context.store,
        task_id="preflight-query-task",
        run_id=state.run_id,
        treatment="T",
    )
    state, _ = _persist_graph_bound_plan(
        execution_context,
        state,
        task_profile_ref=task_profile_ref,
        hypothesis_set_ref=hypothesis_set_ref,
        causal_query_override=CausalQuery(
            query_type=QueryType.INTERVENTIONAL,
            treatment_variable="X",
            treatment_value=1.0,
            outcome_variable="Y",
        ),
    )

    outcome = RunPreflightNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "node.invalid_state"
    assert "preflight_graph_hypothesis_query_mismatch" in outcome.error.message


def test_preflight_refuses_wrong_resource_kind_with_matching_ref_and_schema(execution_context):
    from polisyos.core.artifacts import PutOptions, artifact_ref_for_manifest
    from polisyos.core.artifacts.manifest import SchemaInfo, input_ref_from_artifact_ref
    from polisyos.core.contracts.scientist import GraphHypothesisSetRef
    from polisyos.ir.model_layer.canon import CanonSpec
    from polisyos.scientist.methods.discovery.output import (
        GRAPH_HYPOTHESIS_SET_SCHEMA_NAME,
        load_discovery_task_profile,
        load_graph_hypothesis_set,
    )
    from polisyos.scientist.nodes.builtins.planning.run_preflight import (
        _resolve_preflight_graph_hypothesis_binding,
    )

    store = execution_context.store
    task_profile_ref, hypothesis_set_ref = _persist_graph_hypothesis_context(
        store,
        task_id="preflight-wrong-resource-kind",
        run_id="preflight-wrong-resource-kind-run",
        treatment="T",
    )
    hypothesis_set = load_graph_hypothesis_set(store, hypothesis_set_ref)
    wrong_resource_ref = store.put_json(
        hypothesis_set,
        PutOptions(
            kind="scientist.other_resource",
            media_type="application/json",
            schema=SchemaInfo(name=GRAPH_HYPOTHESIS_SET_SCHEMA_NAME, version="1.0"),
            inputs=[input_ref_from_artifact_ref(task_profile_ref, role="discovery_task_profile")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    wrong_manifest = store.get_manifest(wrong_resource_ref)
    wrong_hypothesis_set_ref = GraphHypothesisSetRef.model_validate(
        artifact_ref_for_manifest(wrong_manifest).model_dump(mode="python")
    )
    assert wrong_hypothesis_set_ref.kind == wrong_manifest.kind == "scientist.other_resource"
    assert wrong_hypothesis_set_ref.media_type == wrong_manifest.media_type == "application/json"
    assert wrong_manifest.artifact_schema == SchemaInfo(
        name=GRAPH_HYPOTHESIS_SET_SCHEMA_NAME,
        version="1.0",
    )
    assert store.get_manifest(wrong_hypothesis_set_ref) == wrong_manifest

    task_profile = load_discovery_task_profile(store, task_profile_ref)
    with pytest.raises(ValueError, match="preflight_graph_hypothesis_set_type_mismatch"):
        _resolve_preflight_graph_hypothesis_binding(
            store,
            plan_run_id=task_profile.run_id,
            plan_query=task_profile.causal_query,
            task_profile_ref=task_profile_ref,
            hypothesis_set_ref=wrong_hypothesis_set_ref,
        )
