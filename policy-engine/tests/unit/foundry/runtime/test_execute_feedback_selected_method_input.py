"""Candidate fixed-point execution over one immutable selected monetary input."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import ClassVar

import numpy as np
import pytest

from polisyos.core.artifacts import input_ref_from_artifact_ref, validate_core_model_json_artifact
from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.foundry import (
    FeedbackConfig,
    FeedbackConfigRef,
    FeedbackConvergenceCertificate,
    FeedbackIterationRecord,
    FeedbackJacobianDiagnostics,
    FeedbackResultRef,
    FeedbackSolverConfig,
    FeedbackSolveResult,
    FeedbackTrace,
    FeedbackTraceRef,
    FoundryExecutionInputBasis,
    FoundryExecutionInputBasisRef,
    FoundryInputBindings,
    FoundryInputBindingsRef,
    SimulationResult,
    SimulationResultRef,
    StateDelta,
)
from polisyos.foundry.data_plane.bindings import load_input_bindings
from polisyos.foundry.execute.api import admit_execution_source
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.foundry.methods.backends.dispatch import MethodDispatcher
from polisyos.foundry.methods.base import (
    MethodMetadata,
    MethodPatchTargetContract,
    MethodSignature,
    SideEffectProfile,
    SlotSpec,
    SlotType,
)
from polisyos.foundry.methods.catalog.policy.accounting import PeriodFlowToStock
from polisyos.foundry.methods.registry import MethodRegistry
from polisyos.foundry.methods.types.units import Units
from tests._helpers.derived_selected_method_input import materialize_selected_method_input_case
from tests._helpers.selected_method_input import prepare_selected_method_input_case
from tests.unit.foundry.data_plane.test_selected_method_input_bindings import _removed_blob


class _RetainedPeriodFlowMap:
    """Synthetic candidate map: retain half the aggregate stock, then add flow."""

    signature: ClassVar[MethodSignature] = replace(
        PeriodFlowToStock.signature,
        namespace="tests.selected_input_feedback",
        name="retained_period_flow_map",
        input_slots=frozenset(
            {
                *PeriodFlowToStock.signature.input_slots,
                SlotSpec(
                    name="government.balance",
                    slot_type=SlotType.SCALAR,
                    unit=Units.USD,
                    description="Model-declared accumulated stock before this candidate step.",
                ),
            }
        ),
        patch_targets=(
            MethodPatchTargetContract(
                target_parameter="target_slot",
                source_input="period_flow",
            ),
        ),
    )
    metadata: ClassVar[MethodMetadata] = replace(
        PeriodFlowToStock.metadata,
        description=(
            "Synthetic candidate map for exercising a model-declared fixed point over an "
            "annual monetary flow and an accumulated stock."
        ),
        equations={"stock_end": "0.5 * stock_start + period_flow"},
        assumptions={
            "empirical_status": "not_established",
            "authority": "candidate arithmetic only; no publication authority",
            "target_semantics": (
                "The fixture's government.balance is an accumulated model stock, not cash on hand."
            ),
            "flow_semantics": (
                "period_flow is one selected annual period total; no time multiplier is applied."
            ),
        },
        side_effect_profile=SideEffectProfile.PATCH_EMISSION,
        when_to_use="Test the solver-to-selected-input bridge only.",
        when_not_to_use="Never treat this synthetic equation as an empirical policy model.",
        output_interpretation=(
            "The output is a candidate fixed point of this fixture's declared equation only."
        ),
    )

    @staticmethod
    def pure_step(state, params):
        if set(state) != {"government.balance", "period_flow"}:
            raise ValueError("feedback_candidate_input_mapping_invalid")
        stock = float(state["government.balance"])
        period_flow = float(state["period_flow"])
        stock_end = 0.5 * stock + period_flow
        delta = np.asarray(stock_end - stock, dtype=np.float64)
        return {
            "result": stock_end,
            "patch_records": {params["target_slot"]: [{"delta": delta}]},
        }


def _selected_value_sha256(value: np.ndarray) -> str:
    digest = hashlib.sha256()
    digest.update(value.dtype.str.encode("ascii"))
    digest.update(json.dumps(value.shape, separators=(",", ":")).encode("ascii"))
    digest.update(value.tobytes(order="C"))
    return digest.hexdigest()


def _feedback_config_ref(store, *, max_iter: int = 60, jacobian: bool = False):
    config = FeedbackConfig(
        variables=[
            {
                "variable_id": "accumulated_stock",
                "source_kind": "state_path",
                "source_ref": "government_balance",
                "target_kind": "state_path",
                "target_ref": "government_balance",
                "initial_value": 1.96875 if jacobian else 0.0,
                "lower_bound": -100.0,
                "upper_bound": 100.0,
                "scale": 1.0,
                # These monetary fixture patch values must stay exact at the probe.
                "finite_difference_step": 2.0**-12 if jacobian else None,
            }
        ],
        solver=FeedbackSolverConfig(
            mode="picard",
            homotopy_grid=[0.0, 1.0],
            damping_init=1.0,
            damping_min=1.0,
            max_iter=max_iter,
            anderson_start=max_iter + 1,
            newton_start=max_iter + 1,
            max_restarts=0,
            stagnation_patience=max_iter + 1,
            compute_jacobian_diagnostics=jacobian,
            store_alternative_fixed_points=False,
        ),
        notes=["synthetic_candidate_only:no_empirical_or_cash_claim"],
    )
    artifact = store.put_json(
        config,
        PutOptions(
            kind=FeedbackConfig.ARTIFACT_KIND,
            media_type=FeedbackConfig.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=FeedbackConfig.ARTIFACT_SCHEMA_NAME,
                version=FeedbackConfig.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return FeedbackConfigRef.model_validate(artifact.model_dump(mode="python"))


def _execute(case, materialized, feedback_ref):
    from polisyos.core.contracts.foundry import ExecuteRequest

    return execute_foundry(
        case.store,
        ExecuteRequest(
            exec_plan_ref=case.exec_plan_ref,
            registry_bundle_ref=case.registry_bundle_ref,
            input_bindings_ref=materialized.input_bindings_ref,
            feedback_config_ref=feedback_ref,
            return_selected_profile=True,
        ),
    )


def _without_selected_method_values(case, materialized):
    bindings = load_input_bindings(case.store, materialized.input_bindings_ref)
    payload = bindings.model_dump(mode="python", exclude={"selected_method_inputs"})
    payload["schema_version"] = "1.2"
    unbound = FoundryInputBindings.model_validate(payload)
    manifest = case.store.get_manifest(materialized.input_bindings_ref)
    artifact = case.store.put_json(
        unbound,
        PutOptions(
            kind=FoundryInputBindings.ARTIFACT_KIND,
            media_type=FoundryInputBindings.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=FoundryInputBindings.ARTIFACT_SCHEMA_NAME,
                version="1.2",
            ),
            inputs=[edge for edge in manifest.inputs if not edge.role.startswith("method_input.")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    return replace(
        materialized,
        input_bindings_ref=FoundryInputBindingsRef.model_validate(
            artifact.model_dump(mode="python")
        ),
    )


def _fresh_reader(case, simulation_result_ref):
    product_root = Path(__file__).resolve().parents[4]
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(product_root / "src")
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    code = """
import hashlib, json, sys
from io import BytesIO
import numpy as np
from polisyos.core.artifacts import validate_core_model_json_artifact
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.foundry import (
    FeedbackConvergenceCertificate, FeedbackSolveResult, FeedbackTrace,
    MethodExecutionBundle, SimulationResult, SimulationResultRef,
)
from polisyos.foundry.data_plane.bindings import load_input_bindings
from polisyos.foundry.execute.api import admit_execution_source
from polisyos.foundry.execute.executor import load_state_snapshot
store = FileSystemCAS(sys.argv[1])
result_ref = SimulationResultRef.model_validate_json(sys.argv[2])
result = validate_core_model_json_artifact(SimulationResult, store, result_ref)
admitted = admit_execution_source(store, result_ref)
assert admitted.mode == "feedback_basis"
assert result.schema_version == "1.5" and result.execution_source_status == "feedback_basis"
assert admitted.basis.schema_version == "1.3" and admitted.basis.execution_mode == "feedback"
context = admitted.basis.feedback_execution_context
assert context is not None
assert result.feedback_result_ref is not None
feedback = validate_core_model_json_artifact(
    FeedbackSolveResult, store, result.feedback_result_ref
)
assert feedback.converged and feedback.convergence_certificate_ref is not None
certificate = validate_core_model_json_artifact(
    FeedbackConvergenceCertificate, store, feedback.convergence_certificate_ref
)
assert certificate.converged and feedback.trace_ref is not None
trace = validate_core_model_json_artifact(FeedbackTrace, store, feedback.trace_ref)
assert trace.records
bindings_edge = next(edge for edge in store.get_manifest(result_ref).inputs
    if edge.role == "input.input_bindings_ref")
