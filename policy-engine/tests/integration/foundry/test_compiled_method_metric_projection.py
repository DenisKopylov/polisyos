from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
from structlog.testing import capture_logs


def _put_selected(store, payload, *, kind, schema_name, schema_version, inputs=None):
    from polisyos.core.artifacts.manifest import SchemaInfo
    from polisyos.core.artifacts.store import PutOptions
    from polisyos.core.canon import CanonSpec

    return store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=schema_name, version=schema_version),
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


@pytest.mark.parametrize("scenario_delta", [2.0, 6.0], ids=["dataset-v1", "dataset-v2"])
def test_selected_plan_is_compiled_dispatched_and_projected(tmp_path, monkeypatch, scenario_delta):
    from polisyos.common.async_tools import run_coro_sync
    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.core.artifacts.async_store import ensure_async_artifact_store
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.contracts.execution_plan import ExecutionPlan, MethodDagNode
    from polisyos.core.contracts.foundry import (
        ExecuteRequest,
        FoundryExecConfig,
        MethodExecutionBundle,
        MethodMetricBindingRequest,
        MethodMetricBindingSet,
        MethodOutputPayload,
        ProgramGraph,
    )
    from polisyos.core.registry import build_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.foundry.data_plane import build_input_bindings
    from polisyos.foundry.execute.api import execute as execute_foundry
    from polisyos.foundry.methods.catalog.policy.evaluation import ExAnteSimulationEstimator
    from polisyos.foundry.methods.registry import MethodRegistry
    from polisyos.ir.governance.policy_spec import PolicySpec
    from polisyos.ir.governance.problem_frame import ObjectiveSpec, ProblemDomain, ProblemFrame
    from polisyos.ir.kernel import (
        DEFAULT_CONSTRAINT_REGISTRY,
        DEFAULT_MECHANISM_REGISTRY,
        DEFAULT_MERGE_RULE_REGISTRY,
        DEFAULT_METRIC_REGISTRY,
        DEFAULT_SELECTOR_FIELD_REGISTRY,
        DEFAULT_SLOT_REGISTRY,
        DEFAULT_UNITS_REGISTRY,
    )
    from polisyos.ir.kernel.method_metrics import (
        METHOD_METRIC_EX_ANTE_MEAN_CHANGE_LAW_ID,
        MethodMetricInputRole,
        MethodMetricSemanticContract,
    )
    from polisyos.ir.kernel.metrics import MetricRegistry, MetricSpec
    from polisyos.ir.kernel.slots import SlotKind, SlotRegistry, SlotScope, SlotSpec, SlotValueType
    from polisyos.ir.kernel.units import GenericUnit
    from polisyos.ir.model_layer.model_spec import ModelSpec
    from polisyos.ir.model_layer.types import OptimizationDirection
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.scientist.nodes.builtins.compile.compile_foundry import CompileFoundryNode
    from polisyos.scientist.nodes.builtins.planning.build_execution_plan import (
        BuildExecutionPlanNode,
    )
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_EXEC_PLAN_REF,
        ARTIFACT_METHOD_METRIC_BINDING_SET_REF,
        ARTIFACT_PROGRAM_GRAPH_REF,
        INPUT_REGISTRY_BUNDLE_REF,
        INPUT_TRINITY_BUNDLE_REF,
    )
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.policy_design.schema import (
        PolicyCandidateSchema,
        TargetPopulationSpec,
        persist_policy_candidate_schema,
    )

    store = FileSystemCAS(tmp_path / "cas")
    MethodRegistry.get_instance().register(ExAnteSimulationEstimator, override=True)
    signature = ExAnteSimulationEstimator.signature
    semantics = MethodMetricSemanticContract(
        quantity_kind="value",
        quantity_role="scenario_delta",
        population_id="captured_model_input_rows",
        axes=("n_agents",),
        denominator_id="n_agents",
        time_role="pre_dispatch_state",
        producer_contract_id=METHOD_METRIC_EX_ANTE_MEAN_CHANGE_LAW_ID,
        input_roles=(
            MethodMetricInputRole(role_id="baseline", method_input_slot_id="baseline"),
            MethodMetricInputRole(role_id="scenario", method_input_slot_id="scenario"),
        ),
        output_value_path=("mean_change",),
    )
    metric_id = "metric_ex_ante_mean_change"
    objective_id = "objective_ex_ante_mean_change"
    metric_registry = MetricRegistry(
        schema_version="1.1",
        metrics={
            **DEFAULT_METRIC_REGISTRY.metrics,
            metric_id: MetricSpec(
                metric_id=metric_id,
                unit_id="value",
                description="Candidate-only model-input mean scenario delta",
                method_semantics=semantics,
            ),
        },
    )
    value_unit = GenericUnit(label="value")
    units_registry = DEFAULT_UNITS_REGISTRY.model_copy(
        update={"units": {**DEFAULT_UNITS_REGISTRY.units, "value": value_unit}},
    )
    slots = dict(DEFAULT_SLOT_REGISTRY.slots)
    slots["baseline"] = slots["agents.income"].model_copy(
        update={"slot_id": "baseline", "state_path": "agents.income"},
    )
    slots["scenario"] = SlotSpec(
        slot_id="scenario",
        scope=SlotScope.PER_AGENT,
        value_type=SlotValueType.DECIMAL,
        unit=DEFAULT_SLOT_REGISTRY.slots["agents.income"].unit,
        kind=SlotKind.STOCK,
        merge_rule=DEFAULT_SLOT_REGISTRY.slots["agents.income"].merge_rule,
        state_path="agents.savings",
        description="Scenario income values supplied for selected method input.",
        reset_rule="carry",
    )
    registry = build_registry_bundle(
        store,
        slot_registry=SlotRegistry(slots=slots),
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=DEFAULT_MECHANISM_REGISTRY,
        constraint_registry=DEFAULT_CONSTRAINT_REGISTRY,
        selector_field_registry=DEFAULT_SELECTOR_FIELD_REGISTRY,
        metric_registry=metric_registry,
        units_registry=units_registry,
        return_selected_profile=True,
    )

    baseline = np.asarray([10.0, 20.0], dtype=np.float64)
    scenario = np.asarray([10.0 + scenario_delta, 20.0], dtype=np.float64)
    expected_mean_change = scenario_delta / 2
    source_payload_ref = _put_selected(
        store,
        {"baseline": baseline.tolist(), "scenario": scenario.tolist()},
        kind="test.method_metric_observational_input",
        schema_name="polisyos.tests.MethodMetricObservationalInput",
        schema_version="1.0",
    )
    from polisyos.fabric.data_plane.orchestrator import _build_snapshot_from_evidence_async
    from polisyos.fabric.evidence.evidence import build_evidence_bundle, persist_evidence_bundle

    evidence_ref = persist_evidence_bundle(
        store,
        build_evidence_bundle(
            sources=[source_payload_ref],
            notes=["Network-free selected inputs for compiled method integration."],
        ),
        return_selected_profile=True,
    )
    data_snapshot_ref = run_coro_sync(
        _build_snapshot_from_evidence_async(
            store=ensure_async_artifact_store(store),
            evidence_ref=evidence_ref,
            datasets_fetched=1,
            source="ad01_compiled_method_test",
        )
    )
    assert data_snapshot_ref is not None
    input_bindings = build_input_bindings(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry.bundle_ref,
        return_selected_profile=True,
    )

    problem_frame = ProblemFrame(
        problem_id="ad01_method_metric_problem",
        domain=ProblemDomain.SOCIAL,
        objectives=[
            ObjectiveSpec(
                objective_id=objective_id,
                metric_id=metric_id,
                direction=OptimizationDirection.MAXIMIZE,
            )
        ],
    )
    trinity = TrinityBundle(
        problem_frame=problem_frame,
        policy_spec=PolicySpec(policy_id="ad01_method_metric_policy", interventions=[]),
        model_spec=ModelSpec(
            model_id="ad01_method_metric_model",
            data_snapshot_ref=str(data_snapshot_ref.artifact_id),
            registry_bundle_ref=str(registry.bundle_ref.artifact_id),
        ),
    )
    candidate_ref = persist_policy_candidate_schema(
        store,
        PolicyCandidateSchema(
            candidate_id="ad01_method_metric_candidate",
            trinity_bundle=trinity,
            target_population=TargetPopulationSpec(
                population_id="captured_model_input_rows",
                description="Rows provided to the Ex-Ante method fixture.",
            ),
        ),
        inputs=[
            input_ref_from_artifact_ref(data_snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(registry.bundle_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    trinity_ref = _put_selected(
        store,
        trinity,
        kind=TrinityBundle.ARTIFACT_KIND,
        schema_name=TrinityBundle.ARTIFACT_SCHEMA_NAME,
        schema_version=TrinityBundle.ARTIFACT_SCHEMA_VERSION,
        inputs=[input_ref_from_artifact_ref(candidate_ref, role="policy_candidate")],
    )

    run_id = "run-ad01-compiled-method"
    run = RunContext.start(
        store=store,
        registry_bundle=registry.bundle_ref,
        run_id=run_id,
        run_dir=tmp_path / "run",
    )

    class _FoundryPort:
        def compile(self, artifact_store, request):
            from polisyos.foundry.compile.api import compile

            return compile(artifact_store, request)

    context = ExecutionContext(
        store=store,
        run=run,
        logger=logging.getLogger("tests.ad01_compiled_method"),
        foundry=_FoundryPort(),
    )
    method_node = MethodDagNode(
        node_id="ex_ante_node",
        method_fqn=signature.fqn,
        method_version=signature.version,
        backend=signature.execution_backend.value,
        params={"poverty_line": None},
        reads_slots=["baseline", "scenario"],
        writes_slots=["result"],
    )
    selected_plan = ExecutionPlan(
        plan_id="ad01-selected-plan",
        run_id=run_id,
        method_dag=[method_node],
    )
    initial_state = ExperimentState(
        run_id=run_id,
        inputs={
            INPUT_TRINITY_BUNDLE_REF: trinity_ref,
            INPUT_REGISTRY_BUNDLE_REF: registry.bundle_ref,
        },
        params={"execution_plan": selected_plan.model_dump(mode="json")},
    )
    built = BuildExecutionPlanNode().execute(context, initial_state)
    assert built.status == "ok", built.error
    plan_ref = built.state.execution_plan_ref
    assert plan_ref is not None and plan_ref.manifest_profile_sha256 is not None
    candidate_edges = [
        edge for edge in store.get_manifest(plan_ref).inputs if edge.role == "policy_candidate"
    ]
    assert len(candidate_edges) == 1
    assert candidate_edges[0].artifact_id == trinity_ref.artifact_id
    assert candidate_edges[0].manifest_profile_sha256 == trinity_ref.manifest_profile_sha256

    class _CompileSpy:
        def __init__(self):
            self.calls = 0
            self.requests = []

        def compile(self, artifact_store, request):
            self.calls += 1
            self.requests.append(request)
            return _FoundryPort().compile(artifact_store, request)

    compile_spy = _CompileSpy()
    no_binding_context = ExecutionContext(
        store=store,
        run=run,
        logger=logging.getLogger("tests.ad01_selected_plan_without_bindings"),
        foundry=compile_spy,
    )
    unseen_signature = replace(
        signature,
        name="unseen_capture_probe",
        namespace="tests.capture_only",
        version="1.0.0",
        family="tests.capture_only",
        variant="unseen_capture_probe",
    )
    unseen_method = type(
        "_UnseenCaptureOnlyMethod",
        (ExAnteSimulationEstimator,),
        {"signature": unseen_signature},
    )
    MethodRegistry.get_instance().register(unseen_method, override=True)
    capture_only_method_node = method_node.model_copy(
        update={
            "method_fqn": unseen_signature.fqn,
            "method_version": unseen_signature.version,
        }
    )
    capture_only_plan = selected_plan.model_copy(
        update={"plan_id": "ad01-capture-only-plan", "method_dag": [capture_only_method_node]}
    )
    capture_only_initial_state = initial_state.model_copy(
        update={
            "params": {
                **initial_state.params,
                "execution_plan": capture_only_plan.model_dump(mode="json"),
            }
        }
    )
    capture_only_built = BuildExecutionPlanNode().execute(context, capture_only_initial_state)
    assert capture_only_built.status == "ok", capture_only_built.error
    capture_only_plan_ref = capture_only_built.state.execution_plan_ref
    assert capture_only_plan_ref is not None
    capture_only_outcome = CompileFoundryNode().execute(
        no_binding_context,
        capture_only_built.state,
    )
    assert capture_only_outcome.status == "ok", capture_only_outcome.error
    assert compile_spy.calls == 1
    capture_request = compile_spy.requests[0]
    assert capture_request.schema_version == "1.2"
    assert capture_request.method_execution_plan_ref == capture_only_plan_ref
    assert capture_request.method_metric_bindings == []
    missing_profile_ref = capture_only_plan_ref.model_copy(update={"manifest_profile_sha256": None})
    missing_profile_state = capture_only_built.state.model_copy(
        update={"execution_plan_ref": missing_profile_ref}
    )
    missing_profile_outcome = CompileFoundryNode().execute(
        no_binding_context,
        missing_profile_state,
    )
    assert missing_profile_outcome.status == "fail"
    assert missing_profile_outcome.error is not None
    assert missing_profile_outcome.error.code == "node.invalid_state"
    assert compile_spy.calls == 1
    with pytest.raises(ValueError):
        CompileFoundryNode().bind({"method_metric_bindings": [{"objective_id": objective_id}]})

    capture_graph_ref = capture_only_outcome.state.artifacts_index[ARTIFACT_PROGRAM_GRAPH_REF]
    capture_exec_plan_ref = capture_only_outcome.state.artifacts_index[ARTIFACT_EXEC_PLAN_REF]
    capture_binding_ref = capture_only_outcome.state.artifacts_index[
        ARTIFACT_METHOD_METRIC_BINDING_SET_REF
    ]
    capture_graph = validate_core_model_json_artifact(ProgramGraph, store, capture_graph_ref)
    capture_method = next(node for node in capture_graph.nodes if node.node_id == "ex_ante_node")
    assert capture_method.method_fqn == unseen_signature.fqn
    capture_binding_set = validate_core_model_json_artifact(
        MethodMetricBindingSet,
        store,
        capture_binding_ref,
    )
    assert capture_binding_set.bindings == []
    assert capture_binding_set.program_graph_ref == capture_graph_ref
    binding_edges = {edge.role: edge for edge in store.get_manifest(capture_binding_ref).inputs}
    expected_binding_refs = {
        "program_graph": capture_graph_ref,
        "policy": trinity_ref,
        "registry_bundle": registry.bundle_ref,
        "metric_registry": registry.metric_registry,
        "units_registry": registry.units_registry,
    }
    assert set(binding_edges) == set(expected_binding_refs)
    for role, ref in expected_binding_refs.items():
        assert binding_edges[role].artifact_id == ref.artifact_id
        assert binding_edges[role].manifest_profile_sha256 == ref.manifest_profile_sha256
    exec_binding_edges = [
        edge
        for edge in store.get_manifest(capture_exec_plan_ref).inputs
        if edge.role == "method_metric_bindings"
    ]
    assert len(exec_binding_edges) == 1
    assert exec_binding_edges[0].artifact_id == capture_binding_ref.artifact_id
    assert (
        exec_binding_edges[0].manifest_profile_sha256 == capture_binding_ref.manifest_profile_sha256
    )
    source_plan_edges = [
        edge
        for edge in store.get_manifest(capture_graph_ref).inputs
        if edge.role == "execution_plan_source"
    ]
    assert len(source_plan_edges) == 1
    assert source_plan_edges[0].artifact_id == capture_only_plan_ref.artifact_id
    assert (
        source_plan_edges[0].manifest_profile_sha256
        == capture_only_plan_ref.manifest_profile_sha256
    )

    capture_execute_result = execute_foundry(
        store,
        ExecuteRequest(
            exec_plan_ref=capture_exec_plan_ref,
            input_bindings_ref=input_bindings.input_bindings_ref,
            registry_bundle_ref=registry.bundle_ref,
            exec_config=FoundryExecConfig(seed=41, mode="dev", capture_env=True),
            return_selected_profile=True,
        ),
    )
    assert capture_execute_result.ok is True, capture_execute_result.notes
    assert capture_execute_result.simulation_result_ref is not None
    assert capture_execute_result.method_execution_bundle_ref is not None
    capture_bundle = validate_core_model_json_artifact(
        MethodExecutionBundle,
        store,
        capture_execute_result.method_execution_bundle_ref,
    )
    capture_occurrence = next(
        item for item in capture_bundle.occurrences if item.node_id == "ex_ante_node"
    )
    assert capture_occurrence.method_fqn == unseen_signature.fqn
    assert capture_occurrence.dispatch is not None
    assert capture_occurrence.dispatch.outcome == "succeeded"
    assert capture_occurrence.output_slots == []
    assert capture_occurrence.returned_slots

    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
        _MethodMetricSourceTuple,
        prepare_method_metric_projection_admission,
    )

    capture_admission = prepare_method_metric_projection_admission(
        store,
        source_tuple=_MethodMetricSourceTuple(
            job_id="job-ad01-capture-only",
            run_id=run_id,
            attempt=1,
            method_result_ref=None,
            simulation_result_ref=capture_execute_result.simulation_result_ref,
            method_execution_bundle_ref=capture_execute_result.method_execution_bundle_ref,
            method_metric_binding_set_ref=capture_binding_ref,
        ),
    )
    assert capture_admission.status == "verification_missing"
    assert capture_admission.admission is None
    assert "method_metric_binding_set_has_no_bindings" in capture_admission.limitations

    from polisyos.foundry.compile import trinity_compiler

    original_build_program_graph = trinity_compiler.build_program_graph

    def _remove_compiled_method_node(*args, **kwargs):
        graph, params_refs = original_build_program_graph(*args, **kwargs)
        remaining_nodes = [node for node in graph.nodes if node.node_kind != "method"]
        remaining_ids = {node.node_id for node in remaining_nodes}
        return (
            graph.model_copy(
                update={
                    "nodes": remaining_nodes,
                    "edges": [
                        edge
                        for edge in graph.edges
                        if edge.src in remaining_ids and edge.dst in remaining_ids
                    ],
                    "entrypoints": [
                        node_id for node_id in graph.entrypoints if node_id in remaining_ids
                    ],
                }
            ),
            params_refs,
        )

    with monkeypatch.context() as compile_patch:
        compile_patch.setattr(trinity_compiler, "build_program_graph", _remove_compiled_method_node)
        property_removed = CompileFoundryNode().execute(
            no_binding_context, capture_only_built.state
        )
    assert property_removed.status == "ok", property_removed.error
    assert compile_spy.calls == 2
    assert compile_spy.requests[1].method_execution_plan_ref == capture_only_plan_ref
    assert compile_spy.requests[1].schema_version == "1.2"
    property_removed_graph_ref = property_removed.state.artifacts_index[ARTIFACT_PROGRAM_GRAPH_REF]
    property_removed_graph = validate_core_model_json_artifact(
        ProgramGraph, store, property_removed_graph_ref
    )
    assert all(node.node_kind != "method" for node in property_removed_graph.nodes)
    retained_plan_markers = [
        edge
        for edge in store.get_manifest(property_removed_graph_ref).inputs
        if edge.role == "execution_plan_source"
    ]
    assert len(retained_plan_markers) == 1
    assert retained_plan_markers[0].artifact_id == capture_only_plan_ref.artifact_id
    assert (
        retained_plan_markers[0].manifest_profile_sha256
        == capture_only_plan_ref.manifest_profile_sha256
    )
    assert ARTIFACT_METHOD_METRIC_BINDING_SET_REF not in property_removed.state.artifacts_index
    property_removed_exec_ref = property_removed.state.artifacts_index[ARTIFACT_EXEC_PLAN_REF]
    assert not any(
        edge.role == "method_metric_bindings"
        for edge in store.get_manifest(property_removed_exec_ref).inputs
    )
    property_removed_execute = execute_foundry(
        store,
        ExecuteRequest(
            exec_plan_ref=property_removed_exec_ref,
            input_bindings_ref=input_bindings.input_bindings_ref,
            registry_bundle_ref=registry.bundle_ref,
            exec_config=FoundryExecConfig(seed=41, mode="dev", capture_env=True),
            return_selected_profile=True,
        ),
    )
    assert property_removed_execute.ok is True, property_removed_execute.notes
    assert property_removed_execute.method_execution_bundle_ref is None
    assert all(
        item.role != "method_execution_bundle" for item in property_removed_execute.derived_refs
    )

    compile_node = CompileFoundryNode(
        method_metric_bindings=(
            MethodMetricBindingRequest(
                objective_id=objective_id,
                node_id="ex_ante_node",
                output_slot_id="result",
            ),
        )
    )
    compiled = compile_node.execute(context, built.state)
    assert compiled.status == "ok", compiled.error
    program_ref = compiled.state.artifacts_index[ARTIFACT_PROGRAM_GRAPH_REF]
    exec_plan_ref = compiled.state.artifacts_index[ARTIFACT_EXEC_PLAN_REF]
    binding_ref = compiled.state.artifacts_index[ARTIFACT_METHOD_METRIC_BINDING_SET_REF]
    graph = validate_core_model_json_artifact(ProgramGraph, store, program_ref)
    method = next(node for node in graph.nodes if node.node_id == "ex_ante_node")
    assert method.method_fqn == signature.fqn
    assert method.method_version == signature.version
    assert method.method_params == {"poverty_line": None}
    assert method.outputs == []
    source_plan_edges = [
        edge
        for edge in store.get_manifest(program_ref).inputs
        if edge.role == "execution_plan_source"
    ]
    assert len(source_plan_edges) == 1
    assert source_plan_edges[0].artifact_id == plan_ref.artifact_id
    assert source_plan_edges[0].manifest_profile_sha256 == plan_ref.manifest_profile_sha256

    with capture_logs() as source_events:
        execute_result = execute_foundry(
            store,
            ExecuteRequest(
                exec_plan_ref=exec_plan_ref,
                input_bindings_ref=input_bindings.input_bindings_ref,
                registry_bundle_ref=registry.bundle_ref,
                exec_config=FoundryExecConfig(seed=41, mode="dev", capture_env=True),
                return_selected_profile=True,
            ),
        )
    assert sum(event["event"] == "method_dispatch_start" for event in source_events) == 1
    assert execute_result.ok is True, execute_result.notes
    assert execute_result.simulation_result_ref is not None
    assert execute_result.method_execution_bundle_ref is not None
    bundle = validate_core_model_json_artifact(
        MethodExecutionBundle,
        store,
        execute_result.method_execution_bundle_ref,
    )
    occurrence = next(item for item in bundle.occurrences if item.node_id == "ex_ante_node")
    assert occurrence.dispatch is not None and occurrence.dispatch.outcome == "succeeded"
    output_slot = next(item for item in occurrence.output_slots if item.slot_id == "result")
    assert output_slot.output_ref is not None
    output = validate_core_model_json_artifact(MethodOutputPayload, store, output_slot.output_ref)
    assert output.value_path == ("mean_change",)
    assert output.value == pytest.approx(expected_mean_change)

    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
        _MethodMetricSourceTuple,
        prepare_method_metric_projection_admission,
        read_completed_admitted_method_metric_projection,
    )

    job_id = "job-ad01-compiled-method"
    source_tuple = _MethodMetricSourceTuple(
        job_id=job_id,
        run_id=run_id,
        attempt=1,
        method_result_ref=None,
        simulation_result_ref=execute_result.simulation_result_ref,
        method_execution_bundle_ref=execute_result.method_execution_bundle_ref,
        method_metric_binding_set_ref=binding_ref,
    )
    admission = prepare_method_metric_projection_admission(store, source_tuple=source_tuple)
    assert admission.status == "verified", admission.limitations
    assert admission.admission is not None
    assert admission.admission.source_candidate_ref == candidate_ref
    experiment_state_ref = _put_selected(
        store,
        {"schema_version": "1.0"},
        kind="scientist.experiment_state",
        schema_name="polisyos.scientist.experiment.ExperimentState",
        schema_version="1.0",
    )
    selection = SimpleNamespace(
        selection_kind="graph_method",
        job_id=job_id,
        run_id=run_id,
        attempt=1,
        method_result_ref=None,
        simulation_result_ref=execute_result.simulation_result_ref,
        method_execution_bundle_ref=execute_result.method_execution_bundle_ref,
        method_metric_binding_set_ref=binding_ref,
        source_candidate_ref=candidate_ref,
        source_experiment_state_ref=experiment_state_ref,
        metric_verification_status="verified",
        method_metric_projection=SimpleNamespace(
            vector_ref=admission.admission.vector_ref,
            verifier_revision=admission.admission.verifier_revision,
            verifier_implementation_sha256=admission.admission.verifier_implementation_sha256,
        ),
    )
    completed_source = SimpleNamespace(
        source_run_id=run_id,
        source_candidate_ref=candidate_ref,
        source_experiment_state_ref=experiment_state_ref,
        selection=selection,
    )

    class _CompletedSourceOwner:
        current = completed_source
        reads = 0

        def resolve_completed_method_metric_selection(
            self, *, source_run_id, candidate_ref, tenant_id, cell_id
        ):
            assert source_run_id == run_id
            assert candidate_ref == expected_candidate_ref
            assert (tenant_id, cell_id) == ("tenant-ad01", "cell-ad01")
            self.reads += 1
            return self.current

    expected_candidate_ref = candidate_ref
    completed_source_owner = _CompletedSourceOwner()
    completed = read_completed_admitted_method_metric_projection(
        store,
        owner=completed_source_owner,
        source_run_id=run_id,
        candidate_ref=candidate_ref,
        tenant_id="tenant-ad01",
        cell_id="cell-ad01",
    )
    assert completed.status == "selected", completed.limitations
    assert completed.basis is not None
    assert len(completed.basis.observations) == 1
    observation = completed.basis.observations[0]
    assert observation.source_status == "observed"
    assert observation.value == pytest.approx(expected_mean_change)
    assert observation.metric_unit_id == "value"
    with capture_logs() as funnel_events:
        _assert_fresh_funnel_reads_selected_work(
            store,
            candidate_ref,
            completed,
            completed_source_owner,
            monkeypatch,
            expected_objective=-expected_mean_change,
        )
    assert not any(item["event"] == "method_dispatch_start" for item in funnel_events)

    removed_plan = ExecutionPlan(plan_id="ad01-plan-without-method", run_id=run_id)
    removed_state = ExperimentState(
        run_id=run_id,
        inputs={
            INPUT_TRINITY_BUNDLE_REF: trinity_ref,
            INPUT_REGISTRY_BUNDLE_REF: registry.bundle_ref,
        },
        params={"execution_plan": removed_plan.model_dump(mode="json")},
    )
    removed_build = BuildExecutionPlanNode().execute(context, removed_state)
    assert removed_build.status == "ok", removed_build.error
    empty_plan_spy = _CompileSpy()
    empty_plan_context = ExecutionContext(
        store=store,
        run=run,
        logger=logging.getLogger("tests.ad01_empty_plan_without_bindings"),
        foundry=empty_plan_spy,
    )
    empty_plan_compile = CompileFoundryNode().execute(empty_plan_context, removed_build.state)
    assert empty_plan_spy.calls == 1
    assert empty_plan_spy.requests[0].schema_version == "1.0"
    assert empty_plan_compile.status == "ok", empty_plan_compile.error
    assert ARTIFACT_METHOD_METRIC_BINDING_SET_REF not in empty_plan_compile.state.artifacts_index
    empty_exec_plan_ref = empty_plan_compile.state.artifacts_index[ARTIFACT_EXEC_PLAN_REF]
    assert not any(
        edge.role == "method_metric_bindings"
        for edge in store.get_manifest(empty_exec_plan_ref).inputs
    )
    assert empty_plan_spy.requests[0].method_execution_plan_ref is None
    profileless_plan_ref = removed_build.state.execution_plan_ref.model_copy(
        update={"manifest_profile_sha256": None}
    )
    profileless_empty_state = removed_build.state.model_copy(
        update={"execution_plan_ref": profileless_plan_ref}
    )
    profileless_empty_compile = CompileFoundryNode().execute(
        empty_plan_context, profileless_empty_state
    )
    assert profileless_empty_compile.status == "ok", profileless_empty_compile.error
    assert empty_plan_spy.calls == 2
    assert empty_plan_spy.requests[1].schema_version == "1.0"
    assert empty_plan_spy.requests[1].method_execution_plan_ref is None
    assert (
        ARTIFACT_METHOD_METRIC_BINDING_SET_REF
        not in profileless_empty_compile.state.artifacts_index
    )
    profileless_exec_ref = profileless_empty_compile.state.artifacts_index[ARTIFACT_EXEC_PLAN_REF]
    assert not any(
        edge.role == "method_metric_bindings"
        for edge in store.get_manifest(profileless_exec_ref).inputs
    )

    removed_compile = compile_node.execute(context, removed_build.state)
    assert removed_compile.status == "fail"
    assert removed_compile.error is not None
    assert ARTIFACT_METHOD_METRIC_BINDING_SET_REF not in removed_compile.state.artifacts_index


def _assert_fresh_funnel_reads_selected_work(
    store, candidate_ref, completed, selection_owner, monkeypatch, *, expected_objective
):
    from copy import copy
    from decimal import Decimal

    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.ir import UncertaintyType
    from polisyos.scientist.methods.search.frontier import (
        funnel_prior_ticket_id,
        invoke_candidate_evaluator,
    )
    from polisyos.scientist.methods.search.funnel.level2_causal import Level2CausalPlausibility
    from polisyos.scientist.methods.search.funnel.level3_medium import Level3MediumFidelity
    from polisyos.scientist.methods.search.funnel.level4_full import Level4FullFidelity
    from polisyos.scientist.methods.search.funnel.orchestrator import FunnelOrchestrator
    from polisyos.scientist.methods.search.funnel.types import (
        FunnelContinuationRequest,
        FunnelExecutedWorkPacket,
    )
    from polisyos.scientist.methods.search.objective import ObjectiveScoreStatus
    from polisyos.scientist.methods.search.uncertainty import (
        UncertaintyEnvelope,
        UncertaintyEstimate,
    )
    from polisyos.scientist.methods.search.voi_scheduler import SimpleVOIScheduler
    from polisyos.scientist.nodes.builtins.decide import policy_runtime_support
    from polisyos.scientist.nodes.builtins.decide.policy_blueprint_runtime_engine import (
        _method_metric_projection_cache_identity,
    )
    from polisyos.scientist.nodes.builtins.decide.policy_runtime_support import (
        ProductionPolicyEvaluationBackend,
    )
    from polisyos.scientist.nodes.builtins.decide.run_policy_blueprint_runtime import (
        _PolicyRuntimeWorkflowEngine,
    )
    from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
    from polisyos.scientist.policy_design.objectives import PolicyEvaluationVector
    from polisyos.scientist.policy_design.schema import PolicyCandidateSchema

    basis = completed.basis
    assert basis is not None
    candidate = validate_core_model_json_artifact(PolicyCandidateSchema, store, candidate_ref)
    payload = candidate.as_search_payload()
    run_id = basis.source_run_id
    candidate_context = {
        "store": store,
        "policy_candidate_ref": candidate_ref,
        "policy_candidate_schema": candidate,
        "pinned_input_signature": "ad01-funnel-input-v1",
        "uncertainty_envelope": UncertaintyEnvelope.from_partial(
            {
                category: UncertaintyEstimate(
                    level=0.0,
                    source="complete fixed test population with no transport",
                    quantification_method="census",
                    is_reducible=False,
                )
                for category in (UncertaintyType.STATISTICAL, UncertaintyType.TRANSPORT)
            }
        ),
        "transfer_context": {
            "run_id": "funnel-consumer",
            "task_family": "policy",
            "domain": "fiscal",
            "tenant_hash": "tenant-test",
        },
        "_funnel_method_metric_projection_identity": _method_metric_projection_cache_identity(
            completed,
            requested_source_run_id=run_id,
            tenant_id="tenant-ad01",
            cell_id="cell-ad01",
            request_status="requested",
        ),
        "_funnel_method_metric_projection_basis": basis,
        "_funnel_method_metric_score_required": True,
        "_funnel_method_metric_source_request_status": "requested",
    }
    # EvalSafety admission is separately owned. Allow only this numerical
    # fixture through that surface and exercise the real scoring, VOI, packet
    # writer, CAS reader and owner recheck below.
    monkeypatch.setattr(
        policy_runtime_support, "_production_policy_evaluation_safety_blockers", lambda **_: ()
    )
    backend = ProductionPolicyEvaluationBackend().with_method_metric_projection_basis(
        basis=basis, candidate_ref=candidate_ref
    )
    budget = BudgetState(limits={"run": BudgetLimit(key="run", max_usd=Decimal("1"))})
    runtime = FunnelOrchestrator(
        [
            Level2CausalPlausibility(),
            Level3MediumFidelity(
                workflow_engine=_PolicyRuntimeWorkflowEngine(fidelity="medium", backend=backend),
            ),
            Level4FullFidelity(
                workflow_engine=_PolicyRuntimeWorkflowEngine(fidelity="full", backend=backend),
            ),
        ],
        voi_scheduler=SimpleVOIScheduler(
            stage_costs={3: Decimal("0.03"), 4: Decimal("0.20")}, min_roi_threshold=0.0
        ),
        budget_state=budget,
    )

    full_ticket = runtime.submit(payload, candidate_context)
    full = runtime.advance(full_ticket)
    assert full.final_action == "complete", {
        level: (
            result.score_status,
            result.terminal_action,
            result.feedback.get("verdict"),
            result.feedback.get("blocking_reasons"),
            result.feedback.get("completed_method_metric_objective_score"),
            result.score_admission.reason if result.score_admission is not None else None,
        )
        for level, result in full.stage_results.items()
    }
    assert full.final_result is not None
    assert full.final_result.score_status is ObjectiveScoreStatus.AVAILABLE
    assert full.final_result.objective_value == pytest.approx(expected_objective)
    stage_a, stage_b = runtime.as_stage_a_callable(), runtime.as_stage_b_callable()
    split_a = invoke_candidate_evaluator(stage_a, payload, candidate_context, None)
    split_id = funnel_prior_ticket_id(stage_a, stage_b, split_a)
    assert split_id is not None and split_id != full_ticket.ticket_id
    split = invoke_candidate_evaluator(
        stage_b, payload, candidate_context, None, prior_ticket_id=split_id
    )["_funnel_outcome"]
    assert split.ticket_id == split_id
    assert split.continuation_reason == "live_split_gates_rechecked"
    assert split.final_action == full.final_action
    assert split.final_result is not None
    assert split.final_result.objective_value == full.final_result.objective_value

    budget.limits["run"] = BudgetLimit(key="run", max_usd=Decimal("0"))
    stopped_full = runtime.advance(runtime.submit(payload, candidate_context))
    stopped_a = invoke_candidate_evaluator(stage_a, payload, candidate_context, None)
    stopped_id = funnel_prior_ticket_id(stage_a, stage_b, stopped_a)
    assert stopped_id is not None
    stopped_split = invoke_candidate_evaluator(
        stage_b, payload, candidate_context, None, prior_ticket_id=stopped_id
    )["_funnel_outcome"]
    for stopped in (stopped_full, stopped_split):
        assert stopped.final_action == "defer"
        assert set(stopped.stage_results) == {2}
        assert stopped.last_scheduling_decision.reason == "budget_exhausted_for_next_level"
        assert stopped.last_scheduling_decision.next_level == 3
    assert [item.fidelity_level for item in stopped_full.trace] == [2]
    assert [item.fidelity_level for item in stopped_split.trace] == [2, 2]
    assert stopped_split.compute_cost_usd == sum(
        item.compute_cost_usd or 0.0 for item in stopped_split.trace
    )

    parent = runtime._tickets[stopped_id]
    assert parent.terminal_basis is not None
    request = FunnelContinuationRequest(
        parent_ticket_id=stopped_id, terminal_basis=parent.terminal_basis, basis_change="budget"
    )
    assert runtime.submit(payload, candidate_context, continuation=request) is parent
    budget.limits["run"] = BudgetLimit(key="run", max_usd=Decimal("1"))
    successor = runtime.submit(payload, candidate_context, continuation=request)
    resumed = runtime.advance(successor)
    assert resumed.ticket_id != stopped_id
    assert resumed.parent_ticket_id == stopped_id
    assert resumed.lineage == (stopped_id, resumed.ticket_id)
    assert resumed.continuation_reason == "budget_basis_changed"
    assert resumed.final_action == full.final_action
    assert resumed.final_result.objective_value == full.final_result.objective_value
    assert resumed.prior_attempt_history[0].trace == stopped_split.trace
    assert runtime.advance(parent).trace == stopped_split.trace
    assert runtime.submit(payload, candidate_context, continuation=request) is successor

    fresh_store = FileSystemCAS(store.root)
    attempt_ids = set()
    for outcome in (full, split, resumed):
        assert set(outcome.stage_results) == {2, 3, 4}
        for level in (3, 4):
            result = outcome.stage_results[level]
            # The legacy VOI training reader still excludes this richer vector.
            # Only the existing completed-source owner verifies its work binding.
            assert result.executed_work_packet_status == "rejected"
            assert result.executed_work_packet_ref is not None
            packet = validate_core_model_json_artifact(
                FunnelExecutedWorkPacket, fresh_store, result.executed_work_packet_ref
            )
            assert packet.ticket_id == outcome.ticket_id
            attempt_ids.add(packet.evaluation_attempt_id)
            result_manifest = fresh_store.get_manifest(packet.source_result_ref)
            assert any(
                edge.artifact_id == basis.method_execution_bundle_ref.materialize().artifact_id
                and edge.manifest_profile_sha256
                == basis.method_execution_bundle_ref.materialize().manifest_profile_sha256
                for edge in result_manifest.inputs
            )
            evaluation = validate_core_model_json_artifact(
                PolicyEvaluationVector, fresh_store, packet.source_result_ref
            )
            assert (
                backend.select_completed_evaluation_binding(
                    evaluation=evaluation,
                    candidate_ref=candidate_ref,
                    packet_ref=result.executed_work_packet_ref,
                    ticket_id=outcome.ticket_id,
                    candidate_hash=outcome.candidate_hash,
                )
                is not None
            )
    assert len(attempt_ids) == 6
    assert selection_owner.reads > 2

    current = selection_owner.current
    selection_owner.current = None
    refused_ticket = runtime.submit(payload, candidate_context)
    refused = runtime.advance(refused_ticket)
    assert refused.final_action == "defer"
    assert refused.trace == []
    assert refused_ticket.terminal_basis is not None
    source_request = FunnelContinuationRequest(
        parent_ticket_id=refused.ticket_id,
        terminal_basis=refused_ticket.terminal_basis,
        basis_change="source_currentness",
    )
    assert runtime.submit(payload, candidate_context, continuation=source_request) is refused_ticket
    assert runtime.get_outcome(full_ticket).final_result.objective_value is None
    foreign_source = copy(current)
    foreign_source.selection = copy(current.selection)
    foreign_source.selection.source_candidate_ref = candidate_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "f" * 64}
    )
    selection_owner.current = foreign_source
    assert runtime.submit(payload, candidate_context, continuation=source_request) is refused_ticket
    selection_owner.current = current
    source_blob = store._member_path(
        basis.vector_ref.artifact_id, "blob", basis.vector_ref.manifest_profile_sha256
    )
    held_blob = source_blob.with_name(f"{source_blob.name}.withdrawn")
    source_blob.rename(held_blob)
    try:
        physically_withdrawn = runtime.get_outcome(full_ticket)
        assert physically_withdrawn.final_action == "defer"
        assert physically_withdrawn.final_result.objective_value is None
        assert physically_withdrawn.trace == full.trace
        assert runtime.submit(payload, candidate_context, continuation=source_request) is (
            refused_ticket
        )
    finally:
        held_blob.rename(source_blob)
    assert runtime.get_outcome(full_ticket).final_result.objective_value == pytest.approx(
        expected_objective
    )
    with pytest.raises(ValueError, match="funnel_continuation_source_context_mismatch"):
        runtime.submit(
            payload,
            {**candidate_context, "caller_supplied_permit": True},
            continuation=source_request,
        )
    with pytest.raises(ValueError, match="funnel_continuation_source_context_mismatch"):
        runtime.submit(
            payload,
            {**candidate_context, "_funnel_method_metric_projection_basis": None},
            continuation=source_request,
        )
    stage_b_repeated = invoke_candidate_evaluator(
        stage_b, payload, candidate_context, None, prior_ticket_id=refused.ticket_id
    )["_funnel_outcome"]
    assert stage_b_repeated.ticket_id == refused.ticket_id
    assert stage_b_repeated.final_action == "defer"
    assert stage_b_repeated.trace == []

    runtime.set_frontier_frozen(True)
    assert runtime.submit(payload, candidate_context, continuation=source_request) is refused_ticket
    runtime.set_frontier_frozen(False)
    restored_ticket = runtime.submit(payload, candidate_context, continuation=source_request)
    assert restored_ticket.ticket_id != refused.ticket_id
    assert (
        runtime.submit(payload, candidate_context, continuation=source_request) is restored_ticket
    )
    restored = runtime.advance(restored_ticket)
    assert restored.final_action == "complete"
    assert restored.parent_ticket_id == refused.ticket_id
    assert restored.lineage == (refused.ticket_id, restored.ticket_id)
    assert restored.continuation_reason == "source_basis_revalidated"
    assert restored.final_result.objective_value == pytest.approx(expected_objective)
    assert restored.prior_attempt_history[0].trace == refused.trace == []
    assert runtime.advance(refused_ticket).final_action == refused.final_action
    assert refused_ticket.terminal_basis == source_request.terminal_basis
    assert refused_ticket.trace == []
    assert restored.result_reuse_source_ticket_id is None
    packet_refs = [restored.stage_results[level].executed_work_packet_ref for level in (3, 4)]
    restored_packets = [
        validate_core_model_json_artifact(FunnelExecutedWorkPacket, fresh_store, ref)
        for ref in packet_refs
    ]
    assert all(item.ticket_id == restored.ticket_id for item in restored_packets)
    assert all(item.evaluation_attempt_id not in attempt_ids for item in restored_packets)
    for ref, packet in zip(packet_refs, restored_packets, strict=True):
        evaluation = validate_core_model_json_artifact(
            PolicyEvaluationVector, fresh_store, packet.source_result_ref
        )
        assert (
            backend.select_completed_evaluation_binding(
                evaluation=evaluation,
                candidate_ref=candidate_ref,
                packet_ref=ref,
                ticket_id=restored.ticket_id,
                candidate_hash=restored.candidate_hash,
            )
            is not None
        )


