"""Execute-backed local sensitivity binds real state, units, axes and CAS lineage."""

from __future__ import annotations

import hashlib
import json
import logging
import struct
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256

import jax.numpy as jnp
import numpy as np
import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, from_canonical_bytes
from polisyos.core.contracts.fabric import DataSnapshot, DataSnapshotRef
from polisyos.core.contracts.foundry import (
    CompileRequest,
    ExecPlan,
    ExecuteRequest,
    FoundryExecConfig,
    FoundryExecutionInputBasis,
    Metrics,
    ParameterOverrideBundle,
    ParameterOverrideBundleRef,
    ProgramGraph,
    SimulationResult,
    SimulationResultRef,
    StateSnapshotRef,
)
from polisyos.core.registry import (
    build_default_registry_bundle,
    load_registry_bundle_content,
)
from polisyos.core.run.context import RunContext
from polisyos.foundry.calibration import (
    ExecuteResponseBasisCandidate,
    load_execute_response_basis_candidate,
)
from polisyos.foundry.calibration.calibrator import Calibrator, CalibratorInputs
from polisyos.foundry.calibration.execution_basis import (
    load_calibration_execution_input_basis,
    put_calibration_execution_input_basis,
    read_calibration_report_source,
)
from polisyos.foundry.calibration.identifiability import (
    IdentifiabilityDiagnosticConfig,
    _load_execute_response_matrix,
    attach_identifiability_diagnostic_ref,
    identifiability_diagnostic,
)
from polisyos.foundry.calibration.report import (
    CalibrationReport,
    put_calibration_report,
)
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.data_plane.bindings import build_input_bindings
from polisyos.foundry.execute import (
    ExecutionSourceAdmissionRefusal,
    admit_execution_source,
    execution_input_basis_sources,
)
from polisyos.foundry.execute.api import execute as execute_foundry
from polisyos.foundry.execute.executor import load_state_snapshot, put_state_snapshot
from polisyos.ir import get_json_artifact
from polisyos.ir.analytics.calibration import (
    CalibrationConfig,
    CalibrationTarget,
    TrainableParamRef,
)
from polisyos.ir.analytics.uncertainty import (
    PosteriorSamplesCarrier,
    load_simulation_result_subject_uncertainty_projection,
)
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.trinity import TrinityBundle
from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact
from polisyos.scientist.nodes.builtins.simulate.propagate_uncertainty import (
    PropagateUncertaintyNode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_PROPAGATION_REPORT_REF,
    ARTIFACT_SIMULATION_RESULT_REF,
    INPUT_CALIBRATION_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.policy_design.schema import (
    PolicyCandidateSchema,
    persist_policy_candidate_schema,
)


def _native_fixture(
    tmp_path,
    *,
    reported_income=(2.0, 2.0),
    income=(10.0, 10.0),
    store=None,
    return_selected_profile=True,
    feedback=False,
    unrelated_override=False,
    unrelated_point=False,
    source_override_profile_selected=True,
):
    store = FileSystemCAS(tmp_path / "cas") if store is None else store
    registry = build_default_registry_bundle(store, return_selected_profile=True)
    state = GlobalState.empty(n_agents=2, n_firms=1)
    state = state.replace(
        agents=state.agents.replace(
            active=jnp.asarray([True, True]),
            income=jnp.asarray(income),
            reported_income=jnp.asarray(reported_income),
        ),
        government_balance=jnp.asarray(-2.0),
        tax_rate=jnp.asarray(0.125),
    )
    snapshot = put_state_snapshot(store, state=state, step=0, return_selected_profile=True)
    state_ref = StateSnapshotRef.model_validate(snapshot.model_dump(mode="python"))
    data_snapshot_payload_ref = store.put_json(
        DataSnapshot(data_ref=state_ref),
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[input_ref_from_artifact_ref(state_ref, role="data_ref")],
        ),
        return_selected_profile=True,
    )
    data_snapshot_ref = DataSnapshotRef.model_validate(
        data_snapshot_payload_ref.model_dump(mode="python")
    )
    bindings_result = build_input_bindings(
        store,
        data_snapshot_ref=data_snapshot_ref,
        registry_bundle_ref=registry.bundle_ref,
        return_selected_profile=True,
    )
    interventions = [
        {
            "intervention_id": "tax",
            "kind": "income_tax",
            "target": {
                "kind": "predicate",
                "field": "id",
                "operator": "==",
                "value": "all",
            },
            "schedule": {"start_step": 0, "duration_steps": 1},
            "params": {"rate": Decimal("0.5")},
        }
    ]
    if unrelated_override or unrelated_point:
        interventions.append(
            {
                "intervention_id": "unrelated_tax",
                "kind": "income_tax",
                "target": {
                    "kind": "predicate",
                    "field": "id",
                    "operator": "==",
                    "value": "all",
                },
                "schedule": {"start_step": 0, "duration_steps": 1},
                "params": {"rate": Decimal("0")},
            }
        )
    policy = TrinityBundle(
        problem_frame=ProblemFrame(problem_id="response", domain=ProblemDomain.FISCAL),
        policy_spec=PolicySpec(
            policy_id="response",
            interventions=interventions,
        ),
        model_spec=ModelSpec(
            model_id="response",
            data_snapshot_ref=str(data_snapshot_ref.artifact_id),
            registry_bundle_ref=str(registry.bundle_ref.artifact_id),
        ),
    )
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        policy,
        candidate_id="response_fixture_candidate",
        metadata={"evidence_grade": "candidate", "purpose": "controlled fixture"},
    )
    candidate_ref = persist_policy_candidate_schema(
        store,
        candidate,
        inputs=[
            input_ref_from_artifact_ref(data_snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(registry.bundle_ref, role="world_model_registry"),
        ],
        return_selected_profile=True,
    )
    policy_ref = ArtifactRef.model_validate(
        persist_trinity_bundle_artifact(
            ensure_ir_artifact_store(store),
            policy,
            inputs=[input_ref_from_artifact_ref(candidate_ref, role="policy_candidate")],
        ).model_dump(mode="python")
    )
    compiled = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=policy_ref,
            registry_bundle_ref=registry.bundle_ref,
            return_selected_profile=True,
        ),
    )
    assert compiled.ok
    feedback_config_ref = None
    if feedback:
        from polisyos.foundry._internal.quickstart import (
            prepare_trivial_feedback_config,
        )

        feedback_config_ref = prepare_trivial_feedback_config(
            store,
            exec_plan_ref=compiled.exec_plan_ref,
            return_selected_profile=True,
        )
    plan = ExecPlan.model_validate(from_canonical_bytes(store.get_bytes(compiled.exec_plan_ref)))
    program = ProgramGraph.model_validate(from_canonical_bytes(store.get_bytes(plan.program_ref)))
    tax_node = next(node for node in program.nodes if node.node_id == "tax")
    source_override_ref = None
    if unrelated_override:
        unrelated_tax = next(node for node in program.nodes if node.node_id == "unrelated_tax")
        source_override_payload_ref = store.put_json(
            ParameterOverrideBundle(
                overrides={unrelated_tax.node_id: {"rate": 0.125}},
                sources={unrelated_tax.node_id: ["controlled_source_override"]},
                notes=["controlled_selected_source_override"],
            ),
            PutOptions(
                kind=ParameterOverrideBundle.ARTIFACT_KIND,
                media_type=ParameterOverrideBundle.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=ParameterOverrideBundle.ARTIFACT_SCHEMA_NAME,
                    version=ParameterOverrideBundle.ARTIFACT_SCHEMA_VERSION,
                ),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=source_override_profile_selected,
        )
        source_override_ref = ParameterOverrideBundleRef.model_validate(
            source_override_payload_ref.model_dump(mode="python")
        )
    result = execute_foundry(
        store,
        ExecuteRequest(
            exec_plan_ref=compiled.exec_plan_ref,
            input_bindings_ref=bindings_result.input_bindings_ref,
            registry_bundle_ref=registry.bundle_ref,
            feedback_config_ref=feedback_config_ref,
            parameter_override_bundle_ref=source_override_ref,
            exec_config=FoundryExecConfig(seed=29),
            return_selected_profile=return_selected_profile,
        ),
    )
    assert result.ok
    simulation = SimulationResult.model_validate(
        from_canonical_bytes(store.get_bytes(result.simulation_result_ref))
    )
    poststate = load_state_snapshot(store, snapshot_ref=simulation.state_snapshot_ref)
    if feedback:
        assert np.isfinite(float(poststate.government_balance))
    elif unrelated_override:
        assert np.isfinite(float(poststate.government_balance))
        assert float(poststate.government_balance) != pytest.approx(sum(reported_income) / 2 - 2)
    else:
        assert float(poststate.government_balance) == pytest.approx(sum(reported_income) / 2 - 2)
    return store, result.simulation_result_ref, f"{tax_node.node_id}.rate"


def _diagnostic(store, simulation_ref, parameter):
    return identifiability_diagnostic(
        store,
        simulation_result_ref=simulation_ref,
        observed_moment_bundle={"balance": 0.0},
        parameter_center={parameter: 0.5},
        response_slots={"balance": "government.balance"},
        config=IdentifiabilityDiagnosticConfig(
            simulation_reps=2,
            bootstrap_reps=0,
            profile_grid_size=0,
            seed=29,
            finite_diff_rel_step=0.01,
        ),
    )


def _assert_unrelated_source_override_survives_replays(
    store, source_ref, parameter, matrix_ref, *, profile_selected
):
    source = SimulationResult.model_validate(from_canonical_bytes(store.get_bytes(source_ref)))
    source_admission = admit_execution_source(store, source_ref)
    if profile_selected:
        assert source_admission.mode == "single_step_basis"
        assert source_admission.basis is not None
        source_request = source_admission.basis.request
        source_override_ref = source_request.parameter_override_bundle_ref
    else:
        assert source_admission.mode == "legacy_profileless"
        source_request = None
        edges = [
            item
            for item in store.get_manifest(source_ref).inputs
            if item.role == "parameter_override_bundle"
        ]
        assert len(edges) == 1
        assert edges[0].manifest_profile_sha256 is not None
        source_override_ref = ParameterOverrideBundleRef(
            artifact_id=edges[0].artifact_id,
            manifest_profile_sha256=edges[0].manifest_profile_sha256,
        )
    assert source_override_ref is not None
    assert source_override_ref.manifest_profile_sha256 is not None
    original_bundle = ParameterOverrideBundle.model_validate(
        from_canonical_bytes(store.get_bytes(source_override_ref))
    )
    assert original_bundle.overrides == {"unrelated_tax": {"rate": 0.125}}
    assert original_bundle.sources == {"unrelated_tax": ["controlled_source_override"]}
    assert original_bundle.notes == ["controlled_selected_source_override"]

    target_node, separator, target_param = parameter.rpartition(".")
    assert separator and target_node == "tax" and target_param == "rate"
    matrix = from_canonical_bytes(store.get_bytes(matrix_ref))
    response_basis = matrix["response_basis"]
    assert response_basis["gate_eligible"] is False
    source_input = response_basis["source_inputs"]["source.parameter_override_bundle"]["ref"]
    assert source_input == source_override_ref.model_dump(mode="json")
    for replay in response_basis["replays"]:
        override_ref = ParameterOverrideBundleRef.model_validate(replay["override"]["ref"])
        override = ParameterOverrideBundle.model_validate(
            from_canonical_bytes(store.get_bytes(override_ref))
        )
        expected_overrides = {
            "unrelated_tax": {"rate": 0.125},
            target_node: {"rate": float(replay["theta"][parameter])},
        }
        assert override.overrides == expected_overrides
        assert override.sources == {
            "unrelated_tax": ["controlled_source_override"],
            target_node: ["identifiability_diagnostic"],
        }
        assert override.notes == [
            "controlled_selected_source_override",
            "aggregate_moment_identifiability_replay",
        ]
        override_inputs = store.get_manifest(override_ref).inputs
        assert override_inputs == [
            input_ref_from_artifact_ref(
                source_override_ref,
                role="input.original_parameter_override_bundle_ref",
            )
        ]

        request_ref = replay["request"]["ref"]
        request = ExecuteRequest.model_validate(from_canonical_bytes(store.get_bytes(request_ref)))
        assert request.parameter_override_bundle_ref == override_ref
        assert request.return_selected_profile is profile_selected
        if source_request is not None:
            expected_request = source_request.model_dump(mode="json")
            expected_request["parameter_override_bundle_ref"] = override_ref.model_dump(mode="json")
            expected_request["exec_config"]["seed"] = replay["seed"]
            assert request.model_dump(mode="json") == expected_request

        child_ref = SimulationResultRef.model_validate(replay["result"]["ref"])
        child = admit_execution_source(store, child_ref)
        expected_mode = "single_step_basis" if profile_selected else "legacy_profileless"
        assert child.mode == expected_mode
        if child.basis is not None:
            assert child.basis.request == request
            assert child.basis.parameter_overrides == expected_overrides
        else:
            child_edges = [
                item
                for item in child.simulation_manifest.inputs
                if item.role == "parameter_override_bundle"
            ]
            assert child_edges == [
                input_ref_from_artifact_ref(override_ref, role="parameter_override_bundle")
            ]

        if (
            profile_selected
            and replay["theta"] == {parameter: 0.5}
            and replay["seed"] == source_request.exec_config.seed
        ):
            child_state = load_state_snapshot(
                store, snapshot_ref=child.simulation_result.state_snapshot_ref
            )
            source_state = load_state_snapshot(store, snapshot_ref=source.state_snapshot_ref)
            assert float(child_state.government_balance) == pytest.approx(
                float(source_state.government_balance)
            )


def test_native_zero_baseline_has_dimensioned_nonzero_response(tmp_path):
    store, simulation_ref, parameter = _native_fixture(tmp_path)
    diagnostic = _diagnostic(store, simulation_ref, parameter)
    assert diagnostic.sensitivity_matrix_ref is not None
    payload = from_canonical_bytes(store.get_bytes(diagnostic.sensitivity_matrix_ref))
    np.testing.assert_allclose(payload["jacobian"], [[4.0]], rtol=2e-5)
    assert diagnostic.fitted_moments["balance"] == pytest.approx(0.0)
    assert payload["response_basis"]["parameter_units"][parameter]["kind"] == "rate"
    assert payload["response_basis"]["moment_units"]["balance"]["currency"] == "USD"
    # Independent exact law, not the finite-difference implementation.
    variance = Fraction(4) ** 2 * Fraction(1, 16)
    assert variance == 1
    assert payload["response_basis"]["gate_eligible"] is False


def test_explicit_profileless_execute_optout_remains_legacy(tmp_path):
    store, source, parameter = _native_fixture(
        tmp_path, return_selected_profile=False, unrelated_override=True
    )
    source_payload = SimulationResult.model_validate(from_canonical_bytes(store.get_bytes(source)))
    assert source.manifest_profile_sha256 is None
    assert source_payload.schema_version == SimulationResult.LEGACY_ARTIFACT_SCHEMA_VERSION
    assert source_payload.execution_input_basis_ref is None

    from polisyos.foundry.execute import admit_execution_source

    legacy = admit_execution_source(store, source)
    assert legacy.mode == "legacy_profileless"
    assert legacy.basis_inventory is None

    diagnostic = _diagnostic(store, source, parameter)
    assert diagnostic.sensitivity_matrix_ref is not None
    payload = from_canonical_bytes(store.get_bytes(diagnostic.sensitivity_matrix_ref))
    assert payload["response_basis"]["gate_eligible"] is False
    _assert_unrelated_source_override_survives_replays(
        store, source, parameter, diagnostic.sensitivity_matrix_ref, profile_selected=False
    )
    for replay in payload["response_basis"]["replays"]:
        request = ExecuteRequest.model_validate(
            from_canonical_bytes(store.get_bytes(replay["request"]["ref"]))
        )
        assert request.return_selected_profile is False
    with pytest.raises(ValueError, match="basis differs"):
        _load_execute_response_matrix(
            store,
            diagnostic.sensitivity_matrix_ref,
            source_ref=source,
            response_slots={"balance": "government.balance"},
            parameter_center={parameter: 0.5},
            config=IdentifiabilityDiagnosticConfig(
                simulation_reps=2,
                bootstrap_reps=0,
                profile_grid_size=0,
                seed=29,
                finite_diff_rel_step=0.01,
            ),
        )


def test_legacy_source_with_unselected_override_refuses_replay(tmp_path, monkeypatch):
    store, source, parameter = _native_fixture(
        tmp_path,
        return_selected_profile=False,
        unrelated_override=True,
        source_override_profile_selected=False,
    )
    admitted = admit_execution_source(store, source)
    assert admitted.mode == "legacy_profileless"
    source_override_edges = [
        item
        for item in admitted.simulation_manifest.inputs
        if item.role == "parameter_override_bundle"
    ]
    assert len(source_override_edges) == 1
    assert source_override_edges[0].manifest_profile_sha256 is None

    def no_replay(*args, **kwargs):
        pytest.fail("an unselected present source override was silently omitted")

    monkeypatch.setattr("polisyos.foundry.execute.api.execute", no_replay)
    with pytest.raises(
        ValueError,
        match="legacy response source parameter override has no selected manifest profile",
    ):
        _diagnostic(store, source, parameter)