bindings_ref = ArtifactRef(artifact_id=bindings_edge.artifact_id,
    manifest_profile_sha256=bindings_edge.manifest_profile_sha256,
    kind="foundry.input_bindings", media_type="application/json")
bindings = load_input_bindings(store, bindings_ref)
assert admitted.basis.input_bindings_ref.artifact_id == bindings_ref.artifact_id
(selected,) = bindings.selected_method_inputs
selected_value = np.load(BytesIO(store.get_bytes(selected.npy_value_ref)), allow_pickle=False)
digest = hashlib.sha256()
digest.update(selected_value.dtype.str.encode("ascii"))
digest.update(json.dumps(selected_value.shape, separators=(",", ":")).encode("ascii"))
digest.update(selected_value.tobytes(order="C"))
assert digest.hexdigest() == selected.value_sha256
method_edge = next(edge for edge in store.get_manifest(result_ref).inputs
    if edge.role == "method_execution")
method_ref = ArtifactRef(artifact_id=method_edge.artifact_id,
    manifest_profile_sha256=method_edge.manifest_profile_sha256,
    kind=MethodExecutionBundle.ARTIFACT_KIND, media_type="application/json")
bundle = validate_core_model_json_artifact(MethodExecutionBundle, store, method_ref)
occurrences = [item for item in bundle.occurrences if item.node_kind == "method"]
assert len(occurrences) >= 2
occurrences_by_invocation = {item.invocation_id: item for item in occurrences}
map_evaluations = getattr(trace, "map_evaluations", ())
assert map_evaluations
assert all(item.graph_invocation_id in occurrences_by_invocation for item in map_evaluations)
assert all(item.base_state_ref.artifact_id == bindings.bound_state_snapshot_ref.artifact_id
    for item in map_evaluations)
