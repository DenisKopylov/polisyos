"""Public selected execution and cold replay for method-output inputs."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from polisyos.core.artifacts import validate_core_model_json_artifact
from polisyos.core.artifacts.canonical_profile import CoreJsonReadLimits
from polisyos.core.artifacts.manifest import InputRef, SchemaInfo, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.foundry import (
    ExecuteRequest,
    MethodExecutionBundle,
    MethodExecutionBundleRef,
    MethodOutputRef,
    ProgramEdge,
    ProgramGraph,
    SimulationResult,
    SimulationResultRef,
)
from polisyos.core.contracts.method_input import MethodOutputInputPortSource
from polisyos.foundry.data_plane.bindings import load_input_bindings
from polisyos.foundry.data_plane.method_output_values import (
    MethodOutputValueRefusal,
    read_selected_method_output_value,
    reconcile_method_output_consumption,
)
from polisyos.foundry.execute._internal import graph as execute_graph
from polisyos.foundry.execute._internal.graph import prepare_program_graph_method_calls
from polisyos.foundry.execute.api import (
    ExecutionSourceAdmissionRefusal,
    ExecutionSourceBoundedReadRefusal,
    admit_execution_source,
    admit_execution_source_bounded,
)
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.foundry.execute.executor import load_state_snapshot
from polisyos.foundry.methods.base import SlotType, Unit
from polisyos.foundry.methods.catalog.policy.accounting import PeriodFlowToStock
from polisyos.foundry.methods.registry import MethodRegistry
from tests._helpers.registered_derived_method_input import (
    materialize_registered_method_input_case,
)
from tests._helpers.selected_method_output_input import (
    CONSUMER_INPUT_ID,
    CONSUMER_NODE_ID,
    PRODUCER_NODE_ID,
    PRODUCER_OUTPUT_ID,
    SELECTED_METHOD_OUTPUT_CALLS,
    SelectedMethodOutputConsumer,
    SelectedMethodOutputFailingConsumer,
    SelectedMethodOutputProducer,
    build_selected_method_output_plan,
    persist_and_compile_selected_method_output_plan,
    prepare_selected_method_output_input_case,
)
from tests.integration.runtime.http.test_registered_sql_live_grant import (
    source_grant_env as source_grant_env,
)

_READ_LIMITS = CoreJsonReadLimits(
    max_bytes=16384,
    max_depth=24,
    max_elements=512,
    max_manifest_bytes=16384,
)


def _independent_value_sha256(value: Any) -> str:
    """Hash dtype, shape, and contiguous bytes independently of the producer."""
    array = np.asarray(value)
    digest = hashlib.sha256()
    digest.update(array.dtype.str.encode("ascii"))
    digest.update(json.dumps(array.shape, separators=(",", ":")).encode("ascii"))
    digest.update(array.tobytes(order="C"))
    return digest.hexdigest()


def _method_occurrence(bundle: MethodExecutionBundle, node_id: str):
    occurrences = [
        item
        for item in bundle.occurrences
        if item.node_kind == "method" and item.node_id == node_id
    ]
    assert len(occurrences) == 1
    return occurrences[0]


def _method_output_ref(occurrence, slot_id: str) -> MethodOutputRef:
    outputs = [item for item in occurrence.output_slots if item.slot_id == slot_id]
    assert len(outputs) == 1
    assert outputs[0].status == "captured"
    assert outputs[0].output_ref is not None
    return outputs[0].output_ref


def _input_capture(occurrence, slot_id: str):
    assert occurrence.dispatch is not None
    rows = [item for item in occurrence.dispatch.input_slot_values if item.slot_id == slot_id]
    assert len(rows) == 1
    assert rows[0].status == "captured"
    return rows[0]


def _execute_request(case, materialized) -> ExecuteRequest:
    return ExecuteRequest(
        exec_plan_ref=case.exec_plan_ref,
        registry_bundle_ref=case.registry_bundle_ref,
        input_bindings_ref=materialized.input_bindings_ref,
        return_selected_profile=True,
    )


def _persist_missing_consumption_replay(case, executed) -> SimulationResultRef:
    """Reprofile a real success with only its required transfer receipt removed."""
    assert executed.simulation_result_ref is not None
    assert executed.method_execution_bundle_ref is not None
    bundle_ref = executed.method_execution_bundle_ref
    bundle = validate_core_model_json_artifact(MethodExecutionBundle, case.store, bundle_ref)
    assert bundle.schema_version in {"1.3", "1.4"}
    assert bundle.method_output_consumptions
    partial_payload = bundle.model_dump(mode="python")
    partial_payload["method_output_consumptions"] = None
    partial_bundle = MethodExecutionBundle.model_validate(partial_payload)
    assert partial_bundle.schema_version == bundle.schema_version
    assert partial_bundle.method_output_consumptions is None
    bundle_manifest = case.store.get_manifest(bundle_ref)
    return _persist_method_execution_replay(
        case, executed, bundle_payload=partial_bundle, bundle_inputs=bundle_manifest.inputs
    )


def _persist_method_execution_replay(
    case,
    executed,
    *,
    bundle_payload: MethodExecutionBundle | dict[str, Any],
    bundle_inputs: Sequence[InputRef],
) -> SimulationResultRef:
    """Select a changed method bundle without changing selected result body bytes."""
    assert executed.simulation_result_ref is not None
    assert executed.method_execution_bundle_ref is not None
    schema_version = (
        bundle_payload.schema_version
        if isinstance(bundle_payload, MethodExecutionBundle)
        else bundle_payload["schema_version"]
    )
    selected_bundle = case.store.put_json(
        bundle_payload,
        PutOptions(
            kind=MethodExecutionBundle.ARTIFACT_KIND,
            media_type=MethodExecutionBundle.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=MethodExecutionBundle.ARTIFACT_SCHEMA_NAME,
                version=schema_version,
            ),
            inputs=list(bundle_inputs),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    selected_bundle_ref = MethodExecutionBundleRef.model_validate(
        selected_bundle.model_dump(mode="python")
    )

    simulation_ref = executed.simulation_result_ref
    simulation = validate_core_model_json_artifact(SimulationResult, case.store, simulation_ref)
    simulation_manifest = case.store.get_manifest(simulation_ref)
    method_edges = [item for item in simulation_manifest.inputs if item.role == "method_execution"]
    assert len(method_edges) == 1
    simulation_inputs = [
        (
            input_ref_from_artifact_ref(selected_bundle_ref, role="method_execution")
            if item.role == "method_execution"
            else item
        )
        for item in simulation_manifest.inputs
    ]
    reprofiled_simulation_ref = case.store.put_json(
        simulation.to_artifact_payload(),
        PutOptions(
            kind=SimulationResult.ARTIFACT_KIND,
            media_type=SimulationResult.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=SimulationResult.ARTIFACT_SCHEMA_NAME,
                version=simulation.schema_version,
            ),
            inputs=simulation_inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    selected_simulation_ref = SimulationResultRef.model_validate(
        reprofiled_simulation_ref.model_dump(mode="python")
    )
    assert selected_simulation_ref.artifact_id == simulation_ref.artifact_id
    assert selected_simulation_ref.manifest_profile_sha256 != simulation_ref.manifest_profile_sha256
    reprofiled_manifest = case.store.get_manifest(selected_simulation_ref)
    reprofiled_edges = [
        item for item in reprofiled_manifest.inputs if item.role == "method_execution"
    ]
    assert len(reprofiled_edges) == 1
    assert reprofiled_edges[0].artifact_id == selected_bundle_ref.artifact_id
    assert (
        reprofiled_edges[0].manifest_profile_sha256 == selected_bundle_ref.manifest_profile_sha256
    )
    return selected_simulation_ref


def _close_store(store: FileSystemCAS) -> None:
    close = getattr(store, "close", None)
    if callable(close):
        close()


def _reverse_method_transfer_order(bundle: MethodExecutionBundle) -> dict[str, Any]:
    """Reassign the exact two occurrences' positions and corresponding transfer IDs."""
    producer = _method_occurrence(bundle, PRODUCER_NODE_ID)
    consumer = _method_occurrence(bundle, CONSUMER_NODE_ID)
    assert producer.plan_index < consumer.plan_index
    new_positions = {
        producer.occurrence_id: consumer.plan_index,
        consumer.occurrence_id: producer.plan_index,
    }
    new_ids: dict[str, str] = {}
    payload = bundle.model_dump(mode="python")
    for row in payload["occurrences"]:
        original_id = row["occurrence_id"]
        if original_id in new_positions:
            row["plan_index"] = new_positions[original_id]
            new_id = f"{row['invocation_id']}:{row['plan_index']}:{row['node_id']}"
            row["occurrence_id"] = new_id
            new_ids[original_id] = new_id
    (transfer,) = payload["method_output_consumptions"]
    transfer["producer_occurrence_id"] = new_ids[producer.occurrence_id]
    transfer["consumer_occurrence_id"] = new_ids[consumer.occurrence_id]
    return payload