def test_selected_summary_and_state_routes_replay_the_admitted_request(tmp_path, monkeypatch):
    from polisyos.foundry.calibration.identifiability import (
        _build_execute_summary_evaluator,
        _ExecuteResponseEvaluator,
    )
    from polisyos.foundry.execute import admit_execution_source, execute

    store, source, parameter = _native_fixture(tmp_path, unrelated_override=True)
    source_payload = SimulationResult.model_validate(from_canonical_bytes(store.get_bytes(source)))
    assert admit_execution_source(store, source).mode == "single_step_basis"
    requests = []

    def capture_execute(store_arg, request):
        requests.append(request)
        return execute(store_arg, request)

    monkeypatch.setattr("polisyos.foundry.execute.api.execute", capture_execute)
    summary = _build_execute_summary_evaluator(
        store,
        simulation_result_ref=source,
        simulation_result=source_payload,
    )
    summary({parameter: 0.5}, 41)
    response = _ExecuteResponseEvaluator(
        store,
        source,
        {"balance": "government.balance"},
        {parameter: 0.5},
        ("balance",),
        IdentifiabilityDiagnosticConfig(
            simulation_reps=1,
            bootstrap_reps=0,
            profile_grid_size=0,
            seed=41,
            finite_diff_rel_step=0.01,
        ),
    )
    response({parameter: 0.5}, 41)

    assert len(requests) == 2
    assert all(request.return_selected_profile is True for request in requests), [
        request.model_dump(mode="json") for request in requests
    ]
    assert all("return_selected_profile" in request.model_fields_set for request in requests)
    assert all(request.exec_plan_ref == source_payload.exec_plan_ref for request in requests)
    assert all(request.input_bindings_ref == requests[0].input_bindings_ref for request in requests)
    source_request = admit_execution_source(store, source).basis.request
    source_override_ref = source_request.parameter_override_bundle_ref
    assert source_override_ref is not None
    for request in requests:
        assert request.parameter_override_bundle_ref is not None
        replay_bundle = ParameterOverrideBundle.model_validate(
            from_canonical_bytes(store.get_bytes(request.parameter_override_bundle_ref))
        )
        assert replay_bundle.overrides == {
            "unrelated_tax": {"rate": 0.125},
            "tax": {"rate": 0.5},
        }
        assert store.get_manifest(request.parameter_override_bundle_ref).inputs == [
            input_ref_from_artifact_ref(
                source_override_ref,
                role="input.original_parameter_override_bundle_ref",
            )
        ]


def test_foundry_admission_returns_exact_basis_inventory(tmp_path):
    store, source, _ = _native_fixture(tmp_path)
    admitted = admit_execution_source(store, source)
    assert admitted.mode == "single_step_basis"
    assert admitted.basis is not None
    assert admitted.basis_manifest is not None
    assert admitted.basis_inventory is not None
    assert isinstance(admitted.basis_inventory, tuple)

    def inventory_key(items):
        return sorted(
            (str(item.artifact_id), item.role, item.manifest_profile_sha256) for item in items
        )

    assert inventory_key(admitted.basis_inventory) == inventory_key(admitted.basis_manifest.inputs)
    # The actual producer and fresh admission share one ordered source owner.
    # This assertion preserves role order and multiplicity, not only membership.
    assert list(admitted.basis_inventory) == admitted.basis_manifest.inputs
    source_edges = [
        edge for edge in admitted.basis_inventory if edge.role.startswith("basis.source.")
    ]
    assert source_edges == [
        input_ref_from_artifact_ref(ref, role=f"basis.source.{role}")
        for role, ref in execution_input_basis_sources(admitted.basis)
    ]