for occurrence in occurrences:
    assert occurrence.dispatch is not None and occurrence.dispatch.outcome == "succeeded"
    args = {item.slot_id: item for item in occurrence.dispatch.input_slot_values}
    assert args["period_flow"].value_sha256 == selected.value_sha256
final_invocation_id = feedback.final_diagnostics["final_graph_invocation_id"]
assert context.final_graph_invocation_id == final_invocation_id
final_records = [item for item in map_evaluations if item.phase == "final_materialization"]
assert len(final_records) == 1
final_record = final_records[0]
assert final_record.evaluation_id == context.final_map_evaluation_id
assert final_record.graph_invocation_id == final_invocation_id
assert tuple(feedback.final_state.values) == tuple(final_record.mapped_values)
assert final_record.candidate_values != final_record.mapped_values
assert list(occurrences_by_invocation).count(final_invocation_id) == 1
final_args = {
    item.slot_id: item
    for item in occurrences_by_invocation[final_invocation_id].dispatch.input_slot_values
}
final_state_input = final_args["government.balance"]
final_input_value = np.asarray(final_record.candidate_values[0],
    dtype=np.dtype(final_state_input.runtime_dtype))
final_input_hash = hashlib.sha256()
final_input_hash.update(final_input_value.dtype.str.encode("ascii"))
final_input_hash.update(json.dumps(final_input_value.shape, separators=(",", ":")).encode("ascii"))
final_input_hash.update(final_input_value.tobytes(order="C"))
assert final_state_input.value_sha256 == final_input_hash.hexdigest()
assert abs(final_record.mapped_values[0] -
    (0.5 * float(final_input_value) + float(selected_value.item()))) < 1e-6
state = load_state_snapshot(store, snapshot_ref=admitted.simulation_result.state_snapshot_ref)
print(json.dumps({"stock": float(state.government_balance),
    "solution": feedback.final_state.values[0], "forcing": float(selected_value.item()),
    "calls": len(occurrences), "status": feedback.status,
    "candidate": float(final_input_value), "mapped": final_record.mapped_values[0]}))