def test_edge_only_selected_plan_without_bindings_is_refused_before_compile(tmp_path):
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.contracts.execution_plan import ExecutionPlan, MethodDagEdge
    from polisyos.scientist.nodes.builtins.compile.compile_foundry import CompileFoundryNode
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_EXEC_PLAN_REF,
        ARTIFACT_METHOD_METRIC_BINDING_SET_REF,
        ARTIFACT_PROGRAM_GRAPH_REF,
        INPUT_TRINITY_BUNDLE_REF,
        REPORT_COMPILE_REPORT_REF,
    )
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.llm.cycle import persist_candidate_execution_plan

    store = FileSystemCAS(tmp_path / "cas")
    candidate_ref = _put_selected(
        store,
        {"schema_version": "1.0"},
        kind="ir.trinity_bundle",
        schema_name="polisyos.ir.TrinityBundle",
        schema_version="1.0",
    )
    edge_only_plan = ExecutionPlan(
        plan_id="ad01-edge-only-selected-plan",
        method_dag=[],
        method_edges=[
            MethodDagEdge(
                src="missing-producer",
                dst="missing-consumer",
                relation="depends_on",
            )
        ],
    )
    selected_plan_ref, exact_candidate_ref = persist_candidate_execution_plan(
        store,
        edge_only_plan,
        candidate_ref,
    )
    assert selected_plan_ref.manifest_profile_sha256 is not None
    candidate_edges = [
        edge
        for edge in store.get_manifest(selected_plan_ref).inputs
        if edge.role == "policy_candidate"
    ]
    assert len(candidate_edges) == 1
    assert candidate_edges[0].artifact_id == exact_candidate_ref.artifact_id
    assert candidate_edges[0].manifest_profile_sha256 == exact_candidate_ref.manifest_profile_sha256

    class _CompileSpy:
        calls = 0

        def compile(self, _artifact_store, _request):
            self.calls += 1
            return SimpleNamespace(
                ok=True,
                compile_report_ref=exact_candidate_ref,
                exec_plan_ref=None,
                derived_refs=[],
            )

    compile_spy = _CompileSpy()
    context = ExecutionContext(
        store=store,
        run=SimpleNamespace(run_id="run-ad01-edge-only"),
        logger=logging.getLogger("tests.ad01_edge_only_selected_plan"),
        foundry=compile_spy,
    )
    state = ExperimentState(
        run_id="run-ad01-edge-only",
        inputs={INPUT_TRINITY_BUNDLE_REF: exact_candidate_ref},
        execution_plan_ref=selected_plan_ref,
    )

    outcome = CompileFoundryNode().execute(context, state)

    assert compile_spy.calls == 0
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "node.invalid_state"
    assert outcome.error.details["method_dag_node_count"] == 0
    assert outcome.error.details["method_edge_count"] == 1
    assert outcome.artifacts == []
    assert REPORT_COMPILE_REPORT_REF not in outcome.state.reports_index
    assert ARTIFACT_EXEC_PLAN_REF not in outcome.state.artifacts_index
    assert ARTIFACT_PROGRAM_GRAPH_REF not in outcome.state.artifacts_index
    assert ARTIFACT_METHOD_METRIC_BINDING_SET_REF not in outcome.state.artifacts_index
