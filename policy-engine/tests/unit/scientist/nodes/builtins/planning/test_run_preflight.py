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


def test_catalog_constrained_plan_reaches_preflight_audit_with_exact_sources(
    execution_context,
    minimal_state,
):
    from polisyos.core.artifacts import (
        ArtifactRef,
        ensure_ir_artifact_store,
        validate_core_model_json_artifact,
    )
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref
    from polisyos.core.contracts.execution_plan import (
        MethodCatalogSnapshot,
        PreflightReport,
    )
    from polisyos.ir.analytics.estimand import (
        DistributionDomain,
        DistributionRef,
        EstimandAST,
        ProductNode,
        SumNode,
    )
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
    proposal = build_causal_execution_plan(
        run_id=minimal_state.run_id,
        estimand_ast=estimand,
        data_needs=[],
        n_obs=40,
        use_cross_fitting=False,
    )
    assert proposal.schema_version == "1.4"
    assert proposal.method_dag
    assert all(node.method_fqn.endswith(f"@{node.method_version}") for node in proposal.method_dag)
    assert all(node.execution_strategy is not None for node in proposal.method_dag)
    assert {node.method_fqn for node in proposal.method_dag} <= {
        entry.fqn for entry in catalog.entries
    }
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
    assert catalog_ref.manifest_profile_sha256 is not None
    assert report.plan_ref == plan_ref
    assert report.catalog_snapshot_ref == catalog_ref
    assert not any(
        diagnostic.code == "method_catalog.method_missing" for diagnostic in report.diagnostics
    )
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