"""
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            code,
            str(case.store_root),
            simulation_result_ref.model_dump_json(),
        ],
        cwd=product_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    return json.loads(completed.stdout)


@pytest.mark.parametrize(
    ("ratio_value", "expected_flow", "expected_stock"),
    [
        (Decimal("0.000000000005"), 1.0, 2.0),
        (Decimal("0.00000000001"), 2.0, 4.0),
    ],
)
def test_feedback_solver_consumes_selected_period_flow_and_fresh_reader(
    tmp_path, ratio_value, expected_flow, expected_stock
):
    registry = MethodRegistry.get_instance()
    case, metadata = prepare_selected_method_input_case(
        tmp_path, method_class=_RetainedPeriodFlowMap
    )
    try:
        materialized = materialize_selected_method_input_case(
            case, metadata, ratio_value=ratio_value
        )
        feedback_ref = _feedback_config_ref(case.store)
        executed = _execute(case, materialized, feedback_ref)
        (tmp_path / "feedback-cold-reader-handoff.json").write_text(
            json.dumps(
                {
                    "cas_root": str(case.store_root),
                    "input_bindings_ref": materialized.input_bindings_ref.model_dump(mode="json"),
                    "execute_result": executed.model_dump(mode="json"),
                    "expected_flow": expected_flow,
                    "expected_stock": expected_stock,
                },
                sort_keys=True,
            )
        )
        assert executed.ok and executed.simulation_result_ref is not None
        assert executed.method_execution_bundle_ref is not None
        feedback_ref_out = next(
            item.ref for item in executed.derived_refs if item.role == "feedback_result"
        )
        feedback = validate_core_model_json_artifact(
            FeedbackSolveResult, case.store, feedback_ref_out
        )
        assert feedback.converged and feedback.status == "converged"
        assert feedback.trace_ref is not None
        trace = validate_core_model_json_artifact(FeedbackTrace, case.store, feedback.trace_ref)
        assert trace.records and any(
            isinstance(record, FeedbackIterationRecord) for record in trace.records
        )
        bindings = load_input_bindings(case.store, materialized.input_bindings_ref)
        assert bindings.selected_method_inputs is not None
        (selected,) = bindings.selected_method_inputs
        forcing = np.load(BytesIO(case.store.get_bytes(selected.npy_value_ref)), allow_pickle=False)
        assert forcing.shape == () and forcing.dtype == np.dtype(np.float64)
        assert selected.value_sha256 == _selected_value_sha256(forcing)
        assert float(forcing.item()) == pytest.approx(expected_flow)
        assert expected_stock == pytest.approx(2.0 * float(forcing.item()))
        fresh = _fresh_reader(case, executed.simulation_result_ref)
        assert fresh["status"] == "converged"
        assert fresh["forcing"] == pytest.approx(float(forcing.item()))
        config = validate_core_model_json_artifact(FeedbackConfig, case.store, feedback_ref)
        _assert_feedback_fixture_solution(fresh, config=config, expected_stock=expected_stock)
        assert fresh["calls"] >= 2
        assert fresh["candidate"] != fresh["mapped"]
        if expected_flow == 1.0:
            _assert_feedback_source_controls(case, executed.simulation_result_ref, selected)
    finally:
        registry.register(PeriodFlowToStock, override=True)
        case.close()


def test_selected_feedback_jacobian_is_lifted_by_fresh_runtime(tmp_path: Path) -> None:
    """Read the genuine producer's diagnostic with exact lineage and refusal controls."""
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.dependencies import (
        build_runtime_api_context,
        get_runtime_api_context,
    )
    from polisyos.runtime.http.dev_identity_middleware import DevelopmentFixtureIdentityMiddleware
    from polisyos.runtime.http.errors import install_exception_handlers
    from polisyos.runtime.http.routes.analysis import router
    from polisyos.runtime.http.security import build_fixture_identity_claims

    claims = build_fixture_identity_claims()
    registry = MethodRegistry.get_instance()
    store = FileSystemCAS(tmp_path / "cas").for_tenant(claims.tenant_id, claims.cell_id)
    with tenant_scope(None, tenant_id=claims.tenant_id, cell_id=claims.cell_id):
        case, metadata = prepare_selected_method_input_case(
            tmp_path, method_class=_RetainedPeriodFlowMap, store=store
        )
        try:
            materialized = materialize_selected_method_input_case(
                case, metadata, ratio_value=Decimal("0.000000000005")
            )
            executed = _execute(case, materialized, _feedback_config_ref(case.store, jacobian=True))
            assert executed.ok
            solve_ref = next(
                item.ref for item in executed.derived_refs if item.role == "feedback_result"
            )
            solve = validate_core_model_json_artifact(FeedbackSolveResult, case.store, solve_ref)
            jacobian_ref = solve.jacobian_diagnostics_ref
            trace_ref = solve.trace_ref
            assert jacobian_ref is not None and jacobian_ref.manifest_profile_sha256 is not None
            assert trace_ref is not None
            jacobian = validate_core_model_json_artifact(
                FeedbackJacobianDiagnostics, case.store, jacobian_ref
            )
            trace = validate_core_model_json_artifact(FeedbackTrace, case.store, trace_ref)
            assert trace.solver_prefix_trace_ref is not None
            assert trace.map_evaluations is not None
            assert trace.map_evaluations[-1].candidate_values != tuple(solve.final_state.values)

            def put_again(ref, payload, inputs):
                manifest = case.store.get_manifest(ref)
                return case.store.put_json(
                    payload,
                    PutOptions(
                        kind=manifest.kind,
                        media_type=manifest.media_type,
                        schema=manifest.artifact_schema,
                        inputs=inputs,
                    ),
                    canon_spec=CanonSpec(forbid_floats=False),
                    return_selected_profile=True,
                )

            sibling = put_again(jacobian_ref, jacobian, [])
            assert sibling.artifact_id == jacobian_ref.artifact_id
            assert sibling.manifest_profile_sha256 != jacobian_ref.manifest_profile_sha256

            solve_inputs = list(case.store.get_manifest(solve_ref).inputs)
            bad_order = solve.model_copy(
                update={
                    "final_state": solve.final_state.model_copy(update={"variable_ids": ["other"]})
                }
            )
            bad_order_ref = put_again(solve_ref, bad_order, solve_inputs)
            wrong_trace = FeedbackTraceRef.model_validate(
                put_again(trace_ref, trace, []).model_dump(mode="python")
            )
            assert wrong_trace.artifact_id == trace_ref.artifact_id
            wrong_trace_inputs = [
                input_ref_from_artifact_ref(wrong_trace, role=edge.role)
                if edge.role == "artifact.feedback_trace_ref"
                else edge
                for edge in solve_inputs
            ]
            wrong_trace_solve_ref = put_again(
                solve_ref, solve.model_copy(update={"trace_ref": wrong_trace}), wrong_trace_inputs
            )

            absent_ref = put_again(
                solve_ref,
                solve.model_copy(update={"jacobian_diagnostics_ref": None}),
                [
                    edge
                    for edge in solve_inputs
                    if edge.role != "artifact.feedback_jacobian_diagnostics_ref"
                ],
            )

            def fresh_reader():
                context = build_runtime_api_context(
                    cas_root=case.store_root,
                    core_runs_root=tmp_path / "runs",
                    allow_unscoped_artifacts=True,
                )
                app = FastAPI()
                app.dependency_overrides[get_runtime_api_context] = lambda: context
                app.add_middleware(DevelopmentFixtureIdentityMiddleware)
                install_exception_handlers(app)
                app.include_router(router)
                return TestClient(app)

            endpoint = "/api/v1/analysis/attractors"
            with fresh_reader() as client:
                body = {"feedback_result_ref": solve_ref.model_dump(mode="json")}
                lifted = client.post(endpoint, json=body)
                assert lifted.status_code == 200, lifted.text
                payload = lifted.json()
                explicit = client.post(
                    endpoint,
                    json={
                        **body,
                        "feedback_jacobian_diagnostics_ref": jacobian_ref.model_dump(mode="json"),
                    },
                )
                assert explicit.status_code == 200, explicit.text
                assert explicit.json() == payload
                assert payload["analysis_result"]["state_projection"]["variables"] == [
                    "accumulated_stock"
                ]
                stability = payload["analysis_result"]["attractors"][0]["stability"]
                assert stability["spectral_radius"] == pytest.approx(0.5, abs=1e-9)
                assert stability["local_class"] == "asymptotically_stable"

                absent_body = {"feedback_result_ref": absent_ref.model_dump(mode="json")}
                unknown = client.post(endpoint, json=absent_body)
                assert unknown.status_code == 200, unknown.text
                assert (
                    unknown.json()["analysis_result"]["attractors"][0]["stability"]["local_class"]
                    == "unknown"
                )
                for rejected_body, detail in (
                    (
                        {
                            **body,
                            "feedback_jacobian_diagnostics_ref": sibling.model_dump(mode="json"),
                        },
                        "feedback_attractor_jacobian_not_owned",
                    ),
                    (
                        {
                            **absent_body,
                            "feedback_jacobian_diagnostics_ref": jacobian_ref.model_dump(
                                mode="json"
                            ),
                        },
                        "feedback_attractor_jacobian_not_owned",
                    ),
                    (
                        {"feedback_result_ref": bad_order_ref.model_dump(mode="json")},
                        "feedback_attractor_state_order_mismatch",
                    ),
                    (
                        {"feedback_result_ref": wrong_trace_solve_ref.model_dump(mode="json")},
                        "artifact.solver_prefix_trace_ref",
                    ),
                ):
                    refused = client.post(endpoint, json=rejected_body)
                    assert refused.status_code == 400, refused.text
                    assert refused.json()["code"] == "attractor_analysis_invalid"
                    assert detail in refused.json()["detail"]

                path = case.store._manifest_path_for_ref(
                    jacobian_ref.artifact_id, jacobian_ref.manifest_profile_sha256
                )
                held = path.with_suffix(".held")
                path.rename(held)
                try:
                    removed = client.post(endpoint, json=body)
                    assert removed.status_code == 400, removed.text
                    assert removed.json()["detail"] == "feedback_attractor_source_unavailable"
                finally:
                    held.rename(path)

            analysis_ref = ArtifactRef.model_validate(payload["analysis_result_ref"])
            selected_edges = {
                edge.role: edge for edge in case.store.get_manifest(analysis_ref).inputs
            }
            for role, ref in (
                ("feedback_result_ref", solve_ref),
                ("artifact.feedback_trace_ref", trace_ref),
                ("artifact.solver_prefix_trace_ref", trace.solver_prefix_trace_ref),
                ("artifact.feedback_jacobian_diagnostics_ref", jacobian_ref),
            ):
                assert selected_edges[role] == input_ref_from_artifact_ref(ref, role=role)
            with fresh_reader() as client:
                restored = client.get(f"/api/v1/analysis/{analysis_ref.artifact_id}")
                assert restored.status_code == 200, restored.text
                assert restored.json() == payload["analysis_result"]
        finally:
            registry.register(PeriodFlowToStock, override=True)
            case.close()


