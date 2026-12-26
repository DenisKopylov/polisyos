from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from io import BytesIO

import numpy as np
import pytest

from polisyos.foundry.methods.base import Unit
from polisyos.foundry.methods.catalog.policy.evaluation import ExAnteSimulationEstimator


class _SelectedUSDEntityVectorEstimator(ExAnteSimulationEstimator):
    signature = replace(
        ExAnteSimulationEstimator.signature,
        input_slots=frozenset(
            replace(slot, unit=Unit("currency", "USD"))
            for slot in ExAnteSimulationEstimator.signature.input_slots
        ),
    )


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


@pytest.mark.parametrize("require_metric", [False, True], ids=["dispatch", "metric-admission"])
def test_selected_intervention_output_is_captured_as_method_scenario(
    tmp_path, request, monkeypatch, require_metric: bool
):
    """Distinguish exact executed inputs from a separately admissible metric."""
    from contextlib import ExitStack
    from types import SimpleNamespace

    from pydantic import ValidationError

    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.contracts.execution_plan import (
        ExecutionPlan,
        ExecutionPlanRef,
        MethodDagNode,
    )
    from polisyos.core.contracts.foundry import (
        CompileRequest,
        ExecuteRequest,
        FoundryExecConfig,
        FoundryInputBindingRule,
        MethodExecutionBundle,
        MethodMetricBindingRequest,
        MethodMetricInputCapturePayload,
        MethodOutputPayload,
        ProgramGraph,
        StateSnapshot,
    )
    from polisyos.core.contracts.method_input import RegistrySlotInputPortSource
    from polisyos.core.contracts.semantic_input_binding import (
        ResolvedInputBindingManifest,
        ResolvedMeasurementInput,
        persist_resolved_input_binding_manifest,
    )
    from polisyos.core.registry import build_registry_bundle, load_registry_bundle_content
    from polisyos.core.security import tenant_scope
    from polisyos.data_forge.read_api import catalog
    from polisyos.foundry.compile.api import compile as compile_foundry
    from polisyos.foundry.data_plane import build_input_bindings
    from polisyos.foundry.execute.api import execute as execute_foundry
    from polisyos.foundry.methods.selection.registry import registry_scope
    from polisyos.ir.governance.policy_spec import InterventionSpec, MechanismBinding, PolicySpec
    from polisyos.ir.governance.problem_frame import ObjectiveSpec, ProblemDomain, ProblemFrame
    from polisyos.ir.governance.schedule import ScheduleSpec
    from polisyos.ir.governance.selector_expr import SelectorPredicate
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
    from polisyos.ir.kernel.slots import SlotRegistry, SlotScope
    from polisyos.ir.kernel.units import GenericUnit
    from polisyos.ir.model_layer.model_spec import (
        MODEL_SPEC_INPUT_PORT_DECLARATION_VERSION,
        ModelInputPortDeclarationRef,
        ModelSpec,
    )
    from polisyos.ir.model_layer.types import OptimizationDirection, SelectorOperator
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.scientist.policy_design.schema import (
        PolicyCandidateSchema,
        TargetPopulationSpec,
        persist_policy_candidate_schema,
    )
    from tests._helpers.program_graph_tax_subsidy_input import (
        derive_selected_program_graph_input_interface,
        preflight_selected_program_graph_inputs,
        selected_program_graph_input_context,
    )
    from tests.integration.core_runtime import test_fabric_semantic_model_input as fabric_fixture

    registry_stack = ExitStack()
    method_registry = registry_stack.enter_context(registry_scope())
    request.addfinalizer(registry_stack.close)

    store = FileSystemCAS(tmp_path / "cas")
    signature = _SelectedUSDEntityVectorEstimator.signature
    method_registry.register(_SelectedUSDEntityVectorEstimator, override=True)
    method_node_id = "ex_ante_node"
    metric_id = "candidate_model_input_mean_change"
    objective_id = "candidate_model_input_objective"
    semantics = MethodMetricSemanticContract(
        quantity_kind="money",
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
    metric_registry = MetricRegistry(
        schema_version="1.1",
        metrics={
            **DEFAULT_METRIC_REGISTRY.metrics,
            metric_id: MetricSpec(
                metric_id=metric_id,
                unit_id="usd",
                description="Candidate-only USD mean scenario delta over captured model inputs.",
                method_semantics=semantics,
            ),
        },
    )
    units_registry = DEFAULT_UNITS_REGISTRY.model_copy(
        update={
            "units": {
                **DEFAULT_UNITS_REGISTRY.units,
                "value": GenericUnit(label="value"),
            }
        }
    )

    def make_registry(*, scenario_scope: SlotScope = SlotScope.PER_AGENT):
        slots = dict(DEFAULT_SLOT_REGISTRY.slots)
        slots["agents.reported_income"] = slots["agents.reported_income"].model_copy(
            update={"shape": ["n_agents"], "dtype": "float64"}
        )
        slots["agents.income"] = slots["agents.income"].model_copy(
            update={"scope": scenario_scope, "shape": ["n_agents"], "dtype": "float64"}
        )
        slots["agents.savings"] = slots["agents.income"].model_copy(
            update={"slot_id": "agents.savings", "state_path": "agents.savings"}
        )
        return build_registry_bundle(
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

    registry = make_registry()
    wrong_slot_registry = make_registry()
    invalid_state_vector_registry = make_registry(scenario_scope=SlotScope.GLOBAL)
    fabric_root = tmp_path / "fabric"
    fabric_root.mkdir()
    fetches = []
    with tenant_scope(None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL):
        data_snapshot_ref, fabric_registry = fabric_fixture._new_snapshot(
            fabric_root, store, monkeypatch, fetches
        )

    problem_frame = ProblemFrame(
        problem_id="v5_intervention_method_problem",
        domain=ProblemDomain.SOCIAL,
        objectives=[
            ObjectiveSpec(
                objective_id=objective_id,
                metric_id=metric_id,
                direction=OptimizationDirection.MAXIMIZE,
            )
        ],
    )

    def make_bindings(
        selected_registry,
        *,
        scenario_source: str,
        scenario_target_slot: str,
        resolved_binding_manifest_ref=None,
    ):
        rules = None
        if resolved_binding_manifest_ref is None:
            rules = [
                FoundryInputBindingRule(
                    binding_id="baseline-from-reported-income",
                    source_path="baseline",
                    target_slot_id="agents.reported_income",
                ),
                FoundryInputBindingRule(
                    binding_id="scenario-from-selected-path",
                    source_path=scenario_source,
                    target_slot_id=scenario_target_slot,
                ),
            ]
            if scenario_target_slot != "agents.income":
                # Tax still reads and updates income in the wrong-slot control.
                # Supply its initial value independently of the method scenario.
                rules.append(
                    FoundryInputBindingRule(
                        binding_id="untouched-income-for-tax",
                        source_path="baseline",
                        target_slot_id="agents.income",
                    )
                )
        return build_input_bindings(
            store,
            data_snapshot_ref=data_snapshot_ref,
            registry_bundle_ref=selected_registry.bundle_ref,
            rules=rules,
            resolved_binding_manifest_ref=resolved_binding_manifest_ref,
            return_selected_profile=True,
        )

    # Tax receipts change the treasury stock. The state vectors are supplied
    # by the selected snapshot, not by an external method-input record.
    opening_stock = fabric_fixture._port_declaration(store)

    def run_case(
        *,
        case_id: str,
        selected_registry,
        scenario_source: str,
        rate: Decimal | None,
    ):
        interventions = []
        bindings = []
        if rate is not None:
            interventions = [
                InterventionSpec(
                    intervention_id=f"{case_id}_tax",
                    kind="income_tax",
                    target=SelectorPredicate(
                        field="id",
                        operator=SelectorOperator.EQUALS,
                        value="all",
                    ),
                    schedule=ScheduleSpec(start_step=0, duration_steps=1),
                    params={"rate": rate},
                )
            ]
            bindings = [
                MechanismBinding(
                    binding_id=f"{case_id}_tax_binding",
                    mechanism_id="income_tax",
                    intervention_ids=[f"{case_id}_tax"],
                )
            ]
        bundle = TrinityBundle(
            problem_frame=problem_frame,
            policy_spec=PolicySpec(
                policy_id=f"{case_id}_policy",
                interventions=interventions,
                mechanism_bindings=bindings,
            ),
            model_spec=ModelSpec(
                model_id=f"{case_id}_model",
                schema_version=MODEL_SPEC_INPUT_PORT_DECLARATION_VERSION,
                model_input_port_declaration_ref=ModelInputPortDeclarationRef.model_validate(
                    opening_stock.model_dump(mode="python")
                ),
                data_snapshot_ref=str(data_snapshot_ref.artifact_id),
                registry_bundle_ref=str(selected_registry.bundle_ref.artifact_id),
            ),
        )
        candidate_ref = persist_policy_candidate_schema(
            store,
            PolicyCandidateSchema(
                candidate_id=f"{case_id}_candidate",
                trinity_bundle=bundle,
                target_population=TargetPopulationSpec(
                    population_id="captured_model_input_rows",
                    description="Rows materialized by the selected synthetic DataSnapshot.",
                ),
            ),
            inputs=[
                input_ref_from_artifact_ref(
                    data_snapshot_ref,
                    role="world_model_data_snapshot",
                ),
                input_ref_from_artifact_ref(
                    selected_registry.bundle_ref,
                    role="world_model_registry",
                ),
            ],
            return_selected_profile=True,
        )
        trinity_ref = _put_selected(
            store,
            bundle,
            kind=TrinityBundle.ARTIFACT_KIND,
            schema_name=TrinityBundle.ARTIFACT_SCHEMA_NAME,
            schema_version=TrinityBundle.ARTIFACT_SCHEMA_VERSION,
            inputs=[
                input_ref_from_artifact_ref(candidate_ref, role="policy_candidate"),
                input_ref_from_artifact_ref(opening_stock, role="model_input_port_declaration"),
            ],
        )
        scenario_source_slot = (
            "agents.savings" if selected_registry is wrong_slot_registry else "agents.income"
        )
        method_node = MethodDagNode(
            node_id=method_node_id,
            method_fqn=signature.fqn,
            method_version=signature.version,
            backend=signature.execution_backend.value,
            params={"poverty_line": None},
            reads_slots=["baseline", "scenario"],
            writes_slots=["result"],
            input_ports={
                "baseline": RegistrySlotInputPortSource(
                    source_kind="registry_slot", slot_id="agents.reported_income"
                ),
                "scenario": RegistrySlotInputPortSource(
                    source_kind="registry_slot", slot_id=scenario_source_slot
                ),
            },
        )
        selected_method_plan = ExecutionPlan(
            schema_version="1.2",
            plan_id=f"{case_id}_plan",
            method_dag=[method_node],
        )
        plan_payload_ref = _put_selected(
            store,
            selected_method_plan,
            kind="scientist.execution_plan",
            schema_name="polisyos.core.ExecutionPlan",
            schema_version=selected_method_plan.schema_version,
            inputs=[input_ref_from_artifact_ref(trinity_ref, role="policy_candidate")],
        )
        selected_plan_ref = ExecutionPlanRef.model_validate(
            plan_payload_ref.model_dump(mode="python")
        )
        result = compile_foundry(
            store,
            CompileRequest(
                schema_version="1.2",
                policy_ref=trinity_ref,
                method_execution_plan_ref=selected_plan_ref,
                registry_bundle_ref=selected_registry.bundle_ref,
                method_metric_bindings=[
                    MethodMetricBindingRequest(
                        objective_id=objective_id,
                        node_id=method_node_id,
                        output_slot_id="result",
                    )
                ],
                return_selected_profile=True,
            ),
        )
        assert result.ok, result.notes
        assert result.exec_plan_ref is not None
        if case_id == "v5_tax_quarter":
            from polisyos.foundry.compile.method_dataflow import (
                resolve_method_output_input_bindings,
            )

            with pytest.raises(
                ValueError,
                match=(
                    r"^method_dataflow_registry_input_source_invalid:"
                    "method_state_vector_source_profile_mismatch$"
                ),
            ):
                resolve_method_output_input_bindings(
                    selected_method_plan,
                    registry=method_registry,
                    registry_content=load_registry_bundle_content(
                        store, invalid_state_vector_registry.bundle_ref
                    ),
                    allow_method_output=True,
                )
        graph_ref = next(item.ref for item in result.derived_refs if item.role == "program_graph")
        lowered_ref = next(item.ref for item in result.derived_refs if item.role == "lowered_ir")
        binding_ref = next(
            item.ref for item in result.derived_refs if item.role == "method_metric_binding_set"
        )
        graph = validate_core_model_json_artifact(ProgramGraph, store, graph_ref)
        lowered_registry_edges = [
            edge
            for edge in store.get_manifest(lowered_ref).inputs
            if edge.role == "registry_bundle"
        ]
        assert len(lowered_registry_edges) == 1
        assert lowered_registry_edges[0].artifact_id == selected_registry.bundle_ref.artifact_id
        assert (
            lowered_registry_edges[0].manifest_profile_sha256
            == selected_registry.bundle_ref.manifest_profile_sha256
        )
        method_transfer_edges = [
            edge
            for edge in graph.edges
            if edge.dst == method_node_id and edge.src != method_node_id
        ]
        if selected_registry is wrong_slot_registry:
            assert not method_transfer_edges
        elif rate is not None:
            assert any(edge.src == f"{case_id}_tax" for edge in method_transfer_edges)
        else:
            assert not method_transfer_edges

        if case_id == "v5_tax_quarter":
            from polisyos.core.contracts.foundry import ExecPlan
            from polisyos.foundry.execute._internal.graph import (
                _method_input_state_dependencies,
                _program_graph_call_inventory,
                _require_preparable_method_inputs,
            )

            content = load_registry_bundle_content(store, selected_registry.bundle_ref)
            inventory = _program_graph_call_inventory(
                store,
                program_ref=graph_ref,
                exec_plan_ref=result.exec_plan_ref,
                graph=graph,
                plan=validate_core_model_json_artifact(ExecPlan, store, result.exec_plan_ref),
                mechanism_registry=content.mechanism_registry,
                steps=(0,),
            )
            with pytest.raises(
                ValueError, match="program_graph_method_future_state_not_established"
            ):
                _require_preparable_method_inputs(
                    inventory, slot_registry=content.slot_registry, step=0
                )
            without_transfer = graph.model_copy(
                update={
                    "edges": [edge for edge in graph.edges if edge not in method_transfer_edges]
                }
            )
            # Removing the edge *and* moving the consumer ahead of the writer
            # cannot turn an opening-state read into an intervention result.
            from polisyos.foundry.compile._graph import build_exec_order

            altered_order = build_exec_order(without_transfer)
            altered_order.remove(method_node_id)
            altered_order.insert(0, method_node_id)
            for bad_inventory, bad_graph, code in (
                (
                    replace(inventory, order=tuple(altered_order)),
                    without_transfer,
                    "program_graph_method_future_state_not_established",
                ),
                (inventory, without_transfer, "program_graph_method_future_state_not_established"),
                (
                    replace(inventory, order=inventory.order[::-1]),
                    graph,
                    "program_graph_method_state_order_not_established",
                ),
            ):
                with pytest.raises(ValueError, match=code):
                    _method_input_state_dependencies(
                        bad_inventory,
                        slot_registry=content.slot_registry,
                        step=0,
                        model_state_context=None,
                        execution_graph=bad_graph,
                    )

            stale_plan = selected_plan_ref.model_copy(update={"manifest_profile_sha256": None})
            with pytest.raises(
                ValidationError,
                match="method_execution_plan_ref_must_be_exact_selected_execution_plan",
            ):
                CompileRequest(
                    schema_version="1.2",
                    policy_ref=trinity_ref,
                    method_execution_plan_ref=stale_plan,
                    registry_bundle_ref=selected_registry.bundle_ref,
                    method_metric_bindings=[
                        MethodMetricBindingRequest(
                            objective_id=objective_id,
                            node_id=method_node_id,
                            output_slot_id="result",
                        )
                    ],
                    return_selected_profile=True,
                )

        if case_id == "v5_tax_quarter":
            # compile_trinity forces selected LoweredIR output when method inputs
            # are present. Exercise the distinct unsafe registry-lineage case by
            # keeping the same bundle artifact and omitting only its profile.
            profileless_registry_ref = selected_registry.bundle_ref.model_copy(
                update={"manifest_profile_sha256": None}
            )
            assert profileless_registry_ref.artifact_id == selected_registry.bundle_ref.artifact_id
            assert profileless_registry_ref.manifest_profile_sha256 is None
            profileless_compile = compile_foundry(
                store,
                CompileRequest(
                    schema_version="1.2",
                    policy_ref=trinity_ref,
                    method_execution_plan_ref=selected_plan_ref,
                    registry_bundle_ref=profileless_registry_ref,
                    method_metric_bindings=[
                        MethodMetricBindingRequest(
                            objective_id=objective_id,
                            node_id=method_node_id,
                            output_slot_id="result",
                        )
                    ],
                    return_selected_profile=False,
                ),
            )
            assert profileless_compile.ok is False
            assert (
                "execution_plan_method_registry_bundle_selected_profile_required_for_intervention_method_transfer"
                in profileless_compile.notes
            )
            profileless_lowered_refs = [
                item.ref for item in profileless_compile.derived_refs if item.role == "lowered_ir"
            ]
            assert len(profileless_lowered_refs) == 1
            profileless_lowered_ref = profileless_lowered_refs[0]
            # The compiler upgraded the LoweredIR ref; the refused edge itself
            # remains unprofiled in the selected LoweredIR manifest.
            assert profileless_lowered_ref.manifest_profile_sha256 is not None
            profileless_lowered_manifest = store.get_manifest(profileless_lowered_ref)
            profileless_registry_edges = [
                edge
                for edge in profileless_lowered_manifest.inputs
                if edge.role == "registry_bundle"
            ]
            assert len(profileless_registry_edges) == 1
            assert profileless_registry_edges[0].artifact_id == profileless_registry_ref.artifact_id
            assert profileless_registry_edges[0].manifest_profile_sha256 is None

        scenario_target_slot = (
            "agents.savings" if selected_registry is wrong_slot_registry else "agents.income"
        )
        predecessor = make_bindings(
            selected_registry,
            scenario_source=scenario_source,
            scenario_target_slot=scenario_target_slot,
        )
        input_case = SimpleNamespace(
            store=store,
            policy_candidate_ref=candidate_ref,
            trinity_ref=trinity_ref,
            registry_bundle_ref=selected_registry.bundle_ref,
            program_graph_ref=graph_ref,
            exec_plan_ref=result.exec_plan_ref,
            input_bindings_ref=predecessor.input_bindings_ref,
        )
        interface_ref = derive_selected_program_graph_input_interface(input_case)
        preflight = preflight_selected_program_graph_inputs(
            input_case,
            interface_ref,
            selected_program_graph_input_context(input_case),
            steps=(0,),
        )
        assert len(preflight.obligation_refs) == 1
        (obligation_ref,) = preflight.obligation_refs
        from polisyos.core.contracts.model_input_requirements import load_model_input_obligation

        port = load_model_input_obligation(store, obligation_ref).port
        with tenant_scope(None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL):
            occurrence_ref = catalog.materialize_fabric_measurement_occurrence(
                store,
                data_snapshot_ref=data_snapshot_ref,
                row_index=0,
                source_definition_ref=port.semantic_definition_ref,
                source_representation_ref=port.representation_ref,
                source_scope=port.scope,
                registry=fabric_registry,
            )
            correspondence = catalog.assess_selected_measurement_to_model_candidate(
                store,
                occurrence_ref=occurrence_ref,
                source_definition_ref=port.semantic_definition_ref,
                source_representation_ref=port.representation_ref,
                model_interface_ref=fabric_fixture._selected(interface_ref),
                port_id=port.port_id,
            )
        assert correspondence.status == "candidate"
        assert correspondence.correspondence_basis_ref is not None
        manifest_ref = persist_resolved_input_binding_manifest(
            store,
            ResolvedInputBindingManifest(
                data_snapshot_ref=fabric_fixture._selected(data_snapshot_ref),
                model_input_obligation_set_ref=fabric_fixture._selected(
                    preflight.obligation_set_ref
                ),
                measurements=(
                    ResolvedMeasurementInput(
                        binding_id="opening-treasury",
                        model_input_obligation_ref=fabric_fixture._selected(obligation_ref),
                        selected_occurrence_ref=occurrence_ref,
                        correspondence_ref=correspondence.correspondence_basis_ref,
                        source_path="value.0",
                    ),
                ),
                retained_binding_ids=(
                    "baseline-from-reported-income",
                    "scenario-from-selected-path",
                    *(
                        ("untouched-income-for-tax",)
                        if scenario_target_slot != "agents.income"
                        else ()
                    ),
                ),
            ),
        )
        with tenant_scope(None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL):
            bindings_result = make_bindings(
                selected_registry,
                scenario_source=scenario_source,
                scenario_target_slot=scenario_target_slot,
                resolved_binding_manifest_ref=manifest_ref,
            )
        execution = (
            result,
            graph_ref,
            bindings_result,
            selected_registry,
            binding_ref,
            candidate_ref,
            case_id,
            rate,
        )
        return read_execution(execution), execution

    def read_execution(execution, *, deactivate=False):
        (
            result,
            graph_ref,
            bindings_result,
            selected_registry,
            binding_ref,
            candidate_ref,
            case_id,
            rate,
        ) = execution
        with tenant_scope(None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL):
            selection = None
            if deactivate:
                from polisyos.core.contracts.foundry import ProgramGraphRef
                from polisyos.foundry.execute.actuation import (
                    create_program_graph_actuation_selection,
                    resolve_program_graph_actuation,
                )

                program = ProgramGraphRef.model_validate(graph_ref.model_dump(mode="python"))
                selection = create_program_graph_actuation_selection(
                    store,
                    program_ref=program,
                    exec_plan_ref=result.exec_plan_ref,
                    selected_intervention_ids=(),
                )
                inactive = resolve_program_graph_actuation(
                    store,
                    program_ref=program,
                    exec_plan_ref=result.exec_plan_ref,
                    actuation_selection_ref=selection,
                )
                assert inactive.selected_intervention_ids == ()
                assert inactive.inactive_apply_node_ids == (f"{case_id}_tax",)
            execute_result = execute_foundry(
                store,
                ExecuteRequest(
                    schema_version="1.1" if deactivate else "1.0",
                    actuation_selection_ref=selection,
                    exec_plan_ref=result.exec_plan_ref,
                    input_bindings_ref=bindings_result.input_bindings_ref,
                    registry_bundle_ref=selected_registry.bundle_ref,
                    exec_config=FoundryExecConfig(seed=41, mode="dev", capture_env=True),
                    return_selected_profile=True,
                ),
            )
        assert execute_result.ok, execute_result.notes
        assert execute_result.simulation_result_ref is not None
        assert execute_result.method_execution_bundle_ref is not None
        bundle_payload = validate_core_model_json_artifact(
            MethodExecutionBundle,
            store,
            execute_result.method_execution_bundle_ref,
        )
        occurrence = next(
            item for item in bundle_payload.occurrences if item.node_id == method_node_id
        )
        method_dispatch = occurrence.dispatch
        assert method_dispatch is not None and method_dispatch.outcome == "succeeded"
        from polisyos.foundry.data_plane.selected_tensors import selected_tensor_value_sha256

        # Independently compute expected inputs, then reconcile them against
        # the persisted actual call, including dtype, cardinality and role.
        expected = np.array([100.0, 200.0], dtype=np.float32)
        multiplier = (
            1.0
            if deactivate or selected_registry is wrong_slot_registry or rate is None
            else 1.0 - float(rate)
        )
        verified_inputs = {"baseline": expected, "scenario": expected * multiplier}
        dispatched = {row.slot_id: row for row in method_dispatch.input_slot_values}
        assert len(method_dispatch.input_slot_values) == len(dispatched) == 2
        for name, values in verified_inputs.items():
            row = dispatched[name]
            assert row.status == "captured"
            assert row.runtime_shape == values.shape and row.runtime_dtype == values.dtype.str
            assert row.value_sha256 == selected_tensor_value_sha256(
                values.dtype, values.shape, values.tobytes()
            )
        if require_metric:
            assert method_dispatch.method_metric_input_capture_status == "captured"
            assert method_dispatch.method_metric_input_capture_ref is not None
            capture = validate_core_model_json_artifact(
                MethodMetricInputCapturePayload,
                store,
                method_dispatch.method_metric_input_capture_ref,
            )
            prestate = validate_core_model_json_artifact(
                StateSnapshot, store, capture.pre_dispatch_state_ref
            )
            with np.load(BytesIO(store.get_bytes(prestate.state_ref)), allow_pickle=False) as blob:
                verified_inputs = {key: np.array(blob[key]) for key in blob.files}
        output_slot = next(item for item in occurrence.output_slots if item.slot_id == "result")
        assert output_slot.output_ref is not None
        method_output = validate_core_model_json_artifact(
            MethodOutputPayload,
            store,
            output_slot.output_ref,
        )
        assert method_output.value_path == ("mean_change",)
        from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
            _MethodMetricSourceTuple,
            prepare_method_metric_projection_admission,
        )

        if require_metric:
            with tenant_scope(None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL):
                admission = prepare_method_metric_projection_admission(
                    store,
                    source_tuple=_MethodMetricSourceTuple(
                        job_id=f"{case_id}_job",
                        run_id=case_id,
                        attempt=1,
                        method_result_ref=None,
                        simulation_result_ref=execute_result.simulation_result_ref,
                        method_execution_bundle_ref=execute_result.method_execution_bundle_ref,
                        method_metric_binding_set_ref=binding_ref,
                    ),
                )
                assert admission.status == "verified", admission.limitations
                assert admission.admission is not None
                assert admission.admission.source_candidate_ref == candidate_ref
                if case_id == "v5_tax_quarter" and not deactivate:
                    from polisyos.core.contracts.fabric import DataSnapshot
                    from polisyos.core.contracts.foundry import StateDelta
                    from polisyos.foundry.execute.api import (
                        ExecutionSourceBoundedReadRefusal,
                        _selected_ref_from_edge,
                        admit_execution_source_bounded,
                    )
                    from polisyos.scientist.nodes.builtins.decide.policy_runtime_method_metrics import (
                        _BoundedExecutionSourceReader,
                        _ProjectionReadBudget,
                    )

                    snapshot = validate_core_model_json_artifact(
                        DataSnapshot, store, data_snapshot_ref
                    )
                    table = snapshot.data_ref
                    assert table.media_type == "application/vnd.apache.arrow.stream"
                    budget = _ProjectionReadBudget()
                    reader = _BoundedExecutionSourceReader(store, budget)
                    view = reader.semantic_input_reader()
                    with pytest.raises(
                        ValueError, match="bounded_artifact_profile_not_established"
                    ):
                        view.get_bytes(table)
                    view.get_bytes(data_snapshot_ref)
                    before = budget.observed_bytes
                    assert view.get_bytes(table) == store.get_bytes(table)
                    assert budget.observed_bytes - before >= len(store.get_bytes(table)) > 0
                    # No second reader may inherit the first reader's parent selection.
                    with pytest.raises(
                        ValueError, match="bounded_artifact_profile_not_established"
                    ):
                        reader.semantic_input_reader().get_bytes(table)

                    delta_ref = _selected_ref_from_edge(
                        store,
                        execute_result.simulation_result_ref,
                        "state_delta",
                        expected_kind=StateDelta.ARTIFACT_KIND,
                    )
                    delta = validate_core_model_json_artifact(StateDelta, store, delta_ref)
                    patches = [op.value_ref for op in delta.ops if op.value_ref is not None]
                    assert len(patches) == 2
                    # A measured table is not a grant to read any state modification.
                    with pytest.raises(
                        ValueError, match="bounded_artifact_profile_not_established"
                    ):
                        view.get_bytes(patches[0])
                    view.get_bytes(delta_ref)
                    for patch in patches:
                        before = budget.observed_bytes
                        assert view.get_bytes(patch) == store.get_bytes(patch)
                        assert budget.observed_bytes - before >= len(store.get_bytes(patch)) > 0

                    class CutAfterInputReplay(_BoundedExecutionSourceReader):
                        visits = 0

                        def semantic_input_reader(self):
                            self.visits += 1
                            if self.visits == 2:
                                budget.max_bytes = budget.observed_bytes + 1
                            return super().semantic_input_reader()

                    limited = CutAfterInputReplay(store, budget)
                    with pytest.raises(ExecutionSourceBoundedReadRefusal):
                        admit_execution_source_bounded(
                            store, execute_result.simulation_result_ref, reader=limited
                        )
                    assert limited.visits == 2
                    assert 0 < budget.observed_bytes <= budget.max_bytes
        return (
            method_output.value,
            verified_inputs,
            result.exec_plan_ref,
            bindings_result.input_bindings_ref,
        )

    (tax_quarter, quarter_inputs, quarter_exec_plan_ref, quarter_bindings_ref), quarter = run_case(
        case_id="v5_tax_quarter",
        selected_registry=registry,
        scenario_source="baseline",
        rate=Decimal("0.25"),
    )
    (tax_half, half_inputs, _, _), _ = run_case(
        case_id="v5_tax_half",
        selected_registry=registry,
        scenario_source="baseline",
        rate=Decimal("0.50"),
    )
    # A physically deleted tax node leaves an unread declared treasury
    # input. It must not make the remaining program silently executable.
    with pytest.raises(ValueError, match="model_input_declared_port_not_read_by_graph"):
        run_case(
            case_id="v5_removed_mechanism",
            selected_registry=registry,
            scenario_source="baseline",
            rate=None,
        )
    # The supported no-intervention comparator uses the same compiled plan
    # and a persisted, empty actuation selection.
    removed, removed_inputs, neutral_plan, neutral_bindings = read_execution(
        quarter, deactivate=True
    )
    assert neutral_bindings == quarter_bindings_ref
    assert neutral_plan == quarter_exec_plan_ref
    (wrong_slot, wrong_slot_inputs, _, _), _ = run_case(
        case_id="v5_wrong_slot_alias",
        selected_registry=wrong_slot_registry,
        scenario_source="baseline",
        rate=Decimal("0.25"),
    )

    np.testing.assert_allclose(quarter_inputs["baseline"], [100.0, 200.0])
    np.testing.assert_allclose(quarter_inputs["scenario"], [75.0, 150.0])
    np.testing.assert_allclose(half_inputs["scenario"], [50.0, 100.0])
    np.testing.assert_allclose(removed_inputs["scenario"], [100.0, 200.0])
    np.testing.assert_allclose(wrong_slot_inputs["scenario"], [100.0, 200.0])
    assert tax_quarter == pytest.approx(-37.5)
    assert tax_half == pytest.approx(-75.0)
    assert removed == pytest.approx(0.0)
    assert wrong_slot == pytest.approx(0.0)

    from polisyos.foundry.execute._internal import graph as execution_graph

    emit = execution_graph._execute_mechanism_like_node
    removed_writes: list[str] = []

    def omit_income_patch(*args, **kwargs):
        key, patches, payload, report = emit(*args, **kwargs)
        assert "agents.income" in patches
        removed_writes.append(kwargs["node"].node_id)
        return key, {k: v for k, v in patches.items() if k != "agents.income"}, payload, report

    with (
        tenant_scope(None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL),
        monkeypatch.context() as damaged,
    ):
        damaged.setattr(execution_graph, "_execute_mechanism_like_node", omit_income_patch)
        denied = execute_foundry(
            store,
            ExecuteRequest(
                exec_plan_ref=quarter_exec_plan_ref,
                input_bindings_ref=quarter_bindings_ref,
                registry_bundle_ref=registry.bundle_ref,
                exec_config=FoundryExecConfig(seed=41, mode="dev", capture_env=True),
                return_selected_profile=True,
            ),
        )

    assert not denied.ok, denied.notes
    assert denied.simulation_result_ref is None
    assert "program_graph_method_state_writes_not_applied" in denied.notes, denied.notes
    assert "method_execution_aborted" in denied.notes
    assert denied.method_execution_bundle_ref is not None
    failed_capture = validate_core_model_json_artifact(
        MethodExecutionBundle, store, denied.method_execution_bundle_ref
    )
    failed_methods = [row for row in failed_capture.occurrences if row.node_id == method_node_id]
    assert len(failed_methods) == 1
    assert failed_methods[0].status == "failed"
    (unavailable,) = failed_methods[0].output_slots
    assert unavailable.slot_id == "result"
    assert unavailable.status == "not_emitted"
    assert unavailable.output_ref is None
    assert unavailable.limitation == "method_invocation_not_completed"
    assert removed_writes == [f"{quarter[-2]}_tax"]

    # With the selected opening port, pre-dispatch reconciliation compares
    # the full registry identity before any execution result can be opened.
    wrong_profile = registry.bundle_ref.model_copy(update={"manifest_profile_sha256": None})
    with (
        tenant_scope(None, tenant_id=fabric_fixture.TENANT, cell_id=fabric_fixture.CELL),
        pytest.raises(ValueError, match=r"^foundry_input_bindings_semantic_execution_mismatch$"),
    ):
        execute_foundry(
            store,
            ExecuteRequest(
                exec_plan_ref=quarter_exec_plan_ref,
                input_bindings_ref=quarter_bindings_ref,
                registry_bundle_ref=wrong_profile,
                exec_config=FoundryExecConfig(seed=41, mode="dev", capture_env=True),
                return_selected_profile=True,
            ),
        )