@pytest.mark.parametrize(
    ("mutation", "expected_error"),
    [
        ("profileless_ref", "execution_source_basis_selected_profile_missing"),
        ("missing_edge", "execution_source_requires_one_execution_input_basis_edge"),
        (
            "mismatched_edge",
            "execution_source_basis_ref_differs_from_exact_result_edge",
        ),
        (
            "explicit_optout",
            "execution_source_basis_request_did_not_explicitly_select_profiles",
        ),
    ],
)
def test_selected_source_admission_rejects_present_malformed_basis_before_state_load(
    response_case, monkeypatch, mutation, expected_error
):
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.foundry.calibration.identifiability import _response_context

    _, store, source, parameter, _ = response_case
    assert admit_execution_source(store, source).mode == "single_step_basis"
    source_payload = from_canonical_bytes(store.get_bytes(source))
    source_manifest = store.get_manifest(source)
    inputs = list(source_manifest.inputs)
    if mutation == "profileless_ref":
        source_payload["execution_input_basis_ref"]["manifest_profile_sha256"] = None
        inputs = [
            item.model_copy(update={"manifest_profile_sha256": None})
            if item.role == "execution_input_basis"
            else item
            for item in inputs
        ]
    elif mutation == "missing_edge":
        inputs = [item for item in inputs if item.role != "execution_input_basis"]
    elif mutation == "mismatched_edge":
        inputs = [
            item.model_copy(update={"manifest_profile_sha256": "sha256:" + "0" * 64})
            if item.role == "execution_input_basis"
            else item
            for item in inputs
        ]
    elif mutation == "explicit_optout":
        basis_ref = ArtifactRef.model_validate(source_payload["execution_input_basis_ref"])
        basis_manifest = store.get_manifest(basis_ref)
        basis = FoundryExecutionInputBasis.model_validate(
            from_canonical_bytes(store.get_bytes(basis_ref))
        )
        request = basis.request.model_copy(update={"return_selected_profile": False})
        changed_basis = basis.model_copy(update={"request": request})
        new_basis_ref = store.put_json(
            changed_basis,
            PutOptions(
                kind=basis_ref.kind,
                media_type=basis_ref.media_type,
                schema=basis_manifest.artifact_schema,
                inputs=basis_manifest.inputs,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        source_payload["execution_input_basis_ref"] = new_basis_ref.model_dump(mode="json")
        inputs = [
            input_ref_from_artifact_ref(new_basis_ref, role="execution_input_basis")
            if item.role == "execution_input_basis"
            else item
            for item in inputs
        ]
    malformed_ref = store.put_json(
        source_payload,
        PutOptions(
            kind=source_manifest.kind,
            media_type=source_manifest.media_type,
            schema=source_manifest.artifact_schema,
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    def no_state(*args, **kwargs):
        pytest.fail("malformed selected source reached state loading")

    monkeypatch.setattr("polisyos.foundry.execute.executor.load_state_snapshot", no_state)
    with pytest.raises(ExecutionSourceAdmissionRefusal) as refusal:
        admit_execution_source(store, malformed_ref)
    assert type(refusal.value) is ExecutionSourceAdmissionRefusal
    assert refusal.value.reason == expected_error
    assert type(refusal.value.__cause__) is ValueError
    assert str(refusal.value.__cause__) == expected_error

    with pytest.raises(ValueError, match=expected_error):
        _response_context(
            store,
            malformed_ref,
            {"balance": "government.balance"},
            {parameter: 0.5},
            ("balance",),
            IdentifiabilityDiagnosticConfig(
                simulation_reps=1,
                bootstrap_reps=0,
                profile_grid_size=0,
                seed=41,
                finite_diff_rel_step=0.01,
            ),
        )


def test_feedback_selected_source_is_typed_uncomposed_refusal(tmp_path, monkeypatch):
    from polisyos.foundry.calibration.identifiability import (
        _build_execute_summary_evaluator,
        _response_context,
    )
    from polisyos.foundry.execute import admit_execution_source

    store, source, parameter = _native_fixture(tmp_path, feedback=True)
    admitted = admit_execution_source(store, source)
    assert admitted.mode == "feedback_uncomposed"
    assert admitted.basis is None
    assert admitted.basis_inventory is None
    assert admitted.simulation_result.execution_source_status == "feedback_uncomposed"

    def no_replay(*args, **kwargs):
        pytest.fail("feedback_uncomposed source was downgraded to a replay")

    monkeypatch.setattr("polisyos.foundry.execute.api.execute", no_replay)
    with pytest.raises(ValueError, match=f"feedback_uncomposed source {source.artifact_id}"):
        _build_execute_summary_evaluator(
            store,
            simulation_result_ref=source,
            simulation_result=admitted.simulation_result,
        )
    with pytest.raises(ValueError, match=f"feedback_uncomposed source {source.artifact_id}"):
        _response_context(
            store,
            source,
            {"balance": "government.balance"},
            {parameter: 0.5},
            ("balance",),
            IdentifiabilityDiagnosticConfig(
                simulation_reps=1,
                bootstrap_reps=0,
                profile_grid_size=0,
                seed=41,
                finite_diff_rel_step=0.01,
            ),
        )


def test_composed_feedback_source_is_not_downgraded_to_legacy_response_replay(
    tmp_path, monkeypatch
):
    """A genuine new feedback basis stays outside unsupported sensitivity replay."""
    from polisyos.foundry.calibration.identifiability import (
        _build_execute_summary_evaluator,
        _response_context,
    )
    from polisyos.foundry.execute import admit_execution_source
    from polisyos.foundry.methods.catalog.policy.accounting import PeriodFlowToStock
    from polisyos.foundry.methods.registry import MethodRegistry
    from tests._helpers.derived_selected_method_input import materialize_selected_method_input_case
    from tests._helpers.selected_method_input import prepare_selected_method_input_case
    from tests.unit.foundry.runtime.test_execute_feedback_selected_method_input import (
        _execute,
        _feedback_config_ref,
        _RetainedPeriodFlowMap,
    )

    case, metadata = prepare_selected_method_input_case(
        tmp_path, method_class=_RetainedPeriodFlowMap
    )
    try:
        materialized = materialize_selected_method_input_case(
            case, metadata, ratio_value=Decimal("0.000000000005")
        )
        executed = _execute(case, materialized, _feedback_config_ref(case.store))
        assert executed.ok and executed.simulation_result_ref is not None
        source = executed.simulation_result_ref
        admitted = admit_execution_source(case.store, source)
        assert admitted.mode == "feedback_basis" and admitted.basis is not None

        def no_replay(*args, **kwargs):
            pytest.fail("composed feedback was downgraded into unsupported response replay")

        monkeypatch.setattr("polisyos.foundry.execute.api.execute", no_replay)
        reason = f"feedback_basis source {source.artifact_id}"
        with pytest.raises(ValueError, match=reason):
            _build_execute_summary_evaluator(
                case.store,
                simulation_result_ref=source,
                simulation_result=admitted.simulation_result,
            )
        with pytest.raises(ValueError, match=reason):
            _response_context(
                case.store,
                source,
                {"balance": "government.balance"},
                {"fixture.parameter": 0.5},
                ("balance",),
                IdentifiabilityDiagnosticConfig(
                    simulation_reps=1,
                    bootstrap_reps=0,
                    profile_grid_size=0,
                    seed=41,
                    finite_diff_rel_step=0.01,
                ),
            )
    finally:
        MethodRegistry.get_instance().register(PeriodFlowToStock, override=True)
        case.close()


def test_metric_name_collision_does_not_bind_counter_to_response_unit(tmp_path):
    """A key collision is insufficient to join an execution counter to a state response."""
    store, simulation_ref, parameter = _native_fixture(tmp_path)
    simulation = SimulationResult.model_validate(
        from_canonical_bytes(store.get_bytes(simulation_ref))
    )
    metrics = Metrics.model_validate(from_canonical_bytes(store.get_bytes(simulation.metrics_ref)))
    assert "step_latency_ms" in metrics.values
    assert "unit" not in Metrics.model_fields
    assert "source_ref" not in Metrics.model_fields

    diagnostic = identifiability_diagnostic(
        store,
        simulation_result_ref=simulation_ref,
        observed_moment_bundle={"step_latency_ms": float(metrics.values["step_latency_ms"])},
        parameter_center={parameter: 0.5},
        response_slots={"step_latency_ms": "government.balance"},
        config=IdentifiabilityDiagnosticConfig(
            simulation_reps=2,
            bootstrap_reps=0,
            profile_grid_size=0,
            seed=29,
            finite_diff_rel_step=0.01,
        ),
    )

    assert diagnostic.sensitivity_matrix_ref is not None
    payload = from_canonical_bytes(store.get_bytes(diagnostic.sensitivity_matrix_ref))
    basis = payload["response_basis"]
    assert basis["gate_eligible"] is False
    assert basis["state_paths"]["step_latency_ms"] == "government_balance"
    assert basis["moment_units"]["step_latency_ms"]["currency"] == "USD"
    # The native graph producer's same-name metric is a wall-clock counter in milliseconds.
    # The typed Metrics carrier has no per-key unit/source binding, so this candidate basis
    # cannot authorize propagation merely because the strings happen to match.


def test_fresh_reader_recomputes_actual_native_response(tmp_path):
    store, simulation_ref, parameter = _native_fixture(tmp_path, unrelated_override=True)
    diagnostic = _diagnostic(store, simulation_ref, parameter)
    payload = _load_execute_response_matrix(
        FileSystemCAS(tmp_path / "cas"),
        diagnostic.sensitivity_matrix_ref,
        source_ref=simulation_ref,
        response_slots={"balance": "government.balance"},
        parameter_center={parameter: 0.5},
        config=IdentifiabilityDiagnosticConfig(
            simulation_reps=2,
            bootstrap_reps=0,
            profile_grid_size=0,
            seed=29,
            finite_diff_rel_step=0.01,
        ),
    )
    _assert_unrelated_source_override_survives_replays(
        store, simulation_ref, parameter, diagnostic.sensitivity_matrix_ref, profile_selected=True
    )
    assert payload["response_basis"]["gate_eligible"] is False
    # The unrelated source tax shifts the level; the differentiated tax still has the
    # exact registered state response from the fixture's reported-income series.
    np.testing.assert_allclose(payload["jacobian"], [[4.0]], rtol=2e-5)

    # Retain every response-basis marker and replace one real replay with a content-bound
    # bundle that drops the unrelated source override. The fresh reader must reject the
    # semantic map divergence, rather than accept the unchanged roster shape.
    matrix_manifest = store.get_manifest(diagnostic.sensitivity_matrix_ref)
    changed_matrix = from_canonical_bytes(store.get_bytes(diagnostic.sensitivity_matrix_ref))
    changed_record = changed_matrix["response_basis"]["replays"][0]
    theta = changed_record["theta"]
    fake_override_ref = store.put_json(
        ParameterOverrideBundle(
            overrides={"tax": {"rate": float(theta[parameter])}},
            sources={"tax": ["identifiability_diagnostic"]},
            notes=["aggregate_moment_identifiability_replay"],
        ),
        PutOptions(
            kind=ParameterOverrideBundle.ARTIFACT_KIND,
            media_type=ParameterOverrideBundle.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=ParameterOverrideBundle.ARTIFACT_SCHEMA_NAME,
                version=ParameterOverrideBundle.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
        return_selected_profile=True,
    )
    request_ref = ExecuteRequest.model_validate(
        from_canonical_bytes(store.get_bytes(changed_record["request"]["ref"]))
    )
    fake_request_ref = store.put_json(
        request_ref.model_copy(update={"parameter_override_bundle_ref": fake_override_ref}),
        PutOptions(
            kind="foundry.identifiability_replay_request",
            media_type="application/json",
            inputs=[
                input_ref_from_artifact_ref(simulation_ref, role="response.source"),
                input_ref_from_artifact_ref(fake_override_ref, role="response.override"),
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )

    def identity(ref):
        return {
            "ref": ref.model_dump(mode="json"),
            "content_sha256": "sha256:" + sha256(store.get_bytes(ref)).hexdigest(),
            "manifest_sha256": "sha256:" + sha256(store.get_manifest_bytes(ref)).hexdigest(),
        }

    changed_record["override"] = identity(fake_override_ref)
    changed_record["request"] = identity(fake_request_ref)
    replacements = {
        "response.override.0": input_ref_from_artifact_ref(
            fake_override_ref, role="response.override.0"
        ),
        "response.request.0": input_ref_from_artifact_ref(
            fake_request_ref, role="response.request.0"
        ),
    }
    changed_inputs = [replacements.get(item.role, item) for item in matrix_manifest.inputs]
    changed_matrix_ref = store.put_json(
        changed_matrix,
        PutOptions(
            kind=matrix_manifest.kind,
            media_type=matrix_manifest.media_type,
            schema=matrix_manifest.artifact_schema,
            inputs=changed_inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="merged source/finite-difference map"):
        _load_execute_response_matrix(
            store,
            changed_matrix_ref,
            source_ref=simulation_ref,
            response_slots={"balance": "government.balance"},
            parameter_center={parameter: 0.5},
            config=IdentifiabilityDiagnosticConfig(
                simulation_reps=2,
                bootstrap_reps=0,
                profile_grid_size=0,
                seed=29,
                finite_diff_rel_step=0.01,
            ),
        )


def test_actual_response_matrix_reader_refuses_non_object_payload(response_case):
    _, store, source, parameter, original = response_case
    manifest = store.get_manifest(original)
    malformed = store.put_json(
        ["not", "an", "object"],
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            inputs=manifest.inputs,
        ),
    )

    with pytest.raises(ValueError, match="response matrix payload must be an object"):
        _load_execute_response_matrix(
            store,
            malformed,
            source_ref=source,
            response_slots={"balance": "government.balance"},
            parameter_center={parameter: 0.5},
            config=IdentifiabilityDiagnosticConfig(
                simulation_reps=2,
                bootstrap_reps=0,
                profile_grid_size=0,
                seed=29,
                finite_diff_rel_step=0.01,
            ),
        )


@pytest.fixture(scope="module")
def response_case(tmp_path_factory):
    path = tmp_path_factory.mktemp("response_case")
    store, source, parameter = _native_fixture(path)
    diagnostic = _diagnostic(store, source, parameter)
    assert diagnostic.sensitivity_matrix_ref is not None
    return path, store, source, parameter, diagnostic.sensitivity_matrix_ref


def _read(case, *, matrix=None, **updates):
    path, _, source, parameter, original = case
    kwargs = dict(
        source_ref=source,
        response_slots={"balance": "government.balance"},
        parameter_center={parameter: 0.5},
        config=IdentifiabilityDiagnosticConfig(
            simulation_reps=2,
            bootstrap_reps=0,
            profile_grid_size=0,
            seed=29,
            finite_diff_rel_step=0.01,
        ),
    )
    kwargs.update(updates)
    return _load_execute_response_matrix(FileSystemCAS(path / "cas"), matrix or original, **kwargs)


def _changed_matrix(case, change, *, inputs=None):
    _, store, _, _, original = case
    payload = from_canonical_bytes(store.get_bytes(original))
    change(payload)
    from polisyos.core.canon import CanonSpec

    return store.put_json(
        payload,
        PutOptions(
            kind=original.kind,
            media_type=original.media_type,
            schema=store.get_manifest(original).artifact_schema,
            inputs=store.get_manifest(original).inputs if inputs is None else inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "unit",
        "parameter_unit",
        "missing_input",
        "extra_input",
        "wrong_hash",
        "wrong_manifest",
        "fake_ref",
        "changed_source",
        "slot",
        "model",
        "axis",
        "jacobian",
        "fisher",
        "seed",
        "missing_replay",
    ],
)
def test_actual_cas_basis_mutations_refuse_before_state_load(response_case, monkeypatch, mutation):
    def change(payload):
        basis = payload["response_basis"]
        source = basis["source_inputs"]
        if mutation == "unit":
            basis["moment_units"]["balance"]["currency"] = "UAH"
        elif mutation == "parameter_unit":
            basis["parameter_units"][basis["parameter_names"][0]]["base"] = "percent"
        elif mutation == "missing_input":
            del source["bound_state"]
        elif mutation == "extra_input":
            source["unexpected"] = source["source"]
        elif mutation == "wrong_hash":
            source["source"]["content_sha256"] = "sha256:" + "f" * 64
        elif mutation == "wrong_manifest":
            source["source"]["manifest_sha256"] = "sha256:" + "f" * 64
        elif mutation == "fake_ref":
            source["source"]["ref"]["artifact_id"] = "sha256:" + "f" * 64
        elif mutation == "changed_source":
            source["source"]["ref"] = source["model"]["ref"]
        elif mutation == "slot":
            basis["response_slots"]["balance"] = "global.tax_rate"
        elif mutation == "model":
            source["model"] = source["data"]
        elif mutation == "axis":
            payload["moment_names"] = ["unrelated"]
        elif mutation == "jacobian":
            payload["jacobian"] = [[999.0]]
        elif mutation == "fisher":
            payload["fisher_information"] = [[999.0]]
        elif mutation == "seed":
            basis["replays"][0]["seed"] += 1
        elif mutation == "missing_replay":
            basis["replays"].pop()

    matrix = _changed_matrix(response_case, change)
    # Basis/roster failures happen before protected state consumption. Numerical
    # matrix changes require reading the genuine states to recompute the oracle.
    if mutation not in {"jacobian", "fisher"}:

        def no_state(*args, **kwargs):
            pytest.fail("unvalidated response basis reached state loading")

        monkeypatch.setattr("polisyos.foundry.execute.executor.load_state_snapshot", no_state)
    with pytest.raises(ValueError):
        _read(response_case, matrix=matrix)


def test_forged_unit_with_retained_markers_is_rejected(response_case):
    def forged(payload):
        payload["response_basis"]["moment_units"]["balance"]["currency"] = "UAH"

    matrix = _changed_matrix(response_case, forged)
    payload = from_canonical_bytes(response_case[1].get_bytes(matrix))
    assert payload["response_basis"]["profile"] == "execute_scalar_state_response_v1"
    assert payload["response_basis"]["gate_eligible"] is False
    assert payload["jacobian"][0][0] == pytest.approx(4.0, rel=2e-5)
    with pytest.raises(ValueError, match="basis differs"):
        _read(response_case, matrix=matrix)


@pytest.mark.parametrize("mutation", ["missing", "extra", "duplicate"])
def test_manifest_exact_input_roster_is_consumed(response_case, mutation):
    _, store, _, _, original = response_case
    inputs = list(store.get_manifest(original).inputs)
    from polisyos.core.artifacts.manifest import InputRef

    if mutation == "missing":
        inputs.pop()
    elif mutation == "extra":
        inputs.append(inputs[0].model_copy(update={"role": "response.extra"}))
    else:
        inputs.append(InputRef(artifact_id=inputs[1].artifact_id, role=inputs[0].role))
    matrix = _changed_matrix(response_case, lambda payload: None, inputs=inputs)
    with pytest.raises(ValueError, match="manifest input roster"):
        _read(response_case, matrix=matrix)


@pytest.mark.parametrize("update", ["center", "config", "slot"])
def test_caller_expected_contract_is_recomputed(response_case, update):
    parameter = response_case[3]
    kwargs = {}
    if update == "center":
        kwargs["parameter_center"] = {parameter: 0.4}
    elif update == "config":
        kwargs["config"] = IdentifiabilityDiagnosticConfig(
            simulation_reps=2,
            bootstrap_reps=0,
            profile_grid_size=0,
            seed=30,
            finite_diff_rel_step=0.01,
        )
    else:
        kwargs["response_slots"] = {"balance": "global.tax_rate"}
    with pytest.raises(ValueError, match="basis differs"):
        _read(response_case, **kwargs)


def test_real_changed_source_ref_is_not_old_response_basis(response_case, tmp_path):
    _, other, _ = _native_fixture(tmp_path, reported_income=(1.0, 1.0), store=response_case[1])
    with pytest.raises((ValueError, FileNotFoundError)):
        _read(response_case, source_ref=other)


def test_aggregate_reads_only_active_positions_and_rejects_drift_with_same_count(response_case):
    """Reopen actual changed snapshots, keeping the selected row count constant."""
    from polisyos.foundry.calibration.identifiability import (
        ActiveAgentSumBinding,
        _response_state_values,
    )

    path, store, source, _, _ = response_case
    simulation = SimulationResult.model_validate(from_canonical_bytes(store.get_bytes(source)))
    state = load_state_snapshot(store, snapshot_ref=simulation.state_snapshot_ref)
    selected_positions = bytes([1, 0])
    digest = hashlib.sha256(
        b"policyos.active_agent_mask.v1\0" + (2).to_bytes(8, "big") + selected_positions
    ).hexdigest()
    binding = ActiveAgentSumBinding(
        source_slot_id="agents.income",
        state_path="agents.income",
        unit_id="usd",
        capacity=2,
        active_count=1,
        active_mask_sha256="sha256:" + digest,
    )

    def observe(mask, income):
        changed = state.replace(
            agents=state.agents.replace(active=jnp.asarray(mask), income=jnp.asarray(income))
        )
        ref = put_state_snapshot(store, state=changed, step=1, return_selected_profile=True)
        persisted = simulation.model_copy(
            update={"state_snapshot_ref": StateSnapshotRef.model_validate(ref.model_dump())}
        )
        return _response_state_values(
            FileSystemCAS(path / "cas"),
            persisted,
            {"value": binding.state_path},
            {"value": binding},
        )

    assert observe([True, False], [3.5, 900.0]) == {"value": 3.5}
    assert observe([True, False], [2.0, -800.0]) == {"value": 2.0}
    with pytest.raises(ValueError, match="population differs"):
        observe([False, True], [3.5, 3.5])
    with pytest.raises(ValueError, match="nonempty active population"):
        observe([False, False], [3.5, 3.5])
    with pytest.raises(ValueError, match="source vector must align"):
        observe([True, False], [3.5])


@pytest.mark.parametrize(
    "slot",
    [
        "agents.income",
        "aggregate.active_sum_v1.government.balance",
        "aggregate.active_sum_v1.agents.reported_income",
        "aggregate.active_sum_v1.aggregate.active_sum_v1.agents.income",
    ],
)
def test_unbound_or_nonadditive_aggregate_does_not_reach_execute(response_case, monkeypatch, slot):
    _, store, source, parameter, _ = response_case

    def no_execute(*args, **kwargs):
        pytest.fail("unresolved aggregate reached execute")

    monkeypatch.setattr("polisyos.foundry.execute.api.execute", no_execute)
    with pytest.raises(ValueError, match="unsupported|invalid response slot"):
        identifiability_diagnostic(
            store,
            simulation_result_ref=source,
            observed_moment_bundle={"balance": 0.0, "total": 0.0},
            parameter_center={parameter: 0.5},
            response_slots={"balance": "government.balance", "total": slot},
            config=IdentifiabilityDiagnosticConfig(bootstrap_reps=0, profile_grid_size=0),
        )


def test_unknown_partial_response_refuses_without_dropping_known_slots(response_case, monkeypatch):
    _, store, source, parameter, _ = response_case

    def no_execute(*args, **kwargs):
        pytest.fail("unknown response slot reached execute")

    monkeypatch.setattr("polisyos.foundry.execute.api.execute", no_execute)
    with pytest.raises(ValueError, match="unsupported scalar"):
        identifiability_diagnostic(
            store,
            simulation_result_ref=source,
            observed_moment_bundle={"balance": 0.0, "unknown": 0.0},
            parameter_center={parameter: 0.5},
            response_slots={
                "balance": "government.balance",
                "unknown": "not.registered",
            },
            config=IdentifiabilityDiagnosticConfig(bootstrap_reps=0, profile_grid_size=0),
        )


def test_native_constant_response_is_not_invented(tmp_path):
    store, source, parameter = _native_fixture(tmp_path, reported_income=(0.0, 0.0))
    diagnostic = _diagnostic(store, source, parameter)
    payload = from_canonical_bytes(store.get_bytes(diagnostic.sensitivity_matrix_ref))
    assert payload["jacobian"] == [[0.0]]
    assert "zero_summary_sensitivity" in diagnostic.blocking_reasons
    assert payload["response_basis"]["gate_eligible"] is False


def test_original_affine_callback_zero_baseline_is_separate_math_control(response_case):
    _, store, source, _, _ = response_case
    diagnostic = identifiability_diagnostic(
        store,
        simulation_result_ref=source,
        observed_moment_bundle={"y": 0.0},
        parameter_center={"x": 2.0},
        summary_evaluator=lambda theta, seed: {"y": theta["x"] - 2},
        config=IdentifiabilityDiagnosticConfig(
            simulation_reps=2, bootstrap_reps=0, profile_grid_size=0
        ),
    )
    payload = from_canonical_bytes(store.get_bytes(diagnostic.sensitivity_matrix_ref))
    np.testing.assert_allclose(payload["jacobian"], [[1.0]])
    assert "response_basis" not in payload


def test_native_state_response_resource_scaling_keeps_declared_units(tmp_path):
    store, source, parameter = _native_fixture(tmp_path, reported_income=(2000.0, 2000.0))
    diagnostic = _diagnostic(store, source, parameter)
    payload = from_canonical_bytes(store.get_bytes(diagnostic.sensitivity_matrix_ref))
    assert payload["jacobian"][0][0] == pytest.approx(4000.0, rel=2e-5)
    assert payload["response_basis"]["moment_units"]["balance"]["currency"] == "USD"
    # Changing numerical currency amounts rescales derivative, not its unit tag.
    assert Fraction(4000, 4) == 1000


def test_actual_fresh_child_reads_persisted_native_basis(response_case):
    import hashlib
    import importlib
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    path, _, source, parameter, matrix = response_case
    module_names = (
        "polisyos",
        "polisyos.foundry",
        "polisyos.foundry.calibration",
        "polisyos.foundry.execute",
        "polisyos.foundry.execute.api",
        "polisyos.foundry.calibration.identifiability",
    )
    package = importlib.import_module("polisyos")
    package_root = Path(package.__file__).resolve().parent
    expected_sources = {}
    for module_name in module_names:
        module = importlib.import_module(module_name)
        module_spec = module.__spec__
        assert module_spec is not None
        assert module_spec.origin is not None
        module_path = Path(module.__file__).resolve()
        spec_path = Path(module_spec.origin).resolve()
        assert module_path == spec_path
        assert module_path.is_file()
        assert module_path.is_relative_to(package_root)
        expected_sources[module_name] = {
            "origin": str(module_path),
            "sha256": hashlib.sha256(module_path.read_bytes()).hexdigest(),
        }

    request = json.dumps(
        {
            "cas": str(path / "cas"),
            "source": source.model_dump(mode="json"),
            "matrix": matrix.model_dump(mode="json"),
            "parameter": parameter,
            "expected_sources": expected_sources,
        }
    )
    child = r"""
import hashlib, importlib, json, pathlib, sys
request=json.loads(sys.argv[1])
expected=request['expected_sources']
origins={}
spec_origins={}
hashes={}
for name, binding in expected.items():
    module=importlib.import_module(name)
    module_spec=module.__spec__
    if module_spec is None or module_spec.origin is None:
        raise AssertionError(f'{name} has no concrete import origin')
    origin=pathlib.Path(module.__file__).resolve()
    spec_origin=pathlib.Path(module_spec.origin).resolve()
    if origin != spec_origin:
        raise AssertionError(f'{name} __file__ and spec origin differ: {origin} != {spec_origin}')
    digest=hashlib.sha256(origin.read_bytes()).hexdigest()
    if str(origin) != binding['origin']:
        raise AssertionError(f'{name} origin differs: {origin} != {binding["origin"]}')
    if digest != binding['sha256']:
        raise AssertionError(f'{name} bytes differ: {digest} != {binding["sha256"]}')
    origins[name]=str(origin)
    spec_origins[name]=str(spec_origin)
    hashes[name]=digest
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.contracts.foundry import SimulationResultRef
from polisyos.foundry.calibration.identifiability import _load_execute_response_matrix, IdentifiabilityDiagnosticConfig
payload=_load_execute_response_matrix(FileSystemCAS(request['cas']), ArtifactRef.model_validate(request['matrix']),
    source_ref=SimulationResultRef.model_validate(request['source']), response_slots={'balance':'government.balance'},
    parameter_center={request['parameter']:0.5}, config=IdentifiabilityDiagnosticConfig(
    simulation_reps=2,bootstrap_reps=0,profile_grid_size=0,seed=29,finite_diff_rel_step=0.01))
print(json.dumps({'jacobian':payload['jacobian'],'profile':payload['response_basis']['profile'],
    'gate_eligible':payload['response_basis']['gate_eligible'],'origins':origins,
    'spec_origins':spec_origins,'sha256':hashes,'executable':str(pathlib.Path(sys.executable).absolute())}))
"""
    result = subprocess.run(
        [sys.executable, "-c", child, request],
        capture_output=True,
        text=True,
        timeout=60,
        env=os.environ.copy(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    answer = json.loads(result.stdout.strip().splitlines()[-1])
    assert answer["jacobian"][0][0] == pytest.approx(4.0, rel=2e-5)
    assert answer["gate_eligible"] is False
    assert answer["executable"] == str(Path(sys.executable).absolute())
    expected_origins = {name: binding["origin"] for name, binding in expected_sources.items()}
    expected_hashes = {name: binding["sha256"] for name, binding in expected_sources.items()}
    assert answer["origins"] == expected_origins
    assert answer["spec_origins"] == expected_origins
    assert answer["sha256"] == expected_hashes
    print("FRESH_CHILD_REQUEST=" + request)
    print(
        "FRESH_CHILD_RESULT="
        + json.dumps(
            {
                "returncode": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "executable": sys.executable,
            }
        )
    )
    print("FRESH_CHILD_RESPONSE=" + json.dumps(answer))


def test_axis_order_is_bound_on_actual_two_slot_response(response_case):
    _, store, source, parameter, _ = response_case
    config = IdentifiabilityDiagnosticConfig(
        simulation_reps=2,
        bootstrap_reps=0,
        profile_grid_size=0,
        seed=29,
        finite_diff_rel_step=0.01,
    )
    slots = {"balance": "government.balance", "rate": "global.tax_rate"}
    diagnostic = identifiability_diagnostic(
        store,
        simulation_result_ref=source,
        observed_moment_bundle={"balance": 0.0, "rate": 0.125},
        parameter_center={parameter: 0.5},
        response_slots=slots,
        config=config,
    )
    payload = _load_execute_response_matrix(
        store,
        diagnostic.sensitivity_matrix_ref,
        source_ref=source,
        response_slots=slots,
        parameter_center={parameter: 0.5},
        config=config,
    )
    np.testing.assert_allclose(payload["jacobian"], [[4.0], [0.0]], rtol=2e-5)
    with pytest.raises(ValueError, match="basis differs"):
        _load_execute_response_matrix(
            store,
            diagnostic.sensitivity_matrix_ref,
            source_ref=source,
            response_slots=dict(reversed(list(slots.items()))),
            parameter_center={parameter: 0.5},
            config=config,
        )


def test_actual_altered_source_bytes_refuse_before_state_load(response_case, tmp_path, monkeypatch):
    import shutil

    from polisyos.core.artifacts.store import ArtifactIntegrityError

    path, original_store, source, parameter, matrix = response_case
    assert admit_execution_source(original_store, source).mode == "single_step_basis"
    copied = tmp_path / "cas"
    shutil.copytree(path / "cas", copied)
    store = FileSystemCAS(copied)
    blob, _ = store._paths(source.artifact_id)
    blob.write_bytes(blob.read_bytes() + b" ")

    def no_state(*args, **kwargs):
        pytest.fail("altered CAS source reached state load")

    monkeypatch.setattr("polisyos.foundry.execute.executor.load_state_snapshot", no_state)
    with pytest.raises(ArtifactIntegrityError) as refusal:
        _load_execute_response_matrix(
            store,
            matrix,
            source_ref=source,
            response_slots={"balance": "government.balance"},
            parameter_center={parameter: 0.5},
            config=IdentifiabilityDiagnosticConfig(
                simulation_reps=2,
                bootstrap_reps=0,
                profile_grid_size=0,
                seed=29,
                finite_diff_rel_step=0.01,
            ),
        )
    assert type(refusal.value) is ArtifactIntegrityError


def test_selected_replay_basis_view_cannot_be_downgraded(response_case, monkeypatch):
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.canon import CanonSpec
    from polisyos.foundry.calibration.identifiability import (
        _response_basis_inputs,
        _response_identity,
        _ResponseBasis,
    )

    _, store, source, parameter, matrix = response_case
    payload = from_canonical_bytes(store.get_bytes(matrix))
    basis = _ResponseBasis.model_validate(payload["response_basis"])
    record = basis.replays[-1]
    result_ref = ArtifactRef.model_validate(record.result.ref.model_dump(mode="python"))
    result_payload = from_canonical_bytes(store.get_bytes(result_ref))
    result_payload["execution_input_basis_ref"]["manifest_profile_sha256"] = None
    result_manifest = store.get_manifest(result_ref)
    inputs = [
        item.model_copy(update={"manifest_profile_sha256": None})
        if item.role == "execution_input_basis"
        else item
        for item in result_manifest.inputs
    ]
    downgraded_result_ref = store.put_json(
        result_payload,
        PutOptions(
            kind=result_ref.kind,
            media_type=result_ref.media_type,
            schema=result_manifest.artifact_schema,
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    replacement = record.model_copy(
        update={"result": _response_identity(store, downgraded_result_ref)}
    )
    changed_basis = basis.model_copy(
        update={
            "replays": tuple(
                replacement if replay == record else replay for replay in basis.replays
            )
        }
    )
    changed_payload = dict(payload)
    changed_payload["response_basis"] = changed_basis.model_dump(mode="json")
    changed_matrix_ref = store.put_json(
        changed_payload,
        PutOptions(
            kind=matrix.kind,
            media_type=matrix.media_type,
            schema=store.get_manifest(matrix).artifact_schema,
            inputs=_response_basis_inputs(changed_basis),
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False),
    )

    def no_state(*args, **kwargs):
        pytest.fail("downgraded execution-basis selected view reached state loading")

    monkeypatch.setattr("polisyos.foundry.execute.executor.load_state_snapshot", no_state)
    with pytest.raises(ValueError, match="execution_source_basis_selected_profile_missing"):
        _load_execute_response_matrix(
            store,
            changed_matrix_ref,
            source_ref=source,
            response_slots={"balance": "government.balance"},
            parameter_center={parameter: 0.5},
            config=IdentifiabilityDiagnosticConfig(
                simulation_reps=2,
                bootstrap_reps=0,
                profile_grid_size=0,
                seed=29,
                finite_diff_rel_step=0.01,
            ),
        )


@pytest.mark.parametrize("mutation", ["missing", "wrong", "duplicate", "extra"])
def test_actual_replay_manifest_lineage_is_verified(response_case, monkeypatch, mutation):
    from polisyos.core.artifacts.manifest import ArtifactRef, InputRef
    from polisyos.core.canon import CanonSpec
    from polisyos.foundry.calibration.identifiability import (
        _response_basis_inputs,
        _response_identity,
        _ResponseBasis,
    )

    _, store, source, _, matrix = response_case
    payload = from_canonical_bytes(store.get_bytes(matrix))
    record = payload["response_basis"]["replays"][-1]
    result_ref = ArtifactRef.model_validate(record["result"]["ref"])
    result_payload = from_canonical_bytes(store.get_bytes(result_ref))
    result_manifest = store.get_manifest(result_ref)
    inputs = [item for item in result_manifest.inputs if item.role != "input.input_bindings_ref"]
    if mutation == "wrong":
        inputs.append(InputRef(artifact_id=source.artifact_id, role="input.input_bindings_ref"))
    elif mutation in {"duplicate", "extra"}:
        inputs.extend(
            item for item in result_manifest.inputs if item.role == "input.input_bindings_ref"
        )
        inputs.append(
            InputRef(
                artifact_id=source.artifact_id,
                role="input.input_bindings_ref" if mutation == "duplicate" else "unexpected.extra",
            )
        )
    corrupt_result = store.put_json(
        result_payload,
        PutOptions(
            kind=result_ref.kind,
            media_type=result_ref.media_type,
            schema=result_manifest.artifact_schema,
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    record["result"] = _response_identity(store, corrupt_result).model_dump(mode="json")
    basis = _ResponseBasis.model_validate(payload["response_basis"])
    corrupt_matrix = store.put_json(
        payload,
        PutOptions(
            kind=matrix.kind,
            media_type=matrix.media_type,
            schema=store.get_manifest(matrix).artifact_schema,
            inputs=_response_basis_inputs(basis),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )

    def no_state(*args, **kwargs):
        pytest.fail("forged native replay lineage reached state load")

    monkeypatch.setattr("polisyos.foundry.execute.executor.load_state_snapshot", no_state)
    expected_errors = {
        "missing": "execution_source_requires_one_edge:input.input_bindings_ref",
        "wrong": "execution_source_edge_profile_missing:input.input_bindings_ref",
        "duplicate": "execution_source_simulation_result_duplicate_input_role",
        "extra": "lineage mismatch",
    }
    with pytest.raises(ValueError, match=expected_errors[mutation]):
        _read(response_case, matrix=corrupt_matrix)


@pytest.mark.parametrize("target", ["initial", "replay"])
def test_nested_state_npz_bytes_are_verified_before_state_interpretation(
    response_case, tmp_path, monkeypatch, target
):
    import shutil

    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.artifacts.store import ArtifactIntegrityError
    from polisyos.core.contracts.foundry import StateSnapshot

    path, _, source, parameter, matrix = response_case
    copied = tmp_path / "cas"
    shutil.copytree(path / "cas", copied)
    store = FileSystemCAS(copied)
    assert admit_execution_source(store, source).mode == "single_step_basis"
    payload = from_canonical_bytes(store.get_bytes(matrix))
    if target == "initial":
        wrapper_ref = ArtifactRef.model_validate(
            payload["response_basis"]["source_inputs"]["bound_state"]["ref"]
        )
    else:
        result_ref = ArtifactRef.model_validate(
            payload["response_basis"]["replays"][-1]["result"]["ref"]
        )
        result = SimulationResult.model_validate(from_canonical_bytes(store.get_bytes(result_ref)))
        wrapper_ref = result.state_snapshot_ref
    wrapper = StateSnapshot.model_validate(from_canonical_bytes(store.get_bytes(wrapper_ref)))
    blob, _ = store._paths(wrapper.state_ref.artifact_id)
    blob.write_bytes(blob.read_bytes() + b" ")

    def no_state(*args, **kwargs):
        pytest.fail("unverified nested state blob reached state interpretation")

    monkeypatch.setattr("polisyos.foundry.execute.executor.load_state_snapshot", no_state)
    with pytest.raises(ArtifactIntegrityError) as refusal:
        _load_execute_response_matrix(
            store,
            matrix,
            source_ref=source,
            response_slots={"balance": "government.balance"},
            parameter_center={parameter: 0.5},
            config=IdentifiabilityDiagnosticConfig(
                simulation_reps=2,
                bootstrap_reps=0,
                profile_grid_size=0,
                seed=29,
                finite_diff_rel_step=0.01,
            ),
        )
    assert type(refusal.value) is ArtifactIntegrityError


def _reselect_with_ledger(store, output_simulation_ref, new_edge):
    output_simulation = SimulationResult.model_validate(
        get_json_artifact(ensure_ir_artifact_store(store), output_simulation_ref)
    )
    propagated_report_ref = output_simulation.propagation_report_ref
    report_manifest = store.get_manifest(propagated_report_ref)
    ledger_edge = next(
        edge for edge in report_manifest.inputs if edge.role == "draw_outcome_ledger"
    )
    # Keep the exact real report bytes and replace only the selected ledger edge.
    altered_report_ref = store.put_bytes(
        store.get_bytes(propagated_report_ref),
        PutOptions(
            kind=report_manifest.kind,
            media_type=report_manifest.media_type,
            schema=report_manifest.artifact_schema,
            producer=report_manifest.producer,
            canon=report_manifest.canon,
            inputs=[edge for edge in report_manifest.inputs if edge != ledger_edge]
            + ([new_edge] if new_edge is not None else []),
        ),
        return_selected_profile=True,
    )
    assert altered_report_ref.artifact_id == propagated_report_ref.artifact_id
    assert (
        altered_report_ref.manifest_profile_sha256 != propagated_report_ref.manifest_profile_sha256
    )
    return _reselect_report(store, output_simulation_ref, output_simulation, altered_report_ref)


def _reselect_report(store, output_simulation_ref, output_simulation, altered_report_ref):
    simulation_manifest = store.get_manifest(output_simulation_ref)
    selected = output_simulation.model_copy(update={"propagation_report_ref": altered_report_ref})
    return store.put_json(
        selected.to_artifact_payload(),
        PutOptions(
            kind=simulation_manifest.kind,
            media_type=simulation_manifest.media_type,
            schema=simulation_manifest.artifact_schema,
            producer=simulation_manifest.producer,
            inputs=[
                input_ref_from_artifact_ref(altered_report_ref, role=edge.role)
                if edge.role == "propagation_report"
                else edge
                for edge in simulation_manifest.inputs
            ],
        ),
        return_selected_profile=True,
    )


def _assert_single_draw_foundry_graph_binding(
    tmp_path, store, simulation_result_ref, view, *, draw_index: int, foreign_draw_index: int
):
    """Bind one Scientist draw through a selected semantic input and real graph."""
    from collections.abc import Mapping
    from dataclasses import replace
    from decimal import Decimal

    from polisyos.common.async_tools import run_coro_sync
    from polisyos.core.artifacts import validate_core_model_json_artifact
    from polisyos.core.artifacts.async_store import ensure_async_artifact_store
    from polisyos.core.contracts.epoch import load_verified_epoch_statement
    from polisyos.core.contracts.execution_plan import ExecutionPlan, MethodDagNode
    from polisyos.core.contracts.foundry import (
        MethodExecutionBundle,
        MethodOutputConsumptionRecord,
    )
    from polisyos.core.contracts.method_input import (
        MethodOutputInputPortSource,
        RegistrySlotInputPortSource,
    )
    from polisyos.core.contracts.model_input_requirements import (
        ModelInputPhysicalEncoding,
        ModelInputPortDeclaration,
        load_model_input_obligation_set,
        load_model_input_port_declaration,
        load_program_graph_input_interface,
        persist_model_input_port_declaration,
    )
    from polisyos.core.contracts.semantic_input_binding import (
        ResolvedInputBindingManifest,
        ResolvedMeasurementInput,
        persist_resolved_input_binding_manifest,
    )
    from polisyos.core.contracts.variable_binding import (
        ScopedMeasurementOccurrence,
        SelectedVariableBindingRef,
    )
    from polisyos.data_forge.domains.catalog.knowledge.measurement_binding import (
        assess_measurement_to_model_candidate,
    )
    from polisyos.fabric.data_plane.orchestrator import _build_snapshot_from_evidence_async
    from polisyos.fabric.evidence import build_evidence_bundle, persist_evidence_bundle
    from polisyos.foundry.data_plane.bindings import build_input_bindings
    from polisyos.foundry.execute.api import execute as execute_foundry
    from polisyos.foundry.methods.base import ComputeBackend, MethodKind, SideEffectProfile
    from polisyos.foundry.methods.catalog.policy.accounting import PeriodFlowToStock
    from polisyos.foundry.methods.registry import MethodRegistry
    from polisyos.foundry.uncertainty import (
        load_single_draw_input_witness,
        persist_single_draw_execution_binding,
        persist_single_draw_input_witness,
    )
    from polisyos.ir.trinity.loaders import load_trinity_bundle_artifact
    from polisyos.runtime.quality.acquisition_executor import AdmissionPassport
    from polisyos.scientist.nodes.builtins.simulate.uncertainty_source_projection import (
        _persist_verified_state_slot_draw_input_witness,
        read_verified_single_draw_execution_binding,
    )
    from tests._helpers.program_graph_tax_subsidy_input import (
        prepare_program_graph_tax_subsidy_input_case,
    )
    from tests._helpers.selected_method_output_input import (
        persist_and_compile_selected_method_output_plan,
    )
    from tests._helpers.semantic_epoch_native import make_native_multivariable_active_projections
    from tests.unit.foundry.runtime.test_execute_input_bindings import (
        _context,
        _interface,
        _preflight,
        _stock_declaration_in_source_scope,
    )

    subject_ids = ("government.balance",)
    witness_ref = _persist_verified_state_slot_draw_input_witness(
        store, simulation_result_ref, draw_index=draw_index, subject_ids=subject_ids
    )
    witness = load_single_draw_input_witness(store, witness_ref)
    assert witness.draw_index == draw_index
    (column,) = witness.columns
    missing_draw_index = max(view.joint_draw_indices, default=-1) + 1
    with pytest.raises(ValueError, match="single_draw_index_not_in_selected_draw_ledger"):
        _persist_verified_state_slot_draw_input_witness(
            store, simulation_result_ref, draw_index=missing_draw_index, subject_ids=subject_ids
        )
    base_signature = PeriodFlowToStock.signature
    base_metadata = PeriodFlowToStock.metadata
    base_input = base_signature.get_input_slot("period_flow")
    base_output = base_signature.get_output_slot("result")
    assert base_input is not None and base_output is not None
    producer_input = replace(base_input, name="balance")
    producer_output = replace(base_output, name="balance_output")
    consumer_input = replace(producer_output, name="balance_input")
    consumer_output = replace(base_output, name="combined")

    def probe_method(name, input_slot, output_slot, calculate):
        signature = replace(
            base_signature,
            namespace="tests.single_draw_probe",
            name=name,
            version="1.0.0",
            input_slots=frozenset({input_slot}),
            output_slots=frozenset({output_slot}),
            parameters=(),
            kind=MethodKind.PURE,
            backend=ComputeBackend.NUMPY,
            patch_targets=(),
            supports_jit=False,
            supports_vmap=False,
            supports_grad=False,
        )
        metadata = replace(
            base_metadata,
            description=f"Test-only scalar transfer probe {name}.",
            equations={output_slot.name: "controlled_test_fixture_arithmetic"},
            assumptions={"empirical_status": "not_established"},
            output_interpretation="Test fixture only; no policy or domain claim.",
            side_effect_profile=SideEffectProfile.NONE,
        )

        def pure_step(state, params):
            del params
            values = (
                {key: float(np.asarray(value).item()) for key, value in state.items()}
                if isinstance(state, Mapping)
                else {input_slot.name: float(np.asarray(state).item())}
            )
            return {output_slot.name: np.float64(calculate(values))}

        return type(
            f"SingleDrawProbe_{name}",
            (PeriodFlowToStock,),
            {
                "signature": signature,
                "metadata": metadata,
                "side_effect_profile": SideEffectProfile.NONE,
                "runtime_stack": ("numpy",),
                "pure_step": staticmethod(pure_step),
            },
        )

    producer = probe_method(
        "balance_source", producer_input, producer_output, lambda v: v["balance"]
    )
    consumer = probe_method(
        "consumer", consumer_input, consumer_output, lambda v: v["balance_input"] * 2
    )
    methods = (producer, consumer)
    registry = MethodRegistry.get_instance()
    case = None
    owner = None
    try:

        def draw_declaration(selected_store):
            base_ref = _stock_declaration_in_source_scope(selected_store)
            declaration = load_model_input_port_declaration(selected_store, base_ref)
            (base_port,) = declaration.ports
            assert base_port.physical_encoding is not None
            encoding = ModelInputPhysicalEncoding.model_validate(
                base_port.physical_encoding.model_dump(mode="python")
                | {"max_absolute_error": Decimal("0.000001")}
            )
            port = base_port.model_copy(update={"physical_encoding": encoding})
            return persist_model_input_port_declaration(
                selected_store, declaration.model_copy(update={"ports": (port,)})
            )

        case = prepare_program_graph_tax_subsidy_input_case(
            tmp_path / "single-draw-foundry-case",
            opening_balance_usd=None,
            subsidy_targets=(),
            model_input_port_declaration_builder=draw_declaration,
            store=store,
        )
        for method in methods:
            registry.register(method, override=True)

        value = column.value
        owner = make_native_multivariable_active_projections(
            tmp_path / "single-draw-source",
            source_rows=[
                {
                    "country_code": "UA",
                    "year": 2022,
                    "opening_usd": value,
                    "condition_json": {
                        "population_ref": "population:treasury",
                        "jurisdiction_ref": "jurisdiction:fixture",
                        "time_period_basis": "calendar_year",
                    },
                }
            ],
            variable_specs=(
                {
                    "target_variable": "test.treasury.opening-stock",
                    "raw_field": "opening_usd",
                    "raw_unit": "usd",
                    "canonical_unit": "usd",
                    "unit_transform_ref": "fabric://units/usd-identity/v1",
                    "valid_min": min(value, 0.0) - 1.0,
                    "valid_max": max(value, 0.0) + 1.0,
                },
            ),
            artifact_store=store,
            return_selected_raw_profile=True,
        )
        projection = owner.projections["test.treasury.opening-stock"]
        (row,) = projection.observations
        passport = AdmissionPassport.model_validate(
            load_verified_epoch_statement(
                store=store,
                ref=projection.passport_ref,
                expected_kind="epoch.acquisition_passport_snapshot",
            )
        )
        plan = ExecutionPlan(
            schema_version="1.2",
            plan_id="single-draw-foundry-transfer-probe",
            method_dag=[
                MethodDagNode(
                    node_id="balance",
                    method_fqn=producer.signature.fqn,
                    method_version=producer.signature.version,
                    backend=producer.signature.execution_backend.value,
                    params={},
                    depends_on=[],
                    reads_slots=sorted(producer.signature.input_slot_names),
                    writes_slots=sorted(producer.signature.output_slot_names),
                    state_writes=[],
                    input_ports={
                        "balance": RegistrySlotInputPortSource(
                            source_kind="registry_slot", slot_id="government.balance"
                        )
                    },
                ),
                MethodDagNode(
                    node_id="consumer",
                    method_fqn=consumer.signature.fqn,
                    method_version=consumer.signature.version,
                    backend=consumer.signature.execution_backend.value,
                    params={},
                    depends_on=["balance"],
                    reads_slots=sorted(consumer.signature.input_slot_names),
                    writes_slots=sorted(consumer.signature.output_slot_names),
                    state_writes=[],
                    input_ports={
                        "balance_input": MethodOutputInputPortSource(
                            source_kind="method_output",
                            producer_node_id="balance",
                            output_slot_id="balance_output",
                        )
                    },
                ),
            ],
        )
        compiled = persist_and_compile_selected_method_output_plan(case, plan)
        assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
        (program_graph_ref,) = [
            item.ref for item in compiled.derived_refs if item.role == "program_graph"
        ]
        case = replace(
            case,
            exec_plan_ref=compiled.exec_plan_ref,
            program_graph_ref=program_graph_ref,
            compile_report_ref=compiled.compile_report_ref,
        )
        interface_ref = _interface(case)
        (port,) = load_program_graph_input_interface(store, interface_ref).ports
        preliminary_correspondence = assess_measurement_to_model_candidate(
            store,
            owner.overlay,
            receipt_ref=projection.receipt_ref,
            passport=passport,
            authority=owner.authority,
            observation_id=row.observation.observation_id,
            source_definition_ref=port.semantic_definition_ref,
            source_representation_ref=port.representation_ref,
            model_interface_ref=SelectedVariableBindingRef.model_validate(
                interface_ref.model_dump()
            ),
            port_id=port.port_id,
        )
        assert preliminary_correspondence.status == "candidate", (
            preliminary_correspondence.refusal_codes
        )
        occurrence_ref = preliminary_correspondence.occurrence_ref
        assert occurrence_ref is not None
        occurrence = validate_core_model_json_artifact(
            ScopedMeasurementOccurrence, store, occurrence_ref
        )
        source = store.put_json(
            {
                "measurement": {"value": Decimal(occurrence.canonical_value)},
            },
            PutOptions(
                kind="tests.single_draw.semantic_input",
                media_type="application/json",
                inputs=[
                    input_ref_from_artifact_ref(
                        occurrence_ref, role="binding.stock.occurrence:measurement.value"
                    )
                ],
            ),
            return_selected_profile=True,
        )
        evidence_ref = persist_evidence_bundle(
            store, build_evidence_bundle(sources=[source]), return_selected_profile=True
        )
        data_snapshot_ref = run_coro_sync(
            _build_snapshot_from_evidence_async(
                store=ensure_async_artifact_store(store),
                evidence_ref=evidence_ref,
                datasets_fetched=1,
                source="single_draw_catalog_stock_input",
            )
        )
        assert data_snapshot_ref is not None

        trinity = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), case.trinity_ref)
        trinity = trinity.model_copy(
            update={
                "model_spec": trinity.model_spec.model_copy(
                    update={
                        "data_snapshot_ref": str(data_snapshot_ref.artifact_id),
                        "registry_bundle_ref": str(case.registry_bundle_ref.artifact_id),
                    }
                )
            }
        )
        candidate = PolicyCandidateSchema.from_trinity_bundle(
            trinity,
            candidate_id="single_draw_foundry_transfer_probe",
            metadata={"evidence_grade": "candidate", "purpose": "test-only graph transfer"},
        )
        candidate_inputs = [
            input_ref_from_artifact_ref(data_snapshot_ref, role="world_model_data_snapshot"),
            input_ref_from_artifact_ref(case.registry_bundle_ref, role="world_model_registry"),
        ]
        if case.model_input_port_declaration_ref is not None:
            candidate_inputs.append(
                input_ref_from_artifact_ref(
                    case.model_input_port_declaration_ref, role="model_input_port_declaration"
                )
            )
        candidate_ref = persist_policy_candidate_schema(
            store, candidate, inputs=candidate_inputs, return_selected_profile=True
        )
        trinity_inputs = [input_ref_from_artifact_ref(candidate_ref, role="policy_candidate")]
        if case.model_input_port_declaration_ref is not None:
            trinity_inputs.append(
                input_ref_from_artifact_ref(
                    case.model_input_port_declaration_ref, role="model_input_port_declaration"
                )
            )
        trinity_ref = persist_trinity_bundle_artifact(
            ensure_ir_artifact_store(store), trinity, inputs=trinity_inputs
        )
        case = replace(
            case,
            data_snapshot_ref=data_snapshot_ref,
            policy_candidate_ref=candidate_ref,
            trinity_ref=trinity_ref,
        )
        compiled = persist_and_compile_selected_method_output_plan(case, plan)
        assert compiled.ok and compiled.exec_plan_ref is not None, compiled.notes
        (program_graph_ref,) = [
            item.ref for item in compiled.derived_refs if item.role == "program_graph"
        ]
        case = replace(
            case,
            exec_plan_ref=compiled.exec_plan_ref,
            program_graph_ref=program_graph_ref,
            compile_report_ref=compiled.compile_report_ref,
        )

        interface_ref = _interface(case)
        (port,) = load_program_graph_input_interface(store, interface_ref).ports
        preflight = _preflight(
            case,
            interface_ref,
            _context(case),
            steps=(0,),
        )
        correspondence = assess_measurement_to_model_candidate(
            store,
            owner.overlay,
            receipt_ref=projection.receipt_ref,
            passport=passport,
            authority=owner.authority,
            observation_id=row.observation.observation_id,
            source_definition_ref=port.semantic_definition_ref,
            source_representation_ref=port.representation_ref,
            model_interface_ref=SelectedVariableBindingRef.model_validate(
                interface_ref.model_dump()
            ),
            port_id=port.port_id,
        )
        assert correspondence.status == "candidate", correspondence.refusal_codes
        occurrence_ref = correspondence.occurrence_ref
        correspondence_ref = correspondence.correspondence_basis_ref
        assert occurrence_ref is not None and correspondence_ref is not None
        obligation_set, _ = load_model_input_obligation_set(store, preflight.obligation_set_ref)
        (obligation_ref,) = obligation_set.obligation_refs
        measurement = ResolvedMeasurementInput(
            binding_id="stock",
            model_input_obligation_ref=SelectedVariableBindingRef.model_validate(
                obligation_ref.model_dump()
            ),
            selected_occurrence_ref=occurrence_ref,
            correspondence_ref=correspondence_ref,
            source_path="measurement.value",
        )
        selection = ResolvedInputBindingManifest(
            data_snapshot_ref=SelectedVariableBindingRef.model_validate(
                data_snapshot_ref.model_dump()
            ),
            model_input_obligation_set_ref=SelectedVariableBindingRef.model_validate(
                preflight.obligation_set_ref.model_dump()
            ),
            measurements=(measurement,),
        )
        selection_ref = persist_resolved_input_binding_manifest(store, selection)
        bindings = build_input_bindings(
            store,
            data_snapshot_ref=data_snapshot_ref,
            registry_bundle_ref=case.registry_bundle_ref,
            resolved_binding_manifest_ref=selection_ref,
            return_selected_profile=True,
        )
        case = replace(
            case,
            input_bindings_ref=bindings.input_bindings_ref,
            bound_state_snapshot_ref=bindings.bound_state_snapshot_ref,
        )
        executed = execute_foundry(
            store,
            ExecuteRequest(
                exec_plan_ref=case.exec_plan_ref,
                input_bindings_ref=bindings.input_bindings_ref,
                registry_bundle_ref=case.registry_bundle_ref,
                exec_config=FoundryExecConfig(seed=29),
                return_selected_profile=True,
            ),
        )
        assert executed.ok, executed.notes
        assert executed.method_execution_bundle_ref is not None
        binding_ref = persist_single_draw_execution_binding(
            store,
            witness_ref=witness_ref,
            input_bindings_ref=bindings.input_bindings_ref,
            method_execution_bundle_ref=executed.method_execution_bundle_ref,
            consumer_node_id="consumer",
            consumer_output_slot_id="combined",
        )
        fresh = FileSystemCAS(store.root)
        record = read_verified_single_draw_execution_binding(fresh, binding_ref)
        bound_witness = load_single_draw_input_witness(fresh, record.witness_ref)
        assert bound_witness.draw_index == draw_index
        assert record.candidate_only and not record.gate_eligible
        assert not record.joint_candidate_eligible
        assert tuple(branch.subject_id for branch in record.branches) == subject_ids
        assert tuple(branch.producer_node_id for branch in record.branches) == ("balance",)
        assert record.consumer_method_fqn == consumer.signature.fqn
        assert record.consumer_output_value == pytest.approx(column.value * 2, rel=1e-6)

        original_bundle = validate_core_model_json_artifact(
            MethodExecutionBundle, store, executed.method_execution_bundle_ref
        )
        producer_occurrence = next(
            item for item in original_bundle.occurrences if item.node_id == "balance"
        )
        consumer_occurrence = next(
            item for item in original_bundle.occurrences if item.node_id == "consumer"
        )
        assert producer_occurrence.dispatch is not None
        assert consumer_occurrence.dispatch is not None
        assert record.branches[0].producer_input_state_status == (
            producer_occurrence.dispatch.input_state_status
        )
        assert record.branches[0].producer_input_state_limitation == (
            producer_occurrence.dispatch.input_state_limitation
        )
        assert record.consumer_input_state_status == consumer_occurrence.dispatch.input_state_status
        assert record.consumer_input_state_limitation == (
            consumer_occurrence.dispatch.input_state_limitation
        )
        assert record.consumer_input_state_status == "not_established"
        assert record.consumer_input_state_limitation is not None
        (consumption_record,) = tuple(original_bundle.method_output_consumptions or ())
        assert isinstance(consumption_record, MethodOutputConsumptionRecord)
        assert consumption_record.producer_node_id == producer_occurrence.node_id == "balance"
        assert consumption_record.producer_occurrence_id == producer_occurrence.occurrence_id
        assert consumption_record.producer_invocation_id == producer_occurrence.invocation_id
        assert consumption_record.producer_method_fqn == producer.signature.fqn
        assert consumption_record.producer_method_version == producer.signature.version
        assert (
            consumption_record.producer_method_abi_digest == producer_occurrence.method_abi_digest
        )
        assert consumption_record.producer_output_slot_id == "balance_output"
        assert consumption_record.consumer_node_id == consumer_occurrence.node_id == "consumer"
        assert consumption_record.consumer_occurrence_id == consumer_occurrence.occurrence_id
        assert consumption_record.consumer_invocation_id == consumer_occurrence.invocation_id
        assert consumption_record.consumer_method_fqn == consumer.signature.fqn
        assert consumption_record.consumer_method_version == consumer.signature.version
        assert (
            consumption_record.consumer_method_abi_digest == consumer_occurrence.method_abi_digest
        )
        assert consumption_record.consumer_input_slot_id == "balance_input"
        branch = record.branches[0]
        assert branch.draw_value == bound_witness.columns[0].value == column.value
        assert branch.producer_output_value == pytest.approx(column.value, rel=1e-7)
        assert consumption_record.producer_output_ref.model_dump(mode="json") == (
            branch.producer_output_ref.model_dump(mode="json")
        )
        assert consumption_record.producer_value_sha256 == branch.producer_output_value_sha256
        assert (
            consumption_record.consumer_argument_value_sha256
            == branch.consumer_argument_value_sha256
            == consumption_record.producer_value_sha256
        )
        bundle_manifest = store.get_manifest(executed.method_execution_bundle_ref)

        def persist_bundle_variant(variant):
            return store.put_json(
                variant,
                PutOptions(
                    kind=bundle_manifest.kind,
                    media_type=bundle_manifest.media_type,
                    schema=bundle_manifest.artifact_schema,
                    producer=bundle_manifest.producer,
                    canon=bundle_manifest.canon,
                    inputs=list(bundle_manifest.inputs),
                ),
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )

        consumption = tuple(original_bundle.method_output_consumptions or ())
        assert len(consumption) == 1
        missing_link_ref = persist_bundle_variant(
            original_bundle.model_copy(update={"method_output_consumptions": ()})
        )
        with pytest.raises(ValueError, match="single_draw_consumer_branch_count_mismatch"):
            persist_single_draw_execution_binding(
                store,
                witness_ref=witness_ref,
                input_bindings_ref=bindings.input_bindings_ref,
                method_execution_bundle_ref=missing_link_ref,
                consumer_node_id="consumer",
                consumer_output_slot_id="combined",
            )

        (consumer_row,) = consumer_occurrence.dispatch.input_slot_values
        changed_row = consumer_row.model_copy(update={"value_sha256": "0" * 64})
        changed_dispatch = consumer_occurrence.dispatch.model_copy(
            update={"input_slot_values": (changed_row,)}
        )
        changed_occurrence = consumer_occurrence.model_copy(update={"dispatch": changed_dispatch})
        changed_bundle = original_bundle.model_copy(
            update={
                "occurrences": tuple(
                    changed_occurrence if item.node_id == "consumer" else item
                    for item in original_bundle.occurrences
                )
            }
        )
        changed_consumer_ref = persist_bundle_variant(changed_bundle)
        with pytest.raises(
            ValueError, match="method_execution_bundle_output_consumption_input_mismatch"
        ):
            persist_single_draw_execution_binding(
                store,
                witness_ref=witness_ref,
                input_bindings_ref=bindings.input_bindings_ref,
                method_execution_bundle_ref=changed_consumer_ref,
                consumer_node_id="consumer",
                consumer_output_slot_id="combined",
            )

        substituted = witness.model_copy(
            update={"columns": (column.model_copy(update={"value": column.value + 1.0}),)}
        )
        substituted_ref = persist_single_draw_input_witness(store, substituted)
        with pytest.raises(ValueError, match="single_draw_semantic_source_value_mismatch"):
            persist_single_draw_execution_binding(
                store,
                witness_ref=substituted_ref,
                input_bindings_ref=bindings.input_bindings_ref,
                method_execution_bundle_ref=executed.method_execution_bundle_ref,
                consumer_node_id="consumer",
                consumer_output_slot_id="combined",
            )
        foreign_draw_ref = _persist_verified_state_slot_draw_input_witness(
            store,
            simulation_result_ref,
            draw_index=foreign_draw_index,
            subject_ids=subject_ids,
        )
        foreign = load_single_draw_input_witness(store, foreign_draw_ref)
        assert foreign.draw_index == foreign_draw_index
        assert foreign.columns[0].value != column.value
        with pytest.raises(ValueError, match="single_draw_semantic_source_value_mismatch"):
            persist_single_draw_execution_binding(
                store,
                witness_ref=foreign_draw_ref,
                input_bindings_ref=bindings.input_bindings_ref,
                method_execution_bundle_ref=executed.method_execution_bundle_ref,
                consumer_node_id="consumer",
                consumer_output_slot_id="combined",
            )
        return record.branches[0].draw_value
    finally:
        for method in methods:
            registry.unregister(method.signature.fqn)
        if owner is not None:
            owner.overlay.close()
        if case is not None:
            case.close()


def _assert_joint_state_slot_replay(
    tmp_path, store, source_simulation_ref, parameter, report_ref, execute_node
):
    from polisyos.scientist.nodes.builtins.simulate.uncertainty_source_projection import (
        VerifiedStateSlotDrawProjection,
        load_science_simulation_result_subject_uncertainty_projection,
    )

    income = "aggregate.active_sum_v1.agents.income"
    slots = {"balance": "government.balance", "rate": "global.tax_rate", "disposable": income}
    diagnostic = identifiability_diagnostic(
        store,
        simulation_result_ref=source_simulation_ref,
        observed_moment_bundle={"balance": 0.0, "rate": 0.125, "disposable": 0.0},
        parameter_center={parameter: 0.5},
        response_slots=slots,
        config=IdentifiabilityDiagnosticConfig(
            simulation_reps=2,
            bootstrap_reps=0,
            profile_grid_size=0,
            seed=29,
            finite_diff_rel_step=0.01,
        ),
    )
    selected = attach_identifiability_diagnostic_ref(
        store,
        simulation_result_ref=source_simulation_ref,
        diagnostic_ref=diagnostic.diagnostic_ref,
    )

    case = (tmp_path, store, source_simulation_ref, parameter, diagnostic.sensitivity_matrix_ref)
    candidate = load_execute_response_basis_candidate(FileSystemCAS(tmp_path / "cas"), selected)
    binding = candidate.aggregate_bindings["disposable"]
    assert binding.source_slot_id == "agents.income"
    assert binding.subject_id == income
    assert binding.capacity == binding.active_count == 2
    assert binding.unit_id == "usd" and binding.state_path == "agents.income"
    assert binding.population == "active_positions_per_snapshot_v1"
    assert binding.reducer == "sum"
    assert candidate.fitted_moments["disposable"] == 0.0
    assert candidate.jacobian[candidate.moment_names.index("disposable")][0] == pytest.approx(
        -4.0, rel=2e-5
    )
    for field, replacement in (
        ("active_mask_sha256", "sha256:" + "0" * 64),
        ("active_count", 1),
        ("unit_id", "ratio"),
        ("state_path", "agents.reported_income"),
        ("source_slot_id", "agents.reported_income"),
    ):
        changed_matrix = _changed_matrix(
            case,
            lambda data, change={field: replacement}: data["response_basis"]["aggregate_bindings"][
                "disposable"
            ].update(change),
        )
        with pytest.raises(ValueError, match="aggregate|response basis"):
            _read(case, matrix=changed_matrix, response_slots=slots)

    def read(ref, subject="government.balance"):
        return load_science_simulation_result_subject_uncertainty_projection(
            FileSystemCAS(tmp_path / "cas"),
            ref,
            subject_kind="state_slot",
            subject_id=subject,
        )

    prior = None
    single_draw_checked = False
    for index, order in enumerate((list(slots.values()), list(reversed(slots.values())))):
        outcome, _ = execute_node(
            selected_report_ref=report_ref,
            run_id=f"joint-state-slot-{index}",
            source_ref=selected,
            subjects=order,
        )
        assert outcome.status == "ok", outcome.error
        result_ref = outcome.state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF]
        view = read(result_ref)
        assert isinstance(view, VerifiedStateSlotDrawProjection), view.limitation_codes
        assert view.candidate_only and not view.gate_eligible
        assert "calibration_source_attestation_not_established" in view.limitation_codes
        assert view.joint_draw_indices == tuple(range(100))
        assert [item.subject_id for item in view.joint_columns] == order
        samples = {item.subject_id: item.samples for item in view.joint_columns}
        if not single_draw_checked:
            graph_draw_population = (17, 18)
            assert graph_draw_population == tuple(range(17, 19))
            assert set(graph_draw_population) <= set(view.joint_draw_indices)
            bound_draws = []
            for draw_index, foreign_draw_index in ((17, 18), (18, 17)):
                actual = _assert_single_draw_foundry_graph_binding(
                    tmp_path / f"single-draw-graph-{draw_index}",
                    store,
                    result_ref,
                    view,
                    draw_index=draw_index,
                    foreign_draw_index=foreign_draw_index,
                )
                assert actual == samples["government.balance"][draw_index]
                bound_draws.append(draw_index)
            assert tuple(bound_draws) == graph_draw_population
            single_draw_checked = True
        assert len(set(samples["government.balance"])) > 1
        assert set(samples["global.tax_rate"]) == {0.125}
        assert all(len(column) == 100 for column in samples.values())
        aggregate_column = view.joint_columns[order.index(income)]
        assert aggregate_column.aggregation == binding
        assert view.joint_columns[order.index("government.balance")].aggregation is None
        assert len(set(samples[income])) > 1
        # This specific transfer conserves money row by row. The reported
        # cross-moment must agree with an independent centered calculation.
        deposits = np.asarray(samples["government.balance"])
        incomes = np.asarray(samples[income])
        np.testing.assert_allclose(incomes, -deposits, atol=0.0, rtol=2e-5)
        matrix = np.asarray(view.joint_population_covariance)
        np.testing.assert_allclose(
            matrix, np.cov([samples[key] for key in order], bias=True), atol=0.0, rtol=1e-12
        )
        covariance = matrix[order.index(income), order.index("government.balance")]
        assert covariance < 0.0
        shifted = np.roll(incomes, 1)
        assert sorted(shifted) == sorted(incomes)
        assert not np.allclose(shifted, -deposits, atol=0.0, rtol=2e-5)
        assert not np.isclose(
            np.cov(shifted, deposits, bias=True)[0, 1], covariance, atol=0.0, rtol=1e-12
        )
        aggregate_view = read(result_ref, income)
        assert isinstance(aggregate_view, VerifiedStateSlotDrawProjection)
        assert aggregate_view.envelope.metadata["uncertainty_subject"]["aggregation"] == (
            binding.model_dump(mode="json")
        )
        assert aggregate_view.joint_population_covariance == view.joint_population_covariance
        if prior is not None:
            assert prior == samples
        prior = samples
        peer = read(result_ref, "global.tax_rate")
        assert isinstance(peer, VerifiedStateSlotDrawProjection), peer.limitation_codes
        assert peer.draw_ledger_ref == view.draw_ledger_ref
        assert peer.joint_columns == view.joint_columns
        assert view.draw_ledger_ref.manifest_profile_sha256 is not None

    # An authentic Gaussian draw ledger keeps its own schema version. Replacing
    # only the aggregate descriptor must invalidate the pair, even for a reader
    # selecting the unmodified scalar balance.
    simulation = SimulationResult.model_validate(from_canonical_bytes(store.get_bytes(result_ref)))
    selected_report = simulation.propagation_report_ref
    report_manifest = store.get_manifest(selected_report)
    assert report_manifest.artifact_schema.version == "1.4"
    for mutation in ("drop", "population", "ledger"):
        raw_report = from_canonical_bytes(store.get_bytes(selected_report))
        assert raw_report["draw_outcome_provenance"]["schema_version"] == "1.1"
        assert raw_report["state_aggregates"] == {income: binding.model_dump(mode="json")}
        if mutation == "drop":
            raw_report.pop("state_aggregates")
        elif mutation == "population":
            raw_report["state_aggregates"][income]["active_count"] = 1
        else:
            raw_report["draw_outcome_provenance"]["schema_version"] = "1.0"
        substituted_report = store.put_json(
            raw_report,
            PutOptions(
                kind=report_manifest.kind,
                media_type=report_manifest.media_type,
                schema=report_manifest.artifact_schema,
                producer=report_manifest.producer,
                inputs=report_manifest.inputs,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        changed = _reselect_report(store, result_ref, simulation, substituted_report)
        for subject in ("government.balance", income):
            refused = read(changed, subject)
            assert not isinstance(refused, VerifiedStateSlotDrawProjection)
            assert not refused.gate_eligible
            if mutation != "population":
                assert refused.limitation_codes == ("source_owner_validation_refused",)
                assert refused.envelope is None
            elif subject == income:
                assert (
                    "state_slot_projection_chain_invalid:envelope:aggregation"
                    in refused.limitation_codes
                )
                assert refused.envelope is None
            else:
                assert "draw_basis_revalidation_refused" in refused.limitation_codes
                assert refused.envelope == view.envelope
    assert read(result_ref) == view

    # Keep the selected envelope and simulation payload unchanged. Remove,
    # redirect or add only a different output's manifest edge.
    manifest = store.get_manifest(result_ref)
    peer_role = "state_slot_envelope.global.tax_rate"
    kept = [edge for edge in manifest.inputs if edge.role != peer_role]
    assert len(kept) == len(manifest.inputs) - 1
    for replacement in (
        kept,
        [*kept, input_ref_from_artifact_ref(view.envelope_ref, role=peer_role)],
        [
            *manifest.inputs,
            input_ref_from_artifact_ref(view.envelope_ref, role="state_slot_envelope.extra"),
        ],
    ):
        changed = store.put_bytes(
            store.get_bytes(result_ref),
            PutOptions(
                kind=manifest.kind,
                media_type=manifest.media_type,
                schema=manifest.artifact_schema,
                producer=manifest.producer,
                canon=manifest.canon,
                inputs=replacement,
            ),
            return_selected_profile=True,
        )
        assert changed.artifact_id == result_ref.artifact_id
        assert changed.manifest_profile_sha256 != result_ref.manifest_profile_sha256
        refused = read(changed)
        assert refused.envelope == view.envelope
        assert not isinstance(refused, VerifiedStateSlotDrawProjection)
        assert "draw_basis_revalidation_refused" in refused.limitation_codes
        assert "draw_success_ledger_missing" in refused.limitation_codes
        assert not refused.gate_eligible
    # A valid ledger can describe different successful rows per output.
    # The common subset must not be presented as the full original sample.
    from polisyos.foundry.uncertainty.monte_carlo import MonteCarloDrawOutcomeLedger

    joint_ledger_ref = ArtifactRef.model_validate(view.draw_ledger_ref.model_dump(mode="python"))
    ledger_manifest = store.get_manifest(joint_ledger_ref)
    raw = from_canonical_bytes(store.get_bytes(joint_ledger_ref))
    raw["output_success_draw_indices_by_metric"]["global.tax_rate"] = list(range(1, 100))
    raw["output_failure_draw_indices_by_metric"]["global.tax_rate"] = [0]
    raw["fully_successful_draw_count"] = 99
    partial = MonteCarloDrawOutcomeLedger.model_validate_json(json.dumps(raw))
    partial_ref = store.put_json(
        partial,
        PutOptions(
            kind=ledger_manifest.kind,
            media_type=ledger_manifest.media_type,
            schema=ledger_manifest.artifact_schema,
            producer=ledger_manifest.producer,
            inputs=ledger_manifest.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    changed = _reselect_with_ledger(
        store, result_ref, input_ref_from_artifact_ref(partial_ref, role="draw_outcome_ledger")
    )
    refused = read(changed)
    assert refused.envelope == view.envelope
    assert not isinstance(refused, VerifiedStateSlotDrawProjection)
    assert "draw_basis_revalidation_refused" in refused.limitation_codes
    assert not refused.gate_eligible
    assert read(result_ref) == view


@pytest.mark.parametrize("scoped_subset", [False, True], ids=["legacy", "scoped-subset"])
def test_native_response_calibration_report_reaches_fresh_state_slot_consumer(
    tmp_path, monkeypatch, scoped_subset
):
    store, source_simulation_ref, parameter = _native_fixture(
        tmp_path,
        unrelated_point=scoped_subset,
        # Center both flow and balance so binary32 can resolve the narrow calibration.
        income=(1.0, 1.0) if scoped_subset else (10.0, 10.0),
    )
    diagnostic = _diagnostic(store, source_simulation_ref, parameter)
    assert diagnostic.diagnostic_ref is not None
    selected_simulation_ref = attach_identifiability_diagnostic_ref(
        store,
        simulation_result_ref=source_simulation_ref,
        diagnostic_ref=diagnostic.diagnostic_ref,
    )
    response = load_execute_response_basis_candidate(store, selected_simulation_ref)
    assert isinstance(response, ExecuteResponseBasisCandidate)
    registry_ref = response.source_inputs["registry"].ref
    execution_plan_ref = response.source_inputs["exec_plan"].ref
    program_graph_ref = response.source_inputs["program"].ref
    base_state_ref = StateSnapshotRef.model_validate(
        response.source_inputs["bound_state"].ref.model_dump(mode="python")
    )
    registry = load_registry_bundle_content(store, registry_ref)
    execution_plan = ExecPlan.model_validate(
        get_json_artifact(ensure_ir_artifact_store(store), execution_plan_ref)
    )
    program_graph = ProgramGraph.model_validate(
        get_json_artifact(ensure_ir_artifact_store(store), program_graph_ref)
    )
    base_state = load_state_snapshot(store, snapshot_ref=base_state_ref)

    node_id, _, parameter_id = parameter.rpartition(".")

    def load_parameter_payload(ref):
        assert isinstance(ref, ArtifactRef)
        return get_json_artifact(ensure_ir_artifact_store(store), ref)

    calibration_config = CalibrationConfig(
        targets=[
            CalibrationTarget(
                target_id="balance",
                model_metric_path="government.balance",
                fabric_query=None,
            )
        ],
        trainables=[TrainableParamRef(node_id=node_id, param_id=parameter_id)],
        steps=1,
        max_steps=1,
        learning_rate=1e-10,
        seed=29,
        hessian={"enabled": True, "max_params": 1},
    )
    calibrator = Calibrator(
        CalibratorInputs(
            config=calibration_config,
            program_graph=program_graph,
            exec_plan=execution_plan,
            base_state=base_state,
            mechanism_registry=registry.mechanism_registry,
            slot_registry=registry.slot_registry,
            merge_registry=registry.merge_registry,
            selector_field_registry=registry.selector_field_registry,
            parameter_loader=load_parameter_payload,
            constraint_registry=registry.constraint_registry,
            raw_targets={"balance": [response.fitted_moments["balance"]]},
            controls_seq=jnp.asarray([0]),
            exec_plan_ref=execution_plan_ref,
            registry_bundle_ref=registry_ref,
            mechanism_registry_ref=response.source_inputs["registry.mechanism_registry"].ref,
            units_registry=registry.units_registry,
            units_registry_ref=response.source_inputs["registry.units_registry"].ref,
            base_state_snapshot_ref=base_state_ref,
        )
    )
    report, report_ref = calibrator.run_and_persist(store)
    assert report_ref.manifest_profile_sha256 is not None
    assert report.uncertainty_envelopes is not None
    assert parameter in report.uncertainty_envelopes
    assert report.calibrated_params[parameter] == response.parameter_center[parameter]
    unrelated_parameter = "unrelated_tax.rate"
    if scoped_subset:
        # The native producer retains the unassigned point field without
        # inventing its uncertainty or broadening the selected coordinate.
        assert report.schema_version == "2.2"
        assert report.uncertainty_field_scope == (parameter,)
        assert report.coordinate_projection is not None
        assert report.coordinate_projection_status == "complete"
        assert report.coordinate_projection.field_order == (parameter,)
        assert report.coordinate_projection.coordinate_order == (parameter,)
        assert report.coordinate_projection.matrix == ((1.0,),)
        assert set(report.calibrated_params) == {parameter, unrelated_parameter}
        assert report.calibrated_params[unrelated_parameter] == 0.0
        assert set(report.uncertainty_envelopes) == {parameter}
        assert unrelated_parameter not in (report.uncertainty_envelope_refs or {})
        assert report.uncertainties is not None
        assert report.uncertainties.params == [parameter]
        assert (
            f"uncertainty_not_established_for_point_only_fields:{unrelated_parameter}"
            in report.diagnostics
        )
        restored = read_calibration_report_source(
            FileSystemCAS(tmp_path / "cas"), ref=report_ref
        ).require_value()
        assert restored.model_dump(mode="json") == report.model_dump(mode="json")
    else:
        assert report.schema_version == "2.0"
        assert report.uncertainty_field_scope is None
    report_manifest = store.get_manifest(report_ref)
    basis_edge = next(
        edge for edge in report_manifest.inputs if edge.role == "calibration_execution_input_basis"
    )
    basis_ref = ArtifactRef(
        artifact_id=basis_edge.artifact_id,
        kind="foundry.calibration_execution_input_basis",
        media_type="application/json",
        manifest_profile_sha256=basis_edge.manifest_profile_sha256,
    )
    calibration_basis = load_calibration_execution_input_basis(
        FileSystemCAS(tmp_path / "cas") if scoped_subset else store, basis_ref
    )
    assert calibration_basis.target_inputs[0].source_kind == "caller_raw_targets"
    assert calibration_basis.source_attestation_status == "not_established"
    if scoped_subset:
        assert calibration_basis.schema_version == "1.1"
        assert set(calibration_basis.report_envelope_sha256) == {parameter}

    def execute_node(
        *, selected_report_ref, run_id, source_ref=selected_simulation_ref, subjects=None
    ):
        intake_store = FileSystemCAS(tmp_path / "cas") if scoped_subset else store
        run_scope = "scoped-subset" if scoped_subset else "legacy"
        isolated_run_id = f"{run_id}-{run_scope}"
        run = RunContext.start(
            store=intake_store,
            registry_bundle=registry_ref,
            run_dir=tmp_path / "runs" / run_scope / run_id,
            run_id=isolated_run_id,
        )
        context = ExecutionContext(
            store=intake_store,
            run=run,
            logger=logging.getLogger(f"test.execute-response-bridge.{isolated_run_id}"),
        )
        state = ExperimentState(
            run_id=isolated_run_id,
            inputs=(
                {INPUT_CALIBRATION_REPORT_REF: selected_report_ref}
                if selected_report_ref is not None
                else {}
            ),
            artifacts_index={ARTIFACT_SIMULATION_RESULT_REF: source_ref},
            params={
                "propagation_response_basis": {
                    "schema_version": "1.0",
                    "state_slot_ids": ["government.balance"] if subjects is None else subjects,
                },
                "propagation_config": {
                    "preferred_method": "monte_carlo",
                    "mc_n_samples": 100,
                    "mc_batch_size": 100,
                    "mc_min_valid_samples": 50,
                },
            },
        )
        status = "failed"
        try:
            result = PropagateUncertaintyNode().execute(context, state)
            status = "ok" if result.status == "ok" else "failed"
            return result, state
        finally:
            run.finalize(status=status)

    outcome, input_state = execute_node(selected_report_ref=report_ref, run_id="b190-positive")
    assert outcome.status == "ok", outcome.error
    output_simulation_ref = outcome.state.artifacts_index[ARTIFACT_SIMULATION_RESULT_REF]
    output_simulation = SimulationResult.model_validate(
        get_json_artifact(ensure_ir_artifact_store(store), output_simulation_ref)
    )
    output_envelope_ref = output_simulation.uncertainty_envelopes["government.balance"]
    assert output_envelope_ref.manifest_profile_sha256 is not None
    propagated_report_ref = outcome.state.artifacts_index[ARTIFACT_PROPAGATION_REPORT_REF]
    propagated_report = get_json_artifact(ensure_ir_artifact_store(store), propagated_report_ref)
    assert propagated_report["methods"] == ["monte_carlo"]
    response_claim = propagated_report["response_basis_candidate"]
    assert response_claim["evidence_grade"] == "candidate"
    assert response_claim["gate_eligible"] is False
    assert response_claim["mapping_status"] == "candidate_only"
    assert response_claim["source_inputs"] == {
        role: identity.model_dump(mode="json")
        for role, identity in sorted(response.source_inputs.items())
    }
    assert "calibration_source_attestation_not_established" in response_claim["limitation_codes"]
    assert "calibration_uncertainty_law_not_authoritative" in response_claim["limitation_codes"]
    assert "external_parameter_unit_authority_not_established" in response_claim["limitation_codes"]
    assert propagated_report["state_slot_outputs"]["government.balance"]["envelope_ref"] == (
        output_envelope_ref.model_dump(mode="json")
    )
    projection = load_simulation_result_subject_uncertainty_projection(
        ensure_ir_artifact_store(FileSystemCAS(tmp_path / "cas")),
        output_simulation_ref,
        subject_kind="state_slot",
        subject_id="government.balance",
    )
    assert projection.envelope is not None
    assert projection.envelope_ref == output_envelope_ref
    assert projection.candidate_only is True
    assert projection.gate_eligible is False
    assert "execute_response_basis_revalidation_not_performed_by_ir" in (
        projection.limitation_codes
    )
    assert "draw_success_ledger_missing" in projection.limitation_codes
    assert projection.envelope.ci_width > 0.0
    # The real node persists the marker's returned Envelope directly; the fresh
    # selected reader must retain its candidate subject and source identities.
    assert projection.envelope.metadata["uncertainty_subject"] == {
        "kind": "state_slot",
        "id": "government.balance",
        "state_path": response.state_paths["balance"],
        "unit_id": response.moment_unit_ids["balance"],
    }
    projected_source = projection.envelope.metadata["state_slot_response_basis"]
    assert projected_source["calibration_report_ref"] == report_ref.model_dump(mode="json")
    assert projected_source["calibration_execution_input_basis_ref"] == basis_ref.model_dump(
        mode="json"
    )
    assert projected_source["selected_source_simulation_result_ref"] == (
        response.source_simulation_result_ref.model_dump(mode="json")
    )
    assert projected_source["state_response_moment"] == "balance"
    assert projection.envelope.metadata["candidate_only"] is True
    assert projection.envelope.gate_eligible is False
    assert float(base_state.tax_rate) == 0.125
    assert isinstance(projection.envelope.distribution_payload, PosteriorSamplesCarrier)
    report_manifest = store.get_manifest(propagated_report_ref)
    ledger_edge = next(
        edge for edge in report_manifest.inputs if edge.role == "draw_outcome_ledger"
    )
    assert ledger_edge.manifest_profile_sha256 is not None
    draw_ledger_ref = ArtifactRef(
        artifact_id=ledger_edge.artifact_id,
        kind="foundry.monte_carlo_draw_outcome_ledger",
        media_type="application/json",
        manifest_profile_sha256=ledger_edge.manifest_profile_sha256,
    )
    draw_ledger = get_json_artifact(
        ensure_ir_artifact_store(FileSystemCAS(tmp_path / "cas")), draw_ledger_ref
    )
    assert draw_ledger["evaluator_input_names"] == [parameter]
    rate_draws = draw_ledger["input_values_by_name"][parameter]
    assert len(rate_draws) == 100
    assert len(set(rate_draws)) > 1
    draw_indices = draw_ledger["output_success_draw_indices_by_metric"]["government.balance"]
    assert draw_indices == list(range(100))
    outcome_draws = projection.envelope.distribution_payload.samples
    assert len(outcome_draws) == len(draw_indices)
    assert len(set(outcome_draws)) > 1
    expected_balance_draws = tuple(float(np.float32(4.0 * rate - 2.0)) for rate in rate_draws)
    # In the f32 simulator the finite-difference slope is slightly below
    # four. Keep an independent bound against the law and an exact row check
    # against the actually recorded slope. No absolute tolerance at zero.
    np.testing.assert_allclose(
        outcome_draws,
        [expected_balance_draws[index] for index in draw_indices],
        rtol=16 * np.finfo(np.float32).eps,
        atol=0,
    )
    slope = response.jacobian[0][0]
    assert outcome_draws == tuple(
        float(np.float32(slope * (rate_draws[index] - 0.5))) for index in draw_indices
    )
    if scoped_subset:
        from polisyos.scientist.nodes.builtins.simulate.uncertainty_source_projection import (
            VerifiedStateSlotDrawProjection,
            load_science_simulation_result_subject_uncertainty_projection,
        )

        fresh = FileSystemCAS(tmp_path / "cas")
        verified = load_science_simulation_result_subject_uncertainty_projection(
            fresh,
            output_simulation_ref,
            subject_kind="state_slot",
            subject_id="government.balance",
        )
        assert isinstance(verified, VerifiedStateSlotDrawProjection), verified.limitation_codes
        assert verified.draw_basis_verification == "recomputed"
        assert verified.draw_ledger_ref.manifest_profile_sha256 == (
            ledger_edge.manifest_profile_sha256
        )
        assert verified.envelope == projection.envelope
        assert verified.envelope.confidence_level == 0.95
        assert verified.candidate_only is True
        assert verified.gate_eligible is False
        assert "draw_success_ledger_missing" not in verified.limitation_codes
        assert "draw_basis_verifier_missing" not in verified.limitation_codes
        assert "external_parameter_unit_authority_not_established" in verified.limitation_codes
        assert "calibration_source_attestation_not_established" in verified.limitation_codes

        assert verified.joint_columns == ()
        _assert_joint_state_slot_replay(
            tmp_path, store, source_simulation_ref, parameter, report_ref, execute_node
        )

        source_ledger_ref = draw_ledger_ref
        ledger = draw_ledger
        assert ledger["attempted_draw_count"] == 100
        assert ledger["output_success_draw_indices_by_metric"]["government.balance"] == list(
            range(100)
        )
        ledger_manifest = store.get_manifest(source_ledger_ref)
        foreign_ref = store.put_bytes(
            store.get_bytes(source_ledger_ref),
            PutOptions(
                kind=ledger_manifest.kind,
                media_type=ledger_manifest.media_type,
                schema=ledger_manifest.artifact_schema,
                producer=ledger_manifest.producer,
                canon=ledger_manifest.canon,
            ),
            return_selected_profile=True,
        )
        assert foreign_ref.artifact_id == source_ledger_ref.artifact_id
        assert foreign_ref.manifest_profile_sha256 != source_ledger_ref.manifest_profile_sha256

        assert ledger["evaluator_input_names"] == [parameter]
        forged_input = float(ledger["input_values_by_name"][parameter][0]) + 0.125
        ledger["input_values_by_name"][parameter][0] = forged_input
        ledger["sampled_input_sha256"][0] = sha256(
            parameter.encode() + b"\x00" + struct.pack(">d", forged_input)
        ).hexdigest()
        forged_ref = store.put_json(
            ledger,
            PutOptions(
                kind=ledger_manifest.kind,
                media_type=ledger_manifest.media_type,
                schema=ledger_manifest.artifact_schema,
                producer=ledger_manifest.producer,
                inputs=ledger_manifest.inputs,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        for edge, limitation in (
            (None, "draw_success_ledger_missing"),
            (
                input_ref_from_artifact_ref(foreign_ref, role="draw_outcome_ledger"),
                "draw_basis_revalidation_refused",
            ),
            (
                input_ref_from_artifact_ref(forged_ref, role="draw_outcome_ledger"),
                "draw_basis_revalidation_refused",
            ),
        ):
            altered = _reselect_with_ledger(store, output_simulation_ref, edge)
            refused = load_science_simulation_result_subject_uncertainty_projection(
                FileSystemCAS(tmp_path / "cas"),
                altered,
                subject_kind="state_slot",
                subject_id="government.balance",
            )
            assert refused.envelope == projection.envelope
            assert refused.gate_eligible is False
            assert "draw_basis_verifier_missing" in refused.limitation_codes
            assert limitation in refused.limitation_codes

        assert propagated_report["input_envelope_count"] == 1
        assert propagated_report["mapped_params"] == [parameter]
        assert set(
            propagated_report["state_slot_outputs"]["government.balance"]["input_envelope_sources"]
        ) == {parameter}
        assert response_claim["missing_parameter_envelopes"] == []
        assert unrelated_parameter not in response.parameter_names
        assert report.calibrated_params[unrelated_parameter] == 0.0

        # A genuine scoped report still requires its selected manifest view;
        # scope declaration is never a replacement for source admission.
        profileless, profileless_state = execute_node(
            selected_report_ref=report_ref.model_copy(update={"manifest_profile_sha256": None}),
            run_id="scoped-response-profileless-refusal",
        )
        assert profileless.status == "fail"
        assert profileless.error is not None
        assert profileless.error.code == "propagation_response_basis_invalid"
        assert profileless.artifacts == []
        assert profileless.state.artifacts_index == profileless_state.artifacts_index
        return

    # The SAME genuine scalar2.0 report is consumed by both public nodes.
    # A small real execute replay supplies welfare's existing fitted-override
    # source contract; it does not rerun calibration or its Hessian.
    from polisyos.core.artifacts import ArtifactID
    from polisyos.foundry.calibration import canonical_input_sha256, read_calibration_config_source
    from polisyos.scientist.nodes.builtins.simulate.propagate_welfare import PropagateWelfareNode
    from polisyos.scientist.nodes.builtins.state_keys import ARTIFACT_WELFARE_BUNDLE_REF

    source_admission = admit_execution_source(store, source_simulation_ref)
    assert source_admission.basis is not None
    fitted_override = store.put_json(
        ParameterOverrideBundle(
            overrides={node_id: {parameter_id: float(report.calibrated_params[parameter])}},
            sources={node_id: ["controlled_calibration_report_fixture"]},
            notes=["scalar_config_strict_intake_fixture"],
        ),
        PutOptions(
            kind=ParameterOverrideBundle.ARTIFACT_KIND,
            media_type=ParameterOverrideBundle.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=ParameterOverrideBundle.ARTIFACT_SCHEMA_NAME,
                version=ParameterOverrideBundle.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[input_ref_from_artifact_ref(report_ref, role="calibration_report")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    welfare_request = source_admission.basis.request.model_copy(
        update={
            "parameter_override_bundle_ref": ParameterOverrideBundleRef.model_validate(
                fitted_override.model_dump(mode="python")
            ),
            "return_selected_profile": True,
        }
    )
    welfare_execution = execute_foundry(store, welfare_request)
    assert welfare_execution.ok

    def welfare_node(selected_report_ref, run_id):
        run = RunContext.start(
            store=store, registry_bundle=registry_ref, run_dir=tmp_path / run_id, run_id=run_id
        )
        context = ExecutionContext(
            store=store, run=run, logger=logging.getLogger(f"scalar.config.{run_id}")
        )
        state = ExperimentState(
            run_id=run_id,
            inputs={INPUT_CALIBRATION_REPORT_REF: selected_report_ref},
            artifacts_index={
                ARTIFACT_SIMULATION_RESULT_REF: welfare_execution.simulation_result_ref
            },
            params={
                "welfare_config": {
                    "metric_order": [node_id],
                    "pe_response": {node_id: 1.0},
                    "weights": [1.0],
                    "pe_sensitivity": {node_id: {parameter: 1.0}},
                    "credible_method": "delta",
                },
                "propagation_config": {
                    "preferred_method": "delta",
                    "delta_covariance_jitter": 1e-6,
                },
            },
        )
        status = "failed"
        try:
            observed = PropagateWelfareNode().execute(context, state)
            status = "ok" if observed.status == "ok" else "failed"
        finally:
            run.finalize(status=status)
        if observed.status != "ok":
            return observed, None, None
        bundle_ref = observed.state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF]
        bundle = get_json_artifact(ensure_ir_artifact_store(store), bundle_ref)
        propagated = from_canonical_bytes(
            store.get_bytes(
                ArtifactID.model_validate(bundle["diagnostics"]["propagation_report_ref"])
            )
        )
        return observed, bundle, propagated

    scalar_positive_welfare = welfare_node(report_ref, "scalar-config-positive")
    config_source = read_calibration_config_source(
        store, inputs=store.get_manifest(report_ref).inputs
    )
    original_config_ref = config_source.ref
    assert original_config_ref is not None
    config_manifest = store.get_manifest(original_config_ref)
    bad_config = from_canonical_bytes(store.get_bytes(original_config_ref))
    bad_config["max_steps"] = str(bad_config["max_steps"])
    bad_config_ref = store.put_json(
        bad_config,
        PutOptions(
            kind=original_config_ref.kind,
            media_type=original_config_ref.media_type,
            schema=config_manifest.artifact_schema,
            inputs=config_manifest.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    bad_basis = calibration_basis.model_dump(mode="json")
    bad_basis["calibration_config_ref"] = bad_config_ref.model_dump(mode="json")
    for binding in bad_basis["runtime_input_roster"]:
        if binding["input_name"] == "config":
            binding["source_ref"] = bad_config_ref.model_dump(mode="json")
            binding["value_sha256"] = canonical_input_sha256(bad_config)
            binding["source_payload_sha256"] = binding["value_sha256"]
    basis_manifest = store.get_manifest(basis_ref)
    bad_basis_ref = store.put_json(
        bad_basis,
        PutOptions(
            kind=basis_ref.kind,
            media_type=basis_ref.media_type,
            schema=basis_manifest.artifact_schema,
            inputs=[
                input_ref_from_artifact_ref(bad_config_ref, role=edge.role)
                if edge.role == "calibration_config"
                else edge
                for edge in basis_manifest.inputs
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    current_report_manifest = store.get_manifest(report_ref)
    changed_edges = [
        input_ref_from_artifact_ref(bad_config_ref, role=edge.role)
        if edge.role == "calibration_config"
        else input_ref_from_artifact_ref(bad_basis_ref, role=edge.role)
        if edge.role == "calibration_execution_input_basis"
        else edge
        for edge in current_report_manifest.inputs
    ]
    bad_report_ref = store.put_bytes(
        store.get_bytes(report_ref),
        PutOptions(
            kind=report_ref.kind,
            media_type=report_ref.media_type,
            schema=current_report_manifest.artifact_schema,
            canon=current_report_manifest.canon,
            inputs=changed_edges,
        ),
        return_selected_profile=True,
    )
    # Observe BOTH consumers before any negative-property assertion.
    scalar_bad_welfare = welfare_node(bad_report_ref, "scalar-config-invalid-welfare")
    scalar_bad_response, scalar_bad_response_state = execute_node(
        selected_report_ref=bad_report_ref, run_id="scalar-config-invalid-response"
    )
    observed_config_statuses = {
        "welfare": (
            None
            if scalar_bad_welfare[2] is None
            else scalar_bad_welfare[2].get("source_execution_status")
        ),
        "response": (
            None
            if scalar_bad_response.error is None
            else scalar_bad_response.error.details.get("source_status")
        ),
    }
    assert config_source.status == "matched", config_source
    assert scalar_positive_welfare[0].status == "ok", scalar_positive_welfare[0].error
    assert scalar_positive_welfare[2]["source_execution_status"] != "mismatch", (
        scalar_positive_welfare[2]
    )
    assert outcome.status == "ok"  # Reuse the genuine response positive already executed above.
    assert bad_report_ref.artifact_id == report_ref.artifact_id
    assert bad_report_ref.manifest_profile_sha256 != report_ref.manifest_profile_sha256
    assert observed_config_statuses == {"welfare": "mismatch", "response": "mismatch"}, (
        "scalar_config_consumers_must_reject_numeric_strings",
        observed_config_statuses,
        scalar_bad_welfare[2],
        scalar_bad_response.error,
    )
    assert scalar_bad_welfare[1]["credible_interval"] is None
    assert scalar_bad_response.status == "fail"
    assert scalar_bad_response.artifacts == []
    assert scalar_bad_response.state.artifacts_index == scalar_bad_response_state.artifacts_index

    report_manifest = store.get_manifest(report_ref)
    foreign_version_ref = store.put_bytes(
        store.get_bytes(report_ref),
        PutOptions(
            kind=report_ref.kind,
            media_type=report_ref.media_type,
            schema=SchemaInfo(name="polisyos.foundry.CalibrationReport", version="9.9"),
            inputs=report_manifest.inputs,
            canon=report_manifest.canon,
        ),
        return_selected_profile=True,
    )
    assert foreign_version_ref.artifact_id == report_ref.artifact_id
    assert foreign_version_ref.manifest_profile_sha256 != report_ref.manifest_profile_sha256
    assert store.has_manifest_view(
        foreign_version_ref.artifact_id, foreign_version_ref.manifest_profile_sha256
    )
    foreign_outcome, foreign_state = execute_node(
        selected_report_ref=foreign_version_ref,
        run_id="b190-foreign-selected-report-version",
    )
    assert foreign_outcome.status == "fail"
    assert foreign_outcome.error is not None
    assert foreign_outcome.error.code == "propagation_response_basis_invalid"
    assert foreign_outcome.error.details["source_status"] == "mismatch"
    assert foreign_outcome.artifacts == []
    assert foreign_outcome.state.artifacts_index == foreign_state.artifacts_index
    for selection_case, expected_status in (
        ("profileless", "not_established"),
        ("duplicate", "mismatch"),
    ):
        basis_edges = [
            edge
            for edge in report_manifest.inputs
            if edge.role == "calibration_execution_input_basis"
        ]
        assert len(basis_edges) == 1
        inputs = [
            edge.model_copy(update={"manifest_profile_sha256": None})
            if selection_case == "profileless" and edge.role == "calibration_execution_input_basis"
            else edge
            for edge in report_manifest.inputs
        ]
        if selection_case == "duplicate":
            inputs.extend(basis_edges)
        selected_view = store.put_bytes(
            store.get_bytes(report_ref),
            PutOptions(
                kind=report_ref.kind,
                media_type=report_ref.media_type,
                schema=report_manifest.artifact_schema,
                canon=report_manifest.canon,
                inputs=inputs,
            ),
            return_selected_profile=True,
        )
        assert selected_view.artifact_id == report_ref.artifact_id
        status_outcome, status_state = execute_node(
            selected_report_ref=selected_view,
            run_id=f"b190-source-status-{selection_case}",
        )
        assert status_outcome.status == "fail"
        assert status_outcome.error.details["source_status"] == expected_status
        assert status_outcome.artifacts == []
        assert status_outcome.state.artifacts_index == status_state.artifacts_index
    config_edge = next(edge for edge in report_manifest.inputs if edge.role == "calibration_config")
    config_ref = ArtifactRef(
        artifact_id=config_edge.artifact_id,
        kind="foundry.calibration_config",
        media_type="application/json",
        manifest_profile_sha256=config_edge.manifest_profile_sha256,
    )
    stripped_basis_report_ref = put_calibration_report(
        store,
        report,
        inputs=[input_ref_from_artifact_ref(config_ref, role="calibration_config")],
    )
    stripped_outcome, stripped_state = execute_node(
        selected_report_ref=stripped_basis_report_ref,
        run_id="b190-missing-basis-edge",
    )
    assert stripped_outcome.status == "fail"
    assert stripped_outcome.error is not None
    assert stripped_outcome.error.code == "propagation_response_basis_invalid"
    assert "calibration_execution_input_basis" in stripped_outcome.error.message
    assert stripped_outcome.artifacts == []
    assert stripped_outcome.state.artifacts_index == stripped_state.artifacts_index

    wrong_base_state_checksum = (
        "0" * 64 if calibration_basis.base_state_checksum_sha256 != "0" * 64 else "1" * 64
    )
    corrupted_basis = type(calibration_basis).model_validate(
        {
            **calibration_basis.model_dump(mode="python"),
            "base_state_checksum_sha256": wrong_base_state_checksum,
        }
    )
    basis_input_edges = list(store.get_manifest(basis_ref).inputs)
    corrupted_basis_ref = put_calibration_execution_input_basis(
        store,
        corrupted_basis,
        inputs=basis_input_edges,
    )
    corrupted_basis_report_ref = put_calibration_report(
        store,
        report,
        inputs=[
            input_ref_from_artifact_ref(config_ref, role="calibration_config"),
            input_ref_from_artifact_ref(
                corrupted_basis_ref,
                role="calibration_execution_input_basis",
            ),
        ],
    )
    corrupted_basis_outcome, corrupted_basis_state = execute_node(
        selected_report_ref=corrupted_basis_report_ref,
        run_id="b190-corrupted-base-state-checksum",
    )
    assert corrupted_basis_outcome.status == "fail"
    assert corrupted_basis_outcome.error is not None
    assert corrupted_basis_outcome.error.code == "propagation_response_basis_invalid"
    assert "base_state_checksum_sha256 digest mismatch" in (corrupted_basis_outcome.error.message)
    assert corrupted_basis_outcome.artifacts == []
    assert corrupted_basis_outcome.state.artifacts_index == corrupted_basis_state.artifacts_index

    parameter_input_index = next(
        index
        for index, item in enumerate(calibration_basis.parameter_inputs)
        if item.node_id == node_id and parameter_id in item.parameter_ids
    )
    parameter_input = calibration_basis.parameter_inputs[parameter_input_index]
    assert parameter_input.source_ref is not None
    assert diagnostic.diagnostic_ref.manifest_profile_sha256 is not None
    corrupted_parameter_inputs = list(calibration_basis.parameter_inputs)
    corrupted_parameter_inputs[parameter_input_index] = type(parameter_input).model_validate(
        {
            **parameter_input.model_dump(mode="python"),
            "source_ref": diagnostic.diagnostic_ref.model_dump(mode="python"),
        }
    )
    corrupted_parameter_basis = type(calibration_basis).model_validate(
        {
            **calibration_basis.model_dump(mode="python"),
            "parameter_inputs": corrupted_parameter_inputs,
        }
    )
    parameter_edge_role = f"parameter_input.{parameter_input.ordinal}"
    corrupted_parameter_edges = [
        input_ref_from_artifact_ref(diagnostic.diagnostic_ref, role=parameter_edge_role)
        if edge.role == parameter_edge_role
        else edge
        for edge in basis_input_edges
    ]
    corrupted_parameter_basis_ref = put_calibration_execution_input_basis(
        store,
        corrupted_parameter_basis,
        inputs=corrupted_parameter_edges,
    )
    corrupted_parameter_report_ref = put_calibration_report(
        store,
        report,
        inputs=[
            input_ref_from_artifact_ref(config_ref, role="calibration_config"),
            input_ref_from_artifact_ref(
                corrupted_parameter_basis_ref,
                role="calibration_execution_input_basis",
            ),
        ],
    )
    corrupted_parameter_outcome, corrupted_parameter_state = execute_node(
        selected_report_ref=corrupted_parameter_report_ref,
        run_id="b190-foreign-parameter-input-source",
    )
    assert corrupted_parameter_outcome.status == "fail"
    assert corrupted_parameter_outcome.error is not None
    assert corrupted_parameter_outcome.error.code == "propagation_response_basis_invalid"
    assert "parameter input source differs from program node" in (
        corrupted_parameter_outcome.error.message
    )
    assert corrupted_parameter_outcome.artifacts == []
    assert (
        corrupted_parameter_outcome.state.artifacts_index
        == corrupted_parameter_state.artifacts_index
    )

    envelope = report.uncertainty_envelopes[parameter]
    change = (
        min(
            envelope.ci_upper - envelope.point_estimate,
            envelope.point_estimate - envelope.ci_lower,
        )
        / 4
    )
    assert change > 0.0
    altered_payload = envelope.model_dump(mode="python")
    altered_payload["point_estimate"] = envelope.point_estimate + change
    if isinstance(altered_payload["distribution_payload"], dict):
        altered_payload["distribution_payload"]["parameters"]["mean"] += change
    altered_envelope = type(envelope).model_validate(altered_payload)
    report_payload = report.model_dump(mode="python")
    report_payload["uncertainty_envelopes"] = {
        **report.uncertainty_envelopes,
        parameter: altered_envelope,
    }
    altered_report = CalibrationReport.model_validate(report_payload)
    altered_report_ref = put_calibration_report(
        store,
        altered_report,
        inputs=[
            input_ref_from_artifact_ref(config_ref, role="calibration_config"),
            input_ref_from_artifact_ref(
                basis_ref,
                role="calibration_execution_input_basis",
            ),
        ],
    )
    altered_outcome, altered_state = execute_node(
        selected_report_ref=altered_report_ref,
        run_id="b190-mutated-envelope-bytes",
    )
    assert altered_outcome.status == "fail"
    assert altered_outcome.error is not None
    assert altered_outcome.error.code == "propagation_response_basis_invalid"
    assert "calibration envelope changed" in altered_outcome.error.message
    assert altered_outcome.artifacts == []
    assert altered_outcome.state.artifacts_index == altered_state.artifacts_index

    profileless_report_ref = ArtifactRef(
        artifact_id=report_ref.artifact_id,
        kind=report_ref.kind,
        media_type=report_ref.media_type,
    )
    profileless_outcome, profileless_state = execute_node(
        selected_report_ref=profileless_report_ref,
        run_id="b190-profileless-report-ref",
    )
    assert profileless_outcome.status == "fail"
    assert profileless_outcome.error is not None
    assert profileless_outcome.error.code == "propagation_response_basis_invalid"
    assert profileless_outcome.error.details["source_status"] == "not_established"
    assert profileless_outcome.artifacts == []
    assert profileless_outcome.state.artifacts_index == profileless_state.artifacts_index

    from polisyos.foundry.calibration import read_calibration_execution_input_basis_source

    basis_manifest = store.get_manifest(basis_ref)
    unqualified_display_ref = store.put_bytes(
        store.get_bytes(basis_ref),
        PutOptions(
            kind=basis_ref.kind,
            media_type=basis_ref.media_type,
            schema=basis_manifest.artifact_schema,
            inputs=basis_manifest.inputs,
        ),
        return_selected_profile=True,
    )
    assert unqualified_display_ref.artifact_id == basis_ref.artifact_id
    assert store.get_manifest(unqualified_display_ref).canon is None
    display = load_calibration_execution_input_basis(
        FileSystemCAS(tmp_path / "cas"), unqualified_display_ref
    )
    assert display.model_dump(mode="json") == calibration_basis.model_dump(mode="json")
    qualified = read_calibration_execution_input_basis_source(
        FileSystemCAS(tmp_path / "cas"),
        ref=unqualified_display_ref,
    )
    assert qualified.status == "not_established"
    assert qualified.value is None

    # Actual node intake runs before execute-response candidate revalidation or
    # numerical propagation, including absence of the raw report reference.
    from polisyos.scientist.nodes.builtins.simulate import propagate_uncertainty as response_module

    numeric_payload = report.model_dump(mode="python")
    numeric_payload["total_loss"] = str(numeric_payload["total_loss"])
    numeric_ref = store.put_json(
        numeric_payload,
        PutOptions(
            kind=report_ref.kind,
            media_type=report_ref.media_type,
            schema=report_manifest.artifact_schema,
            inputs=report_manifest.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=False, exclude_none=False),
        return_selected_profile=True,
    )
    unavailable_ref = report_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "f" * 64}
    )
    assert not store.has_manifest_view(
        unavailable_ref.artifact_id, unavailable_ref.manifest_profile_sha256
    )
    cases = [
        ("absent", None, "not_established"),
        ("missing_view", unavailable_ref, "not_established"),
        ("numeric_string", numeric_ref, "mismatch"),
        ("missing_blob", report_ref, "not_established"),
    ]
    calls = []

    def no_candidate_evaluator(*_args, **_kwargs):
        calls.append("candidate")
        pytest.fail("unknown or malformed calibration source reached candidate revalidation")

    blob, _ = store._paths(report_ref.artifact_id)
    retained = blob.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(
            response_module, "load_execute_response_basis_candidate", no_candidate_evaluator
        )
        for condition, selected, expected in cases:
            if condition == "missing_blob":
                assert store.has_manifest_view(
                    report_ref.artifact_id, report_ref.manifest_profile_sha256
                )
                blob.unlink()
                assert store._layout.view_manifest_path(
                    report_ref.artifact_id, report_ref.manifest_profile_sha256
                ).is_file()
            try:
                refused, original = execute_node(
                    selected_report_ref=selected, run_id=f"b190-intake-{condition}"
                )
            finally:
                if condition == "missing_blob":
                    blob.write_bytes(retained)
            assert refused.status == "fail"
            assert refused.error.code == "propagation_response_basis_invalid"
            assert refused.error.details["source_status"] == expected
            assert refused.artifacts == []
            assert refused.state.artifacts_index == original.artifacts_index
    assert not calls


@pytest.mark.parametrize(
    ("scoped_subset", "tie_id"),
    [(False, None), (True, None), (False, "explicit_tie")],
    ids=["legacy", "scoped-subset", "tied-coordinate"],
)
def test_response_reader_does_not_reinterpret_new_batch_basis_as_v1_0(
    tmp_path, scoped_subset, tie_id
):
    import jax

    from polisyos.foundry.calibration import OrderedBatchCalibrationProfile
    from polisyos.scientist.nodes.builtins.simulate.propagate_uncertainty import (
        _InvalidResponseBasis,
        _load_calibration_response_source,
    )

    store, source, parameter = _native_fixture(tmp_path, unrelated_point=scoped_subset)
    diagnostic = _diagnostic(store, source, parameter)
    assert diagnostic.diagnostic_ref is not None
    selected = attach_identifiability_diagnostic_ref(
        store,
        simulation_result_ref=source,
        diagnostic_ref=diagnostic.diagnostic_ref,
    )
    response = load_execute_response_basis_candidate(store, selected)
    assert isinstance(response, ExecuteResponseBasisCandidate)
    source_basis = admit_execution_source(store, source).basis
    registry = load_registry_bundle_content(store, source_basis.runtime_registry_ref)
    graph = ProgramGraph.model_validate(
        from_canonical_bytes(store.get_bytes(source_basis.program_graph_ref))
    )
    plan = ExecPlan.model_validate(
        from_canonical_bytes(store.get_bytes(source_basis.exec_plan_ref))
    )
    base = load_state_snapshot(store, snapshot_ref=source_basis.base_state_snapshot_ref)
    node_id, _, parameter_id = parameter.rpartition(".")
    profile = OrderedBatchCalibrationProfile(
        row_ids=("a", "b"),
        states=jax.tree.map(lambda value: jnp.stack((value, value)), base),
        row_times=jnp.zeros(2, dtype=jnp.int32),
        row_keys=jax.random.split(jax.random.PRNGKey(29), 2),
        target_path="government_balance",
        targets=jnp.full(2, response.fitted_moments["balance"], dtype=jnp.float32),
        weights=jnp.ones(2, dtype=jnp.float32),
    )
    report, report_ref = Calibrator(
        CalibratorInputs(
            config=CalibrationConfig(
                targets=[
                    CalibrationTarget(
                        target_id="balance",
                        model_metric_path="government_balance",
                        loss={"relative": False},
                    )
                ],
                trainables=[
                    TrainableParamRef(node_id=node_id, param_id=parameter_id, tie_id=tie_id)
                ],
                max_steps=1,
                learning_rate=1e-10,
                hessian={"enabled": True, "max_params": 1},
            ),
            program_graph=graph,
            exec_plan=plan,
            base_state=base,
            mechanism_registry=registry.mechanism_registry,
            slot_registry=registry.slot_registry,
            merge_registry=registry.merge_registry,
            selector_field_registry=registry.selector_field_registry,
            constraint_registry=registry.constraint_registry,
            parameter_loader=lambda ref: from_canonical_bytes(store.get_bytes(ref)),
            exec_plan_ref=source_basis.exec_plan_ref,
            registry_bundle_ref=source_basis.runtime_registry_ref,
            mechanism_registry_ref=source_basis.runtime_registry_members.mechanism_registry,
            units_registry=registry.units_registry,
            units_registry_ref=source_basis.runtime_registry_members.units_registry,
            base_state_snapshot_ref=source_basis.base_state_snapshot_ref,
            ordered_batch_profile=profile,
        )
    ).run_and_persist(store)
    assert report.uncertainties is not None
    assert report.schema_version == ("2.3" if scoped_subset else "2.1")
    if scoped_subset:
        assert report.uncertainty_field_scope == (parameter,)
        assert report.coordinate_projection is not None
        assert report.coordinate_projection.field_order == (parameter,)
        assert report.coordinate_projection.coordinate_order == (parameter,)
        assert report.coordinate_projection.matrix == ((1.0,),)
        assert set(report.calibrated_params) == {parameter, "unrelated_tax.rate"}
        assert report.calibrated_params["unrelated_tax.rate"] == 0.0
    fresh = FileSystemCAS(tmp_path / "cas")
    from polisyos.foundry.calibration.execution_basis import replay_ordered_batch_report_projection

    replay_status, replay_limitations = replay_ordered_batch_report_projection(
        fresh, None, report_ref
    )
    if tie_id is not None:
        assert replay_status == "not_established"
        assert replay_limitations == ("ordered_scalar_hessian_objective_scope_not_established",)
    else:
        assert replay_status == "matched", replay_limitations
        assert replay_limitations == (
            ("ordered_hessian_is_unreplayed_curvature_diagnostic",)
            if scoped_subset
            else ("ordered_scalar_hessian_recomputed_non_authoritative",)
        )
    run = RunContext.start(
        store=fresh,
        registry_bundle=source_basis.runtime_registry_ref,
        run_id="R_batch_response_refusal",
    )
    context = ExecutionContext(
        store=fresh, run=run, logger=logging.getLogger("batch-response-refusal")
    )
    with pytest.raises(_InvalidResponseBasis, match="ordered_batch_response_basis_not_supported"):
        _load_calibration_response_source(context.store, report_ref, response)

    state = ExperimentState(
        run_id="R_batch_response_refusal",
        inputs={INPUT_CALIBRATION_REPORT_REF: report_ref},
        artifacts_index={ARTIFACT_SIMULATION_RESULT_REF: selected},
        params={
            "propagation_response_basis": {
                "schema_version": "1.0",
                "state_slot_ids": ["government.balance"],
            },
            "propagation_config": {
                "preferred_method": "monte_carlo",
                "mc_n_samples": 100,
                "mc_batch_size": 100,
                "mc_min_valid_samples": 50,
            },
        },
    )
    before = {
        str(path.relative_to(tmp_path / "cas"))
        for path in (tmp_path / "cas").rglob("*")
        if path.is_file()
    }
    outcome = PropagateUncertaintyNode().execute(context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "propagation_response_basis_invalid"
    assert "ordered_batch_response_basis_not_supported" in outcome.error.message
    assert outcome.artifacts == []
    assert outcome.state.artifacts_index == state.artifacts_index
    assert {
        str(path.relative_to(tmp_path / "cas"))
        for path in (tmp_path / "cas").rglob("*")
        if path.is_file()
    } == before