def _assert_feedback_fixture_solution(fresh, *, config, expected_stock):
    """Bound this declared contraction's error from its actual solver profile."""
    contraction = 0.5
    candidate, mapped = fresh["candidate"], fresh["mapped"]
    assert fresh["stock"] == fresh["solution"] == mapped
    roundoff = (
        8.0
        * np.finfo(np.float64).eps
        * max(1.0, abs(candidate), abs(mapped), abs(expected_stock), abs(fresh["forcing"]))
    )
    assert abs(mapped - (contraction * candidate + fresh["forcing"])) <= roundoff
    # The fixture declares one variable with scale=weight=1. Both stopping
    # inequalities apply independently to its final persisted residual.
    (variable,) = config.variables
    assert variable.scale == variable.weight == 1.0
    state_norm = max(1.0, abs(mapped))
    residual = abs(mapped - candidate)
    assert residual <= config.solver.atol + config.solver.rtol * state_norm
    assert residual <= config.solver.xtol + config.solver.rtol * state_norm
    tolerance = min(config.solver.atol, config.solver.xtol) + config.solver.rtol * state_norm
    # For y=F(x) and a q-contraction, |y-x*| <= q/(1-q) * |F(x)-x|.
    # Use the declared tolerance as the bound, not the observed solution error.
    error_bound = contraction / (1.0 - contraction) * tolerance + roundoff
    assert abs(mapped - expected_stock) <= error_bound