def _unregister_fixture_methods(extra_class: type[Any] | None = None) -> None:
    registry = MethodRegistry.get_instance()
    registry.unregister(SelectedMethodOutputProducer.signature.fqn)
    registry.unregister(SelectedMethodOutputConsumer.signature.fqn)
    if extra_class is not None:
        registry.unregister(extra_class.signature.fqn)
    registry.register(PeriodFlowToStock, override=True)


def _fresh_process_read(case, result_ref: SimulationResultRef) -> dict[str, Any]:
    """Reopen only persisted selected evidence in a new process and CAS reader."""
    product_root = Path(__file__).resolve().parents[4]
    source_root = product_root / "src"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(source_root)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    code = r"""
import hashlib
import json
import os
import sys
from io import BytesIO
from pathlib import Path
import numpy as np
from polisyos.core.artifacts import validate_core_model_json_artifact
from polisyos.core.artifacts.canonical_profile import CoreJsonReadLimits
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.foundry import (
    MethodExecutionBundle,
    ProgramEdge,
    ProgramGraph,
    SimulationResultRef,
)
from polisyos.foundry.data_plane.bindings import load_input_bindings
from polisyos.foundry.data_plane.method_output_values import (
    read_selected_method_output_value,
    reconcile_method_output_consumption,
)
from polisyos.foundry.execute import api as execute_api
from polisyos.foundry.data_plane import method_output_values
assert "tests._helpers.selected_method_output_input" not in sys.modules
source_root = Path(sys.argv[3]).resolve()
for module in (execute_api, method_output_values):
    assert Path(module.__file__).resolve().is_relative_to(source_root)
store = FileSystemCAS(sys.argv[1])
result_ref = SimulationResultRef.model_validate_json(sys.argv[2])
admitted = execute_api.admit_execution_source(store, result_ref)
manifest = store.get_manifest(result_ref)
edge = next(item for item in manifest.inputs if item.role == "method_execution")
bundle_ref = ArtifactRef(
    artifact_id=edge.artifact_id,
    manifest_profile_sha256=edge.manifest_profile_sha256,
    kind=MethodExecutionBundle.ARTIFACT_KIND,
    media_type="application/json",
)
bundle = validate_core_model_json_artifact(MethodExecutionBundle, store, bundle_ref)
graph = validate_core_model_json_artifact(
    ProgramGraph, store, admitted.basis.program_graph_ref
)
assert graph.schema_version == "0.3"
assert bundle.schema_version == "1.4"
producer, consumer = (
    next(item for item in bundle.occurrences if item.node_id == node_id)
    for node_id in ("flow.producer", "flow.consumer")
)
assert producer.status == consumer.status == "succeeded"
assert producer.dispatch is not None and consumer.dispatch is not None
assert producer.invocation_id == consumer.invocation_id
assert len(bundle.method_output_consumptions or ()) == 1
consumption, = bundle.method_output_consumptions
assert consumption.producer_invocation_id == producer.invocation_id
assert consumption.consumer_invocation_id == consumer.invocation_id
consumer_node = next(item for item in graph.nodes if item.node_id == "flow.consumer")
source = consumer_node.input_ports["incoming_flow"]
assert source.source_kind == "method_output"
assert source.producer_node_id == "flow.producer" and source.output_slot_id == "result"
selected_output = next(
    item for item in producer.output_slots if item.slot_id == "result"
)
summary_output = next(
    item for item in consumer.output_slots if item.slot_id == "summary"
)
assert selected_output.output_ref is not None and summary_output.output_ref is not None
limits = CoreJsonReadLimits(
    max_bytes=16384, max_depth=24, max_elements=512, max_manifest_bytes=16384
)
producer_value = read_selected_method_output_value(
    store, selected_output.output_ref, limits=limits
)
summary_value = read_selected_method_output_value(
    store, summary_output.output_ref, limits=limits
)
resolved = reconcile_method_output_consumption(
    program_graph_ref=admitted.basis.program_graph_ref,
    graph=graph,
    bundle=bundle,
    consumption=consumption,
    selected_output=producer_value,
)
bindings = load_input_bindings(store, admitted.basis.input_bindings_ref)
selected, = bindings.selected_method_inputs
npy_value = np.load(BytesIO(store.get_bytes(selected.npy_value_ref)), allow_pickle=False)
def digest(value):
    array = np.asarray(value)
    result = hashlib.sha256()
    result.update(array.dtype.str.encode("ascii"))
    result.update(json.dumps(array.shape, separators=(",", ":")).encode("ascii"))
    result.update(array.tobytes(order="C"))
    return result.hexdigest()
producer_argument, = (
    item for item in producer.dispatch.input_slot_values if item.slot_id == "period_flow"
)
consumer_argument, = (
    item for item in consumer.dispatch.input_slot_values if item.slot_id == "incoming_flow"
)
assert digest(npy_value) == selected.value_sha256 == producer_argument.value_sha256
assert digest(producer_value.value) == consumer_argument.value_sha256
assert consumption.consumer_argument_raw_bytes_sha256 == producer_value.payload.raw_bytes_sha256
assert consumption.producer_value_sha256 == producer_value.payload.value_sha256
assert resolved.dtype == np.dtype(np.float64) and resolved.shape == ()
assert float(producer_value.value) == -12000000000.0
assert float(summary_value.value) == -36000000000.0
assert graph.edges.count(
    ProgramEdge(src="flow.producer", dst="flow.consumer", relation="depends_on")
) == 1
print(json.dumps({
    "graph_version": graph.schema_version,
    "bundle_schema": bundle.schema_version,
    "consumptions": len(bundle.method_output_consumptions),
    "producer_input_sha256": digest(npy_value),
    "consumer_input_sha256": digest(producer_value.value),
    "producer_value": float(producer_value.value),
    "consumer_value": float(summary_value.value),
}))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            code,
            str(case.store_root),
            result_ref.model_dump_json(),
            str(source_root),
        ],
        cwd=product_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def _changed_consumer(*, change: str) -> type[Any]:
    """Build a real incompatible registered consumer signature for compiler refusal."""
    base = SelectedMethodOutputConsumer.signature.get_input_slot(CONSUMER_INPUT_ID)
    assert base is not None
    if change == "unit":
        changed_slot = replace(base, unit=Unit("currency", "EUR"))
    elif change == "shape":
        changed_slot = replace(base, slot_type=SlotType.VECTOR, shape=(1,))
    else:  # pragma: no cover - test parameter invariant
        raise ValueError("selected_method_output_bad_abi_change_invalid")
    signature = replace(
        SelectedMethodOutputConsumer.signature,
        name=f"consumer_bad_{change}",
        input_slots=frozenset({changed_slot}),
    )
    return type(
        f"SelectedMethodOutputConsumerBad{change.title()}",
        (SelectedMethodOutputConsumer,),
        {"signature": signature},
    )


def _two_chain_method_output_plan(*, second_consumer: type[Any] = SelectedMethodOutputConsumer):
    """Build two distinct producer-to-consumer chains in one selected plan."""
    from polisyos.core.contracts.execution_plan import ExecutionPlan

    base = build_selected_method_output_plan()
    producer, consumer = base.method_dag
    second_producer_id = "flow.producer.second"
    second_consumer_id = "flow.consumer.second"
    signature = second_consumer.signature
    second_producer = producer.model_copy(update={"node_id": second_producer_id})
    second_consumer_node = consumer.model_copy(
        update={
            "node_id": second_consumer_id,
            "method_fqn": signature.fqn,
            "method_version": signature.version,
            "backend": signature.execution_backend.value,
            "reads_slots": sorted(signature.input_slot_names),
            "writes_slots": sorted(signature.output_slot_names),
            "input_ports": {
                CONSUMER_INPUT_ID: MethodOutputInputPortSource(
                    source_kind="method_output",
                    producer_node_id=second_producer_id,
                    output_slot_id=PRODUCER_OUTPUT_ID,
                )
            },
        }
    )
    return ExecutionPlan(
        schema_version="1.2",
        plan_id="selected-method-output-two-chains",
        method_dag=[producer, second_producer, consumer, second_consumer_node],
    )


@pytest.mark.parametrize(
    ("producer_node_id", "output_slot_id"),
    [("missing.producer", PRODUCER_OUTPUT_ID), (PRODUCER_NODE_ID, "missing.output")],
)
def test_selected_compiler_refuses_missing_method_output_source(
    tmp_path, producer_node_id: str, output_slot_id: str
) -> None:
    case, _ = prepare_selected_method_output_input_case(tmp_path)
    try:
        plan = build_selected_method_output_plan(
            consumer_source=MethodOutputInputPortSource(
                source_kind="method_output",
                producer_node_id=producer_node_id,
                output_slot_id=output_slot_id,
            ),
            plan_id="selected-method-output-invalid-source",
        )
        compiled = persist_and_compile_selected_method_output_plan(case, plan)
        assert not compiled.ok
        assert compiled.exec_plan_ref is None
        assert not any(item.role == "program_graph" for item in compiled.derived_refs)
    finally:
        _unregister_fixture_methods()
        case.close()


@pytest.mark.parametrize("change", ["unit", "shape"])
def test_selected_compiler_refuses_method_output_abi_mismatch(tmp_path, change: str) -> None:
    case, _ = prepare_selected_method_output_input_case(tmp_path)
    registry = MethodRegistry.get_instance()
    changed_consumer = _changed_consumer(change=change)
    registry.register(changed_consumer, override=True)
    try:
        plan = build_selected_method_output_plan(
            consumer_class=changed_consumer,
            plan_id=f"selected-method-output-invalid-{change}",
        )
        compiled = persist_and_compile_selected_method_output_plan(case, plan)
        assert not compiled.ok
        assert compiled.exec_plan_ref is None
        assert not any(item.role == "program_graph" for item in compiled.derived_refs)
    finally:
        _unregister_fixture_methods(changed_consumer)
        case.close()


def test_two_method_output_chains_execute_and_unit_mismatch_blocks_plan(tmp_path) -> None:
    """Bind two chains, then refuse the same plan when one handoff changes unit."""
    SELECTED_METHOD_OUTPUT_CALLS.clear()
    case, metadata = prepare_selected_method_output_input_case(tmp_path)
    registry = MethodRegistry.get_instance()
    incompatible_consumer = _changed_consumer(change="unit")
    registry.register(incompatible_consumer, override=True)
    try:
        valid = persist_and_compile_selected_method_output_plan(
            case, _two_chain_method_output_plan()
        )
        assert valid.ok and valid.exec_plan_ref is not None, valid.notes
        graph_refs = tuple(item.ref for item in valid.derived_refs if item.role == "program_graph")
        assert len(graph_refs) == 1 and valid.compile_report_ref is not None
        two_chain_case = replace(
            case,
            exec_plan_ref=valid.exec_plan_ref,
            program_graph_ref=graph_refs[0],
            compile_report_ref=valid.compile_report_ref,
        )
        materialized = materialize_registered_method_input_case(
            two_chain_case,
            metadata,
            ratio_value=Decimal("-0.03"),
            denominator_value=Decimal("200000000000"),
        )

        executed = execute_foundry(
            two_chain_case.store, _execute_request(two_chain_case, materialized)
        )
        assert executed.ok and executed.method_execution_bundle_ref is not None, executed.notes
        bundle = validate_core_model_json_artifact(
            MethodExecutionBundle, two_chain_case.store, executed.method_execution_bundle_ref
        )
        consumptions = bundle.method_output_consumptions
        assert consumptions is not None and len(consumptions) == 2
        assert {
            (item.producer_node_id, item.consumer_node_id, item.consumer_input_slot_id)
            for item in consumptions
        } == {
            ("flow.producer", "flow.consumer", CONSUMER_INPUT_ID),
            ("flow.producer.second", "flow.consumer.second", CONSUMER_INPUT_ID),
        }
        for consumer_id in ("flow.consumer", "flow.consumer.second"):
            consumer = _method_occurrence(bundle, consumer_id)
            assert consumer.status == "succeeded"
            assert (
                float(
                    read_selected_method_output_value(
                        two_chain_case.store,
                        _method_output_ref(consumer, "summary"),
                        limits=_READ_LIMITS,
                    ).value
                )
                == -36_000_000_000.0
            )
        assert SELECTED_METHOD_OUTPUT_CALLS.count(("producer", -6_000_000_000.0)) == 2
        assert SELECTED_METHOD_OUTPUT_CALLS.count(("consumer", -12_000_000_000.0)) == 2

        SELECTED_METHOD_OUTPUT_CALLS.clear()
        mismatched = persist_and_compile_selected_method_output_plan(
            two_chain_case, _two_chain_method_output_plan(second_consumer=incompatible_consumer)
        )
        assert not mismatched.ok
        assert mismatched.exec_plan_ref is None
        assert not any(item.role == "program_graph" for item in mismatched.derived_refs)
        assert SELECTED_METHOD_OUTPUT_CALLS == []
    finally:
        registry.unregister(incompatible_consumer.signature.fqn)
        _unregister_fixture_methods()
        case.close()


def test_selected_method_output_reaches_consumer_and_cold_reader(tmp_path, monkeypatch) -> None:
    SELECTED_METHOD_OUTPUT_CALLS.clear()
    case, metadata = prepare_selected_method_output_input_case(tmp_path)
    try:
        materialized = materialize_registered_method_input_case(
            case,
            metadata,
            ratio_value=Decimal("-0.03"),
            denominator_value=Decimal("200000000000"),
        )
        bindings = load_input_bindings(case.store, materialized.input_bindings_ref)
        assert bindings.schema_version == "1.4"
        (selected,) = bindings.selected_method_inputs
        selected_bytes = case.store.get_bytes(selected.npy_value_ref)
        source_array = np.load(BytesIO(selected_bytes), allow_pickle=False)
        assert source_array.dtype == np.dtype(np.float64) and source_array.shape == ()
        assert float(source_array) == -6_000_000_000.0
        source_digest = _independent_value_sha256(source_array)
        assert source_digest == selected.value_sha256

        assert bindings.bound_state_snapshot_ref is not None
        base_state = load_state_snapshot(
            case.store,
            snapshot_ref=bindings.bound_state_snapshot_ref,
        )
        held_preparations: list[str] = []

        def unexpected_held_preparation(*, node, **kwargs):
            held_preparations.append(node.node_id)
            raise AssertionError("prospective method-output intent prepared a held call")

        with monkeypatch.context() as patch:
            patch.setattr(
                execute_graph,
                "_prepare_method_call_observation",
                unexpected_held_preparation,
            )
            with pytest.raises(
                ValueError,
                match=r"^program_graph_method_output_intent_not_established$",
            ):
                prepare_program_graph_method_calls(
                    case.store,
                    program_ref=case.program_graph_ref,
                    exec_plan_ref=case.exec_plan_ref,
                    registry_bundle_ref=case.registry_bundle_ref,
                    input_bindings_ref=materialized.input_bindings_ref,
                    base_state=base_state,
                    steps=(0,),
                )
        assert held_preparations == []
        assert SELECTED_METHOD_OUTPUT_CALLS == []

        graph = validate_core_model_json_artifact(ProgramGraph, case.store, case.program_graph_ref)
        assert graph.schema_version == "0.3"
        producer_node = next(item for item in graph.nodes if item.node_id == PRODUCER_NODE_ID)
        consumer_node = next(item for item in graph.nodes if item.node_id == CONSUMER_NODE_ID)
        assert producer_node.inputs == ["period_flow"] and producer_node.outputs == []
        assert consumer_node.inputs == [] and consumer_node.outputs == []
        assert consumer_node.input_ports is not None
        assert consumer_node.input_ports[CONSUMER_INPUT_ID] == MethodOutputInputPortSource(
            source_kind="method_output",
            producer_node_id=PRODUCER_NODE_ID,
            output_slot_id=PRODUCER_OUTPUT_ID,
        )
        assert (
            graph.edges.count(
                ProgramEdge(src=PRODUCER_NODE_ID, dst=CONSUMER_NODE_ID, relation="depends_on")
            )
            == 1
        )

        executed = execute_foundry(case.store, _execute_request(case, materialized))
        assert executed.ok and executed.simulation_result_ref is not None, executed.notes
        assert executed.method_execution_bundle_ref is not None
        bundle = validate_core_model_json_artifact(
            MethodExecutionBundle,
            case.store,
            executed.method_execution_bundle_ref,
        )
        assert bundle.schema_version == "1.4"
        assert bundle.runtime_schedules
        assert bundle.method_output_consumptions is not None
        (consumption,) = bundle.method_output_consumptions
        assert consumption.producer_node_id == PRODUCER_NODE_ID
        assert consumption.consumer_node_id == CONSUMER_NODE_ID
        assert consumption.consumer_input_slot_id == CONSUMER_INPUT_ID
        producer = _method_occurrence(bundle, PRODUCER_NODE_ID)
        consumer = _method_occurrence(bundle, CONSUMER_NODE_ID)
        assert producer.status == consumer.status == "succeeded"
        assert producer.invocation_id == consumer.invocation_id
        assert producer.dispatch is not None and consumer.dispatch is not None
        assert producer.dispatch.step == consumer.dispatch.step
        assert consumption.producer_invocation_id == producer.invocation_id
        assert consumption.consumer_invocation_id == consumer.invocation_id

        producer_argument = _input_capture(producer, "period_flow")
        consumer_argument = _input_capture(consumer, CONSUMER_INPUT_ID)
        assert producer_argument.value_sha256 == source_digest
        assert producer_argument.runtime_dtype == np.dtype(np.float64).str
        assert producer_argument.runtime_shape == ()

        producer_output = read_selected_method_output_value(
            case.store,
            _method_output_ref(producer, PRODUCER_OUTPUT_ID),
            limits=_READ_LIMITS,
        )
        summary_output = read_selected_method_output_value(
            case.store,
            _method_output_ref(consumer, "summary"),
            limits=_READ_LIMITS,
        )
        producer_digest = _independent_value_sha256(producer_output.value)
        summary_digest = _independent_value_sha256(summary_output.value)
        assert producer_output.value.dtype == np.dtype(np.float64)
        assert producer_output.value.shape == ()
        assert float(producer_output.value) == -12_000_000_000.0
        assert float(summary_output.value) == -36_000_000_000.0
        assert consumer_argument.value_sha256 == producer_digest
        assert consumer_argument.runtime_dtype == np.dtype(np.float64).str
        assert consumer_argument.runtime_shape == ()
        assert consumption.producer_value_sha256 == producer_digest
        assert consumption.consumer_argument_value_sha256 == producer_digest
        assert (
            consumption.producer_raw_bytes_sha256
            == hashlib.sha256(bytes.fromhex(producer_output.payload.raw_bytes_hex)).hexdigest()
        )
        assert consumption.consumer_argument_raw_bytes_sha256 == (
            consumption.producer_raw_bytes_sha256
        )
        assert summary_output.payload.value_sha256 == summary_digest
        assert SELECTED_METHOD_OUTPUT_CALLS == [
            ("producer", -6_000_000_000.0),
            ("consumer", -12_000_000_000.0),
        ]

        fresh = FileSystemCAS(case.store_root)
        try:
            admitted = admit_execution_source(fresh, executed.simulation_result_ref)
            cold_bundle = validate_core_model_json_artifact(
                MethodExecutionBundle,
                fresh,
                executed.method_execution_bundle_ref,
            )
            cold_graph = validate_core_model_json_artifact(
                ProgramGraph,
                fresh,
                admitted.basis.program_graph_ref,
            )
            (cold_consumption,) = cold_bundle.method_output_consumptions or ()
            cold_producer = _method_occurrence(cold_bundle, PRODUCER_NODE_ID)
            cold_output = read_selected_method_output_value(
                fresh,
                _method_output_ref(cold_producer, PRODUCER_OUTPUT_ID),
                limits=_READ_LIMITS,
            )
            resolved = reconcile_method_output_consumption(
                program_graph_ref=admitted.basis.program_graph_ref,
                graph=cold_graph,
                bundle=cold_bundle,
                consumption=cold_consumption,
                selected_output=cold_output,
            )
            assert _independent_value_sha256(resolved) == producer_digest
        finally:
            _close_store(fresh)

        fresh_summary = _fresh_process_read(case, executed.simulation_result_ref)
        assert fresh_summary == {
            "graph_version": "0.3",
            "bundle_schema": "1.4",
            "consumptions": 1,
            "producer_input_sha256": source_digest,
            "consumer_input_sha256": producer_digest,
            "producer_value": -12_000_000_000.0,
            "consumer_value": -36_000_000_000.0,
        }
        from tests.integration.core_runtime.test_retained_registered_sql_semantic_bounded_execution import (
            _bounded_reader,
        )

        read_only = FileSystemCAS.open_existing_read_only(case.store_root)
        boundary, bounded, _ = _bounded_reader(read_only)
        with pytest.raises(
            ExecutionSourceAdmissionRefusal,
            match=r"^execution_source_method_dataflow_bounded_replay_not_established$",
        ):
            admit_execution_source_bounded(boundary, executed.simulation_result_ref, reader=bounded)

        calls_before_partial = tuple(SELECTED_METHOD_OUTPUT_CALLS)
        partial_result_ref = _persist_missing_consumption_replay(case, executed)
        partial_reader = FileSystemCAS(case.store_root)
        try:
            with pytest.raises(ExecutionSourceAdmissionRefusal) as partial_refusal:
                admit_execution_source(partial_reader, partial_result_ref)
            assert (
                partial_refusal.value.reason
                == "execution_source_method_dataflow_consumption_inventory_mismatch"
            )
        finally:
            _close_store(partial_reader)
        assert tuple(SELECTED_METHOD_OUTPUT_CALLS) == calls_before_partial

        # Remove only the actual output blob, then restore it without rerunning either method.
        calls_before_removal = tuple(SELECTED_METHOD_OUTPUT_CALLS)
        output_ref = _method_output_ref(producer, PRODUCER_OUTPUT_ID)
        blob_path, _ = case.store._paths(output_ref.artifact_id)
        original_mode = stat.S_IMODE(blob_path.stat().st_mode)
        original_blob = blob_path.read_bytes()
        blob_path.unlink()
        missing_reader = None
        try:
            missing_reader = FileSystemCAS(case.store_root)
            with pytest.raises(MethodOutputValueRefusal, match="selected_payload_unavailable"):
                read_selected_method_output_value(
                    missing_reader,
                    output_ref,
                    limits=_READ_LIMITS,
                )
            with pytest.raises(
                FileNotFoundError, match=str(output_ref.artifact_id).removeprefix("sha256:")
            ):
                admit_execution_source(missing_reader, executed.simulation_result_ref)
        finally:
            if missing_reader is not None:
                _close_store(missing_reader)
            blob_path.write_bytes(original_blob)
            blob_path.chmod(original_mode)

        restored_reader = FileSystemCAS(case.store_root)
        try:
            restored = read_selected_method_output_value(
                restored_reader,
                output_ref,
                limits=_READ_LIMITS,
            )
            assert _independent_value_sha256(restored.value) == producer_digest
            restored_admission = admit_execution_source(
                restored_reader,
                executed.simulation_result_ref,
            )
            assert restored_admission.basis == admitted.basis
        finally:
            _close_store(restored_reader)
        assert tuple(SELECTED_METHOD_OUTPUT_CALLS) == calls_before_removal
    finally:
        _unregister_fixture_methods()
        case.close()


def test_failed_consumer_retains_actual_method_output_attempt(tmp_path) -> None:
    SELECTED_METHOD_OUTPUT_CALLS.clear()
    case, metadata = prepare_selected_method_output_input_case(
        tmp_path,
        consumer_class=SelectedMethodOutputFailingConsumer,
    )
    try:
        materialized = materialize_registered_method_input_case(
            case,
            metadata,
            ratio_value=Decimal("-0.03"),
            denominator_value=Decimal("200000000000"),
        )
        executed = execute_foundry(case.store, _execute_request(case, materialized))
        assert not executed.ok
        assert executed.simulation_result_ref is None
        assert executed.method_execution_bundle_ref is not None

        bundle = validate_core_model_json_artifact(
            MethodExecutionBundle,
            case.store,
            executed.method_execution_bundle_ref,
        )
        assert bundle.schema_version == "1.4"
        assert bundle.runtime_schedules
        producer = _method_occurrence(bundle, PRODUCER_NODE_ID)
        consumer = _method_occurrence(bundle, CONSUMER_NODE_ID)
        assert producer.status == "succeeded"
        assert producer.dispatch is not None and producer.dispatch.outcome == "succeeded"
        assert consumer.status == "failed"
        assert consumer.dispatch is not None and consumer.dispatch.outcome == "failed"
        assert consumer.invocation_id == producer.invocation_id
        assert consumer.plan_index > producer.plan_index
        assert producer.dispatch.step == consumer.dispatch.step

        output = read_selected_method_output_value(
            case.store,
            _method_output_ref(producer, PRODUCER_OUTPUT_ID),
            limits=_READ_LIMITS,
        )
        output_digest = _independent_value_sha256(output.value)
        assert output.value.dtype == np.dtype(np.float64)
        assert output.value.shape == ()
        assert float(output.value) == -12_000_000_000.0
        argument = _input_capture(consumer, CONSUMER_INPUT_ID)
        assert argument.runtime_dtype == np.dtype(np.float64).str
        assert argument.runtime_shape == ()
        assert argument.value_sha256 == output_digest

        assert bundle.method_output_consumptions is not None
        (attempt,) = bundle.method_output_consumptions
        assert attempt.producer_occurrence_id == producer.occurrence_id
        assert attempt.consumer_occurrence_id == consumer.occurrence_id
        assert attempt.producer_output_slot_id == PRODUCER_OUTPUT_ID
        assert attempt.consumer_input_slot_id == CONSUMER_INPUT_ID
        assert attempt.producer_value_sha256 == output_digest
        assert attempt.consumer_argument_value_sha256 == output_digest
        assert attempt.producer_raw_bytes_sha256 == output.payload.raw_bytes_sha256
        assert attempt.consumer_argument_raw_bytes_sha256 == output.payload.raw_bytes_sha256
        assert SELECTED_METHOD_OUTPUT_CALLS == [
            ("producer", -6_000_000_000.0),
            ("consumer_failed", -12_000_000_000.0),
        ]
    finally:
        _unregister_fixture_methods(SelectedMethodOutputFailingConsumer)
        case.close()


class _SQLStockProducer(SelectedMethodOutputProducer):
    """Apply the declared multiplier to the selected treasury stock."""

    signature = replace(
        SelectedMethodOutputProducer.signature,
        name="sql_stock_producer",
        input_slots=frozenset(
            {
                replace(
                    next(iter(SelectedMethodOutputProducer.signature.input_slots)),
                    name="opening_stock",
                    description="Candidate opening treasury stock in USD.",
                )
            }
        ),
        output_slots=frozenset(
            {
                replace(
                    next(iter(SelectedMethodOutputProducer.signature.output_slots)),
                    description="Projected treasury stock in USD after the synthetic multiplier.",
                )
            }
        ),
    )
    metadata = replace(
        SelectedMethodOutputProducer.metadata,
        description="Apply a synthetic multiplier to the opening treasury stock.",
        tags=frozenset({"accounting", "synthetic"}),
        equations={"result": "opening_stock * 2"},
        when_to_use="",
        when_not_to_use="",
    )

    @staticmethod
    def pure_step(state, params):
        assert set(state) == {"opening_stock"}
        stock = np.asarray(state["opening_stock"])
        assert stock.shape == ()
        value = float(stock.item())
        SELECTED_METHOD_OUTPUT_CALLS.append(("producer", value))
        return {"result": np.float64(value * 2)}


class _SQLStockConsumer(SelectedMethodOutputConsumer):
    """Consume only the earlier projected treasury stock."""

    signature = replace(
        SelectedMethodOutputConsumer.signature,
        name="sql_stock_consumer",
        input_slots=frozenset(
            {
                replace(
                    next(iter(SelectedMethodOutputConsumer.signature.input_slots)),
                    name="projected_stock",
                    description="Selected projected treasury stock in USD.",
                )
            }
        ),
        output_slots=frozenset(
            {
                replace(
                    next(iter(SelectedMethodOutputConsumer.signature.output_slots)),
                    description="Synthetic projected stock summary in USD.",
                )
            }
        ),
    )
    metadata = replace(
        SelectedMethodOutputConsumer.metadata,
        description="Scale the selected projected treasury stock in the second method.",
        tags=frozenset({"accounting", "synthetic"}),
        equations={"summary": "projected_stock * 3"},
        when_to_use="",
        when_not_to_use="",
    )

    @staticmethod
    def pure_step(state, params):
        assert set(state) == {"projected_stock"}
        selected = np.asarray(state["projected_stock"])
        assert selected.shape == () and selected.dtype == np.dtype(np.float64)
        value = float(selected.item())
        SELECTED_METHOD_OUTPUT_CALLS.append(("consumer", value))
        return {"summary": np.float64(value * 3)}


@pytest.mark.integration
def test_sql_state_backed_method_output_is_admitted_with_shared_read_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_grant_env,  # noqa: F811 - pytest injects the imported fixture.
) -> None:
    """Reopen actual SQL bindings and a selected method transfer on one bounded reader."""
    from polisyos.core.artifacts import ArtifactRef
    from polisyos.core.contracts.decision_validity import RegisteredSQLAdmissionBinding
    from polisyos.core.contracts.execution_plan import ExecutionPlan, MethodDagNode
    from polisyos.core.contracts.foundry import FoundryInputBindingRule
    from polisyos.core.contracts.method_input import RegistrySlotInputPortSource
    from polisyos.core.contracts.model_input_requirements import (
        load_program_graph_input_interface,
    )
    from polisyos.core.contracts.semantic_input_binding import (
        ResolvedInputBindingManifest,
        ResolvedMeasurementInput,
        persist_resolved_input_binding_manifest,
    )
    from polisyos.core.security import tenant_scope
    from polisyos.data_forge import read_api
    from polisyos.foundry.data_plane.bindings import build_input_bindings
    from tests._helpers.control_worker import stop_embedded_control_worker
    from tests._helpers.program_graph_tax_subsidy_input import (
        prepare_program_graph_tax_subsidy_input_case,
    )
    from tests.integration.core_runtime.test_registered_sql_semantic_bindings import (
        _calendar_year_stock_declaration,
        _selected_ref,
    )
    from tests.integration.core_runtime.test_retained_registered_sql_semantic_bounded_execution import (
        _assert_bounded_owner_usage,
        _bounded_reader,
    )
    from tests.integration.runtime.http.test_registered_sql_live_grant import CELL, TENANT, _post
    from tests.unit.runtime.quality.test_model_input_requirements import (
        _context,
        _interface,
        _preflight,
    )

    _, _, client, token, command, _ = source_grant_env
    container = client.app.state.runtime_container
    stop_embedded_control_worker(container.control_service)
    headers = {"Authorization": f"Bearer {token}", "X-Tenant-ID": TENANT}
    registration = client.post(
        "/api/v1/control/registered-sql/registrations",
        headers=headers,
        json={"slot_id": "source-a", "event_id": "source-genesis-a"},
    )
    assert registration.status_code == 200, registration.text
    accepted = _post(
        client,
        token,
        {**command, "expected_predecessor": registration.json()["registration"]["event_ref"]},
    )
    assert accepted.status_code == 200, accepted.text
    admission_ref = ArtifactRef.model_validate(accepted.json()["binding_ref"])
    store = container.runtime_api_context.store
    registry = MethodRegistry.get_instance()
    registry.register(_SQLStockProducer, override=True)
    registry.register(_SQLStockConsumer, override=True)
    SELECTED_METHOD_OUTPUT_CALLS.clear()
    try:
        with tenant_scope(None, tenant_id=TENANT, cell_id=CELL):
            admission = validate_core_model_json_artifact(
                RegisteredSQLAdmissionBinding, store, admission_ref
            )
            snapshot_ref = admission.materialization.snapshot_ref
            base = prepare_program_graph_tax_subsidy_input_case(
                tmp_path / "program",
                opening_balance_usd=None,
                subsidy_targets=(),
                model_input_port_declaration_builder=_calendar_year_stock_declaration,
                store=store,
            )
            producer = _SQLStockProducer.signature
            consumer = _SQLStockConsumer.signature
            plan = ExecutionPlan(
                schema_version="1.2",
                plan_id="sql-state-backed-output",
                method_dag=[
                    MethodDagNode(
                        node_id=PRODUCER_NODE_ID,
                        method_fqn=producer.fqn,
                        method_version=producer.version,
                        backend=producer.execution_backend.value,
                        params={},
                        reads_slots=["opening_stock"],
                        writes_slots=["result"],
                        state_writes=[],
                        input_ports={
                            "opening_stock": RegistrySlotInputPortSource(
                                source_kind="registry_slot", slot_id="government.balance"
                            )
                        },
                    ),
                    MethodDagNode(
                        node_id=CONSUMER_NODE_ID,
                        method_fqn=consumer.fqn,
                        method_version=consumer.version,
                        backend=consumer.execution_backend.value,
                        params={},
                        reads_slots=["projected_stock"],
                        writes_slots=["summary"],
                        state_writes=[],
                        input_ports={
                            "projected_stock": MethodOutputInputPortSource(
                                source_kind="method_output",
                                producer_node_id=PRODUCER_NODE_ID,
                                output_slot_id="result",
                            )
                        },
                    ),
                ],
            )
            compiled = persist_and_compile_selected_method_output_plan(base, plan)
            assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
            (graph_ref,) = tuple(
                row.ref for row in compiled.derived_refs if row.role == "program_graph"
            )
            previous = build_input_bindings(
                store,
                data_snapshot_ref=snapshot_ref,
                registry_bundle_ref=base.registry_bundle_ref,
                rules=[
                    FoundryInputBindingRule(
                        binding_id="predecessor-baseline",
                        source_path="baseline",
                        target_slot_id="agents.income",
                    )
                ],
                registered_sql_admission_ref=admission_ref,
                return_selected_profile=True,
            )
            case = replace(
                base,
                data_snapshot_ref=snapshot_ref,
                input_bindings_ref=previous.input_bindings_ref,
                bound_state_snapshot_ref=previous.bound_state_snapshot_ref,
                program_graph_ref=graph_ref,
                exec_plan_ref=compiled.exec_plan_ref,
            )
            interface_ref = _interface(case)
            (port,) = load_program_graph_input_interface(store, interface_ref).ports
            preflight = _preflight(case, interface_ref, _context(case), steps=(0,))
            (obligation_ref,) = preflight.obligation_refs
            assert preflight.supplied_initial_slots == ()

            rule = FoundryInputBindingRule(
                binding_id="stock", source_path="0.scenario", target_slot_id="government.balance"
            )
            occurrence_ref = read_api.catalog.materialize_registered_sql_measurement_occurrence(
                store,
                registered_sql_admission_ref=admission_ref,
                source_path=rule.source_path,
                source_definition_ref=port.semantic_definition_ref,
                source_representation_ref=port.representation_ref,
                source_scope=port.scope,
                declared_release="fixture:sql-state-backed-method-output",
                read_limits=replace(_READ_LIMITS, max_depth=32, max_elements=10_000),
            )
            correspondence = read_api.catalog.assess_selected_measurement_to_model_candidate(
                store,
                occurrence_ref=occurrence_ref,
                source_definition_ref=port.semantic_definition_ref,
                source_representation_ref=port.representation_ref,
                model_interface_ref=_selected_ref(interface_ref),
                port_id=port.port_id,
            )
            assert correspondence.status == "candidate"
            assert correspondence.correspondence_basis_ref is not None
            selected = persist_resolved_input_binding_manifest(
                store,
                ResolvedInputBindingManifest(
                    data_snapshot_ref=_selected_ref(snapshot_ref),
                    model_input_obligation_set_ref=_selected_ref(preflight.obligation_set_ref),
                    measurements=(
                        ResolvedMeasurementInput(
                            binding_id=rule.binding_id,
                            model_input_obligation_ref=_selected_ref(obligation_ref),
                            selected_occurrence_ref=occurrence_ref,
                            correspondence_ref=correspondence.correspondence_basis_ref,
                            source_path=rule.source_path,
                        ),
                    ),
                ),
            )
            binding = build_input_bindings(
                store,
                data_snapshot_ref=snapshot_ref,
                registry_bundle_ref=base.registry_bundle_ref,
                rules=[rule],
                registered_sql_admission_ref=admission_ref,
                resolved_binding_manifest_ref=selected,
                return_selected_profile=True,
            )
            assert load_input_bindings(store, binding.input_bindings_ref).schema_version == "1.3"
            executed = execute_foundry(store, _execute_request(case, binding))
            assert executed.ok, executed.notes
            assert executed.simulation_result_ref is not None
            assert executed.method_execution_bundle_ref is not None
            bundle = validate_core_model_json_artifact(
                MethodExecutionBundle, store, executed.method_execution_bundle_ref
            )
            assert bundle.schema_version == "1.4"
            assert bundle.runtime_schedules
            (transfer,) = bundle.method_output_consumptions or ()
            assert transfer.producer_node_id == PRODUCER_NODE_ID
            assert transfer.consumer_node_id == CONSUMER_NODE_ID
            assert SELECTED_METHOD_OUTPUT_CALLS == [("producer", 11.0), ("consumer", 22.0)]

            fresh = FileSystemCAS.open_existing_read_only(store.root)
            boundary, reader, budget = _bounded_reader(fresh)
            selected_output = transfer.producer_output_ref
            output_read_offsets: list[int] = []
            open_member = type(boundary).open_member_bounded

            def observe_selected_output(receipts, artifact_id, member, **limits):
                if receipts is boundary and artifact_id.artifact_id == selected_output.artifact_id:
                    assert (
                        artifact_id.manifest_profile_sha256
                        == selected_output.manifest_profile_sha256
                    )
                    output_read_offsets.append(boundary.observed_receipt_bytes)
                return open_member(receipts, artifact_id, member, **limits)

            with monkeypatch.context() as observed:
                observed.setattr(type(boundary), "open_member_bounded", observe_selected_output)
                admitted = admit_execution_source_bounded(
                    boundary, executed.simulation_result_ref, reader=reader
                )
            assert admitted.mode == "single_step_basis"
            assert admitted.basis is not None
            assert admitted.basis.registered_sql_admission_ref == admission_ref
            _assert_bounded_owner_usage(boundary, reader, budget, admitted)
            assert output_read_offsets
            cut = output_read_offsets[0] + 1
            assert cut < budget.observed_execution_source_bytes
            limited_boundary, limited_reader, limited_budget = _bounded_reader(fresh, max_bytes=cut)
            with pytest.raises(ExecutionSourceBoundedReadRefusal) as budget_refusal:
                admit_execution_source_bounded(
                    limited_boundary, executed.simulation_result_ref, reader=limited_reader
                )
            assert budget_refusal.value.limit_bytes == cut
            assert limited_budget.observed_execution_source_bytes <= cut
            assert len(limited_reader.semantic_views) == 1

            bundle_manifest = store.get_manifest(executed.method_execution_bundle_ref)
            output_role = f"method_output:{transfer.producer_occurrence_id}:{PRODUCER_OUTPUT_ID}"
            (output_edge,) = tuple(row for row in bundle_manifest.inputs if row.role == output_role)
            assert output_edge.manifest_profile_sha256 == selected_output.manifest_profile_sha256
            profileless = _persist_method_execution_replay(
                case,
                executed,
                bundle_payload=bundle,
                bundle_inputs=[
                    row.model_copy(update={"manifest_profile_sha256": None})
                    if row == output_edge
                    else row
                    for row in bundle_manifest.inputs
                ],
            )
            boundary, reader, _ = _bounded_reader(fresh)
            with pytest.raises(
                ExecutionSourceAdmissionRefusal,
                match=r"^execution_source_edge_profile_missing:method_output:",
            ):
                admit_execution_source_bounded(boundary, profileless, reader=reader)

            misordered_payload = _reverse_method_transfer_order(bundle)
            assert misordered_payload["schema_version"] == "1.4"
            misordered_current = _persist_method_execution_replay(
                case,
                executed,
                bundle_payload=misordered_payload,
                bundle_inputs=bundle_manifest.inputs,
            )
            boundary, reader, _ = _bounded_reader(fresh)
            with pytest.raises(
                ValueError, match="method_execution_runtime_schedule_occurrence_mismatch"
            ):
                admit_execution_source_bounded(boundary, misordered_current, reader=reader)

            # Keep the negative control on the 1.3 compatibility surface so
            # the stale transfer is the deciding refusal, independent of the
            # newer runtime-schedule evidence in this 1.4 execution.
            misordered_payload["schema_version"] = "1.3"
            misordered_payload["runtime_schedules"] = ()
            misordered = _persist_method_execution_replay(
                case,
                executed,
                bundle_payload=misordered_payload,
                bundle_inputs=bundle_manifest.inputs,
            )
            boundary, reader, _ = _bounded_reader(fresh)
            with pytest.raises(
                ValueError, match="method_execution_bundle_output_consumption_occurrence_mismatch"
            ):
                admit_execution_source_bounded(boundary, misordered, reader=reader)

            assert SELECTED_METHOD_OUTPUT_CALLS == [("producer", 11.0), ("consumer", 22.0)]
    finally:
        _unregister_fixture_methods(_SQLStockProducer)
        registry.unregister(_SQLStockConsumer.signature.fqn)