def _assert_feedback_source_controls(case, result_ref, selected):
    """Exercise each source falsifier once without repeating a producer or solve."""
    admitted = admit_execution_source(case.store, result_ref)
    assert admitted.basis is not None and admitted.basis.feedback_execution_context is not None
    context = admitted.basis.feedback_execution_context
    for removed_ref in (context.feedback_trace_ref, selected.npy_value_ref):
        with (
            _removed_blob(case.store, removed_ref),
            pytest.raises((ValueError, FileNotFoundError)),
        ):
            admit_execution_source(case.store, result_ref)
        assert admit_execution_source(case.store, result_ref).mode == ("feedback_basis")
    for changes in (
        {"final_graph_invocation_id": "foreign-final-invocation"},
        {"final_map_evaluation_id": "foreign-final-evaluation"},
        {"final_injected_state_snapshot_ref": admitted.basis.base_state_snapshot_ref},
        {"execution_link_status": "not_established", "final_graph_invocation_id": None},
    ):
        malformed = _reissue_feedback_context(case, admitted, changes)
        with pytest.raises(ValueError):
            admit_execution_source(case.store, malformed)
    foreign_config = _feedback_config_ref(case.store, max_iter=1)
    malformed = _reissue_feedback_context(
        case,
        admitted,
        {},
        request_changes={"feedback_config_ref": foreign_config},
    )
    with pytest.raises(ValueError):
        admit_execution_source(case.store, malformed)
    malformed = _reissue_feedback_delta_base(case, admitted)
    with pytest.raises(ValueError, match="feedback_execution_final_delta_base_mismatch"):
        admit_execution_source(case.store, malformed)
    malformed = _reissue_feedback_mapped_claim(case, admitted)
    with pytest.raises(ValueError, match="execution_source_feedback_final_state_mismatch"):
        admit_execution_source(case.store, malformed)


def _reissue_feedback_context(case, admitted, changes, *, request_changes=None):
    """Keep the actual outputs while corrupting one declared context join."""
    basis = admitted.basis
    basis_ref = admitted.basis_ref
    assert basis is not None and basis_ref is not None
    context = basis.feedback_execution_context
    assert context is not None
    changed = basis.model_copy(
        update={
            "feedback_execution_context": context.model_copy(update=changes),
            "request": basis.request.model_copy(update=request_changes or {}),
        }
    )
    changed_ref = case.store.put_json(
        changed,
        PutOptions(
            kind=FoundryExecutionInputBasis.ARTIFACT_KIND,
            media_type=FoundryExecutionInputBasis.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=FoundryExecutionInputBasis.ARTIFACT_SCHEMA_NAME, version="1.3"),
            inputs=list(case.store.get_manifest(basis_ref).inputs),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    result = admitted.simulation_result.model_copy(
        update={"execution_input_basis_ref": changed_ref}
    )
    inputs = [
        input_ref_from_artifact_ref(changed_ref, role=edge.role)
        if edge.role == "execution_input_basis"
        else edge
        for edge in case.store.get_manifest(admitted.simulation_result_ref).inputs
    ]
    ref = case.store.put_json(
        result.to_artifact_payload(),
        PutOptions(
            kind=SimulationResult.ARTIFACT_KIND,
            media_type=SimulationResult.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=SimulationResult.ARTIFACT_SCHEMA_NAME, version="1.5"),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )
    return SimulationResultRef.model_validate(ref.model_dump(mode="python"))


def _reissue_feedback_delta_base(case, admitted):
    """Keep actual operations but claim the logical instead of injected base."""
    assert admitted.basis is not None
    original = next(
        edge
        for edge in case.store.get_manifest(admitted.simulation_result_ref).inputs
        if edge.role == "state_delta"
    )
    from polisyos.core.artifacts import ArtifactRef

    delta_ref = ArtifactRef(
        artifact_id=original.artifact_id,
        kind=StateDelta.ARTIFACT_KIND,
        media_type=StateDelta.ARTIFACT_MEDIA_TYPE,
        manifest_profile_sha256=original.manifest_profile_sha256,
    )
    delta = validate_core_model_json_artifact(StateDelta, case.store, delta_ref)
    changed = delta.model_copy(update={"base_ref": admitted.basis.base_state_snapshot_ref})
    delta_manifest = case.store.get_manifest(delta_ref)
    changed_ref = case.store.put_json(
        changed,
        PutOptions(
            kind=delta_manifest.kind,
            media_type=delta_manifest.media_type,
            schema=delta_manifest.artifact_schema,
            inputs=list(delta_manifest.inputs),
        ),
        return_selected_profile=True,
    )
    manifest = case.store.get_manifest(admitted.simulation_result_ref)
    ref = case.store.put_json(
        admitted.simulation_result.to_artifact_payload(),
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            inputs=[
                input_ref_from_artifact_ref(changed_ref, role=edge.role)
                if edge.role == "state_delta"
                else edge
                for edge in manifest.inputs
            ],
        ),
        return_selected_profile=True,
    )
    return SimulationResultRef.model_validate(ref.model_dump(mode="python"))


def _reissue_feedback_mapped_claim(case, admitted):
    """Forge a perfect residual while retaining actual outputs and captured calls."""
    from polisyos.foundry.execute.api import _execution_input_basis_inventory

    basis = admitted.basis
    assert basis is not None and basis.feedback_execution_context is not None
    context = basis.feedback_execution_context
    feedback = validate_core_model_json_artifact(
        FeedbackSolveResult, case.store, context.feedback_result_ref
    )
    trace = validate_core_model_json_artifact(FeedbackTrace, case.store, context.feedback_trace_ref)
    (final,) = tuple(row for row in trace.map_evaluations if row.phase == "final_materialization")
    assert tuple(final.candidate_values) != tuple(final.mapped_values)
    claimed = tuple(final.candidate_values)
    altered_trace = trace.model_copy(
        update={
            "map_evaluations": tuple(
                row.model_copy(update={"mapped_values": claimed})
                if row.evaluation_id == final.evaluation_id
                else row
                for row in trace.map_evaluations
            )
        }
    )
    trace_manifest = case.store.get_manifest(context.feedback_trace_ref)
    trace_ref = case.store.put_json(
        altered_trace,
        PutOptions(
            kind=trace_manifest.kind,
            media_type=trace_manifest.media_type,
            schema=trace_manifest.artifact_schema,
            inputs=list(trace_manifest.inputs),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    trace_ref = FeedbackTraceRef.model_validate(trace_ref.model_dump(mode="python"))
    altered_feedback = feedback.model_copy(
        update={
            "trace_ref": trace_ref,
            "final_state": feedback.final_state.model_copy(update={"values": list(claimed)}),
        }
    )
    feedback_manifest = case.store.get_manifest(context.feedback_result_ref)
    feedback_ref = case.store.put_json(
        altered_feedback,
        PutOptions(
            kind=feedback_manifest.kind,
            media_type=feedback_manifest.media_type,
            schema=feedback_manifest.artifact_schema,
            inputs=[
                input_ref_from_artifact_ref(trace_ref, role=edge.role)
                if edge.role == "artifact.feedback_trace_ref"
                else edge
                for edge in feedback_manifest.inputs
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    feedback_ref = FeedbackResultRef.model_validate(feedback_ref.model_dump(mode="python"))
    changed_basis = basis.model_copy(
        update={
            "feedback_execution_context": context.model_copy(
                update={"feedback_result_ref": feedback_ref, "feedback_trace_ref": trace_ref}
            )
        }
    )
    basis_ref = case.store.put_json(
        changed_basis,
        PutOptions(
            kind=FoundryExecutionInputBasis.ARTIFACT_KIND,
            media_type=FoundryExecutionInputBasis.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=FoundryExecutionInputBasis.ARTIFACT_SCHEMA_NAME, version="1.3"),
            inputs=_execution_input_basis_inventory(case.store, changed_basis),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    result = admitted.simulation_result.model_copy(
        update={
            "execution_input_basis_ref": FoundryExecutionInputBasisRef.model_validate(
                basis_ref.model_dump(mode="python")
            ),
            "feedback_result_ref": feedback_ref,
        }
    )
    manifest = case.store.get_manifest(admitted.simulation_result_ref)
    replacements = {
        "execution_input_basis": basis_ref,
        "artifact.feedback_result_ref": feedback_ref,
    }
    ref = case.store.put_json(
        result.to_artifact_payload(),
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            inputs=[
                input_ref_from_artifact_ref(replacements[edge.role], role=edge.role)
                if edge.role in replacements
                else edge
                for edge in manifest.inputs
            ],
        ),
        return_selected_profile=True,
    )
    return SimulationResultRef.model_validate(ref.model_dump(mode="python"))


def test_feedback_nonconvergence_preserves_candidate_without_simulation_result(tmp_path):
    registry = MethodRegistry.get_instance()
    case, metadata = prepare_selected_method_input_case(
        tmp_path, method_class=_RetainedPeriodFlowMap
    )
    try:
        materialized = materialize_selected_method_input_case(
            case, metadata, ratio_value=Decimal("0.000000000005")
        )
        feedback_ref = _feedback_config_ref(case.store, max_iter=1)
        executed = _execute(case, materialized, feedback_ref)
        assert not executed.ok and executed.simulation_result_ref is None
        feedback_ref_out = next(
            item.ref for item in executed.derived_refs if item.role == "feedback_result"
        )
        feedback = validate_core_model_json_artifact(
            FeedbackSolveResult, case.store, feedback_ref_out
        )
        assert not feedback.converged
        assert feedback.status != "converged"
        assert feedback.convergence_certificate_ref is not None
        certificate = validate_core_model_json_artifact(
            FeedbackConvergenceCertificate,
            case.store,
            feedback.convergence_certificate_ref,
        )
        assert not certificate.converged
        assert certificate.status == feedback.status
        assert feedback.trace_ref is not None
        trace = validate_core_model_json_artifact(FeedbackTrace, case.store, feedback.trace_ref)
        assert trace.records
    finally:
        registry.register(PeriodFlowToStock, override=True)
        case.close()


def test_feedback_refuses_declared_flow_port_without_selected_value(tmp_path, monkeypatch):
    from polisyos.foundry.execute import api as execute_api

    registry = MethodRegistry.get_instance()
    case, metadata = prepare_selected_method_input_case(
        tmp_path, method_class=_RetainedPeriodFlowMap
    )
    calls = []

    def forbidden_dispatch(*args, **kwargs):
        calls.append(True)
        raise AssertionError("unbound method input reached dispatch")

    try:
        materialized = materialize_selected_method_input_case(
            case, metadata, ratio_value=Decimal("0.000000000005")
        )
        feedback_ref = _feedback_config_ref(case.store)
        unbound = _without_selected_method_values(case, materialized)
        monkeypatch.setattr(MethodDispatcher, "dispatch", forbidden_dispatch)
        monkeypatch.setattr(execute_api, "solve_fixed_point", forbidden_dispatch)
        # With no selected records, the valid legacy semantic profile is 1.2.
        # Its unsupported-feedback fence precedes both solver and graph dispatch.
        with pytest.raises(
            ValueError, match="^foundry_input_bindings_semantic_feedback_not_established$"
        ):
            _execute(case, unbound, feedback_ref)
        assert calls == []
    finally:
        registry.register(PeriodFlowToStock, override=True)
        case.close()
