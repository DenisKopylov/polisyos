from __future__ import annotations

import importlib.util
import logging
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import numpy as np
import pytest

from polisyos.common.serialization import to_python_data
from polisyos.core.artifacts import ArtifactRef, ArtifactStore, input_ref_from_artifact_ref
from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, from_canonical_bytes
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security.access_scope import AccessScope
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.foundry.methods.causal import (
    GraphCausalData,
    GraphCausalDataV1,
    HTEObservationalData,
    PanelObservationalData,
)
from polisyos.ir.analytics.causal import (
    CausalEffectReport,
    CausalMethod,
    DiagnosticTest,
    EstimationStatus,
    RefutationResult,
    RefutationTestType,
)
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    EdgeMark,
    GraphType,
    persist_causal_graph_model,
)
from polisyos.ir.analytics.hte import HTEResult
from polisyos.ir.analytics.sensitivity import SensitivityResult
from polisyos.pdc import EvaluationExecutionContext
from polisyos.runtime.http.services.control.evaluation_safety import (
    EvaluationSafetyAdmissionVerifier,
    EvaluationSafetyReplayMaterial,
)
from polisyos.scientist.compute.job_spec import JobKey, JobResult, JobSpec
from polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation import RunCausalEvaluationNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CAUSAL_METHOD_RESULT_REF,
    ARTIFACT_CAUSAL_REPORT_REF,
    ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF,
    ARTIFACT_HTE_RESULT_REF,
    ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF,
    ARTIFACT_SENSITIVITY_RESULT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from tests.unit.runtime.http.services.test_evaluation_safety import _passing_fixture

_PYGRAPHVIZ_INSTALLED = importlib.util.find_spec("pygraphviz") is not None


@pytest.fixture
def admit_causal_evaluation(
    tmp_path: Path,
) -> Iterator[
    Callable[
        [GraphCausalData | GraphCausalDataV1 | HTEObservationalData],
        tuple[ExecutionContext, ArtifactRef],
    ]
]:
    """Persist and replay Runtime admission against the observation used by the node."""
    tenant_id, cell_id = "test-causal-evaluation", "test-cell"

    def admit(
        data: GraphCausalData | GraphCausalDataV1 | HTEObservationalData,
    ) -> tuple[ExecutionContext, ArtifactRef]:
        fixture = _passing_fixture(
            tmp_path,
            causal_observations=data.model_dump(mode="json"),
            evaluator_owner_id=RunCausalEvaluationNode().spec.metadata.component_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )

        class CurrentStateResolver:
            def resolve(
                self, context: EvaluationExecutionContext
            ) -> EvaluationSafetyReplayMaterial | None:
                if context == fixture.execution_context:
                    return fixture.replay_material
                return None

        store = fixture.artifact_store
        verifier = EvaluationSafetyAdmissionVerifier(
            persistence_service=fixture.service,
            current_state_resolver=CurrentStateResolver(),
            authority_resolver=fixture.authority_resolver,
            appointment_resolver=fixture.appointment_resolver,
            verifier_registry=fixture.verifier_registry,
        )
        bundle = build_default_registry_bundle(store, return_selected_profile=True)
        run = RunContext.start(
            store=store,
            registry_bundle=bundle.bundle_ref,
            run_id="run-eval-safety",
            tenant_id=tenant_id,
            cell_id=cell_id,
            access_scope=AccessScope.for_service(
                tenant_id=tenant_id,
                cell_id=cell_id,
                spiffe_id="spiffe://policyos/evaluation-safety-producer",
            ),
        )
        return (
            ExecutionContext(
                store=store,
                run=run,
                logger=logging.getLogger("test.causal"),
                eval_safety_execution_context=fixture.execution_context,
                eval_safety_verifier=verifier,
            ),
            fixture.source_ref,
        )

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        yield admit


def test_causal_evaluation_node_skip_without_data(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store=store, registry_bundle=registry_bundle, run_id="R_causal_skip")
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("test.causal.skip"))
    state = ExperimentState(run_id="R_causal_skip")

    outcome = RunCausalEvaluationNode().execute(ctx, state)
    assert outcome.status == "skip"


def test_causal_evaluation_node_refuses_absent_eval_safety_before_execution(
    tmp_path, monkeypatch
) -> None:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store=store, registry_bundle=registry_bundle, run_id="R_causal_ok")
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("test.causal.ok"))

    t0 = 6
    donor_1 = np.array([10, 11, 12, 13, 14, 15, 16, 17, 18, 19], dtype=float)
    donor_2 = np.array([8, 9, 10, 11, 12, 13, 14, 15, 16, 17], dtype=float)
    treated = donor_1.copy()
    treated[t0:] += 4.0
    data = PanelObservationalData(
        outcome=np.vstack([treated, donor_1, donor_2]),
        treatment=np.array([1, 0, 0]),
        time_treatment=t0,
    )
    data_ref = store.put_json(
        data.model_dump(mode="json"),
        PutOptions(
            kind="ir.observational_data",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.ObservationalData", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )

    state = ExperimentState(
        run_id="R_causal_ok",
        observational_data_ref=data_ref,
        causal_method_fqn="causal.inference.synthetic_control@2.0.0",
        params={"random_seed": 42},
    )
    original = state.model_dump(mode="json")
    execution_attempts = []

    def unexpected_run_job(*args, **kwargs):
        execution_attempts.append((args, kwargs))
        pytest.fail("Method execution must not precede actual EvalSafety admission.")

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
        unexpected_run_job,
    )
    assert ctx.eval_safety_execution_context is None
    outcome = RunCausalEvaluationNode().execute(ctx, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "foundry.execute_failed"
    assert outcome.error.details == {
        "blocker_codes": ["polisyos.eval_safety.execution_context_missing@1.0.0"]
    }
    assert execution_attempts == []
    assert state.model_dump(mode="json") == original
    assert outcome.state.model_dump(mode="json") == original
    assert outcome.state.artifacts_index == {}


def _job_result(
    store: ArtifactStore,
    spec: JobSpec,
    output: dict[str, object],
    *,
    bound_inputs: dict[str, ArtifactRef] | None = None,
) -> JobResult:
    """Persist the fixture's complete method output, exact inputs, and evidence peer."""
    assert spec.method_fqn is not None
    namespace = spec.method_fqn.split("@", 1)[0].rsplit(".", 1)[0]
    inputs = spec.input_refs if bound_inputs is None else bound_inputs
    final_state = dict(output)
    report = final_state.get("report")
    if isinstance(report, CausalEffectReport):
        final_state["envelope"] = report.to_uncertainty_envelope()

    canon = CanonSpec(forbid_floats=False)
    result_ref = store.put_json(
        to_python_data(final_state, sort_keys=True),
        PutOptions(
            kind=f"scientist.method_result.{namespace}",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.MethodResult", version="0.1.0"),
            inputs=[
                input_ref_from_artifact_ref(ref, role=f"input:{role}")
                for role, ref in sorted(inputs.items())
            ],
        ),
        canon_spec=canon,
        return_selected_profile=True,
    )
    evidence_ref = store.put_json(
        {
            "method_fqn": spec.method_fqn,
            "result_ref": str(result_ref.artifact_id),
            "method_result_ref": result_ref.model_dump(mode="json"),
        },
        PutOptions(
            kind="scientist.method_evidence",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.MethodExecutionEvidence", version="0.1.0"),
            inputs=[input_ref_from_artifact_ref(result_ref, role="method_result")],
        ),
        canon_spec=canon,
        return_selected_profile=True,
    )
    return JobResult(
        job_key=JobKey.from_spec(spec),
        final_state=final_state,
        method_result_ref=result_ref,
        method_evidence_ref=evidence_ref,
        issues=[],
    )


def test_causal_evaluation_node_persists_hte_result(admit_causal_evaluation, monkeypatch) -> None:
    data = HTEObservationalData(
        outcome=np.linspace(0.0, 1.0, 50),
        treatment=np.array([0, 1] * 25),
        covariates=np.ones((50, 2), dtype=float),
    )
    ctx, data_ref = admit_causal_evaluation(data)

    def _fake_run_job(spec, *, cas_root, method_state):
        del cas_root, method_state
        report = CausalEffectReport(
            method=CausalMethod.CAUSAL_FOREST,
            status=EstimationStatus.SUCCESS,
            estimand="ATE_from_CATE",
            point_estimate=0.2,
            confidence_interval=(0.1, 0.3),
            inference_method="causal_forest_dml",
            sample_size=50,
            n_treated=25,
            n_control=25,
            pre_periods=0,
            post_periods=0,
        )
        hte_result = HTEResult(
            method=CausalMethod.CAUSAL_FOREST,
            ate=0.2,
            ate_ci_lower=0.1,
            ate_ci_upper=0.3,
            cate_values=[0.2] * 50,
            n_samples=50,
            n_treated=25,
            n_control=25,
            n_features=2,
            feature_names=["x0", "x1"],
        )
        return _job_result(ctx.store, spec, {"report": report, "hte_result": hte_result})

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
        _fake_run_job,
    )

    state = ExperimentState(
        run_id=ctx.run.run_manifest.run_id,
        observational_data_ref=data_ref,
        causal_method_fqn="causal.hte.causal_forest@1.0.0",
        params={"random_seed": 7},
    )
    outcome = RunCausalEvaluationNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert ARTIFACT_CAUSAL_REPORT_REF in outcome.state.artifacts_index
    assert ARTIFACT_HTE_RESULT_REF in outcome.state.artifacts_index


@pytest.mark.skipif(
    not _PYGRAPHVIZ_INSTALLED, reason="pygraphviz not installed — dowhy cannot build causal graphs"
)
def test_causal_evaluation_node_supports_graph_causal_data_v1(admit_causal_evaluation) -> None:
    rng = np.random.default_rng(8)
    z = rng.normal(size=300)
    x = 0.8 * z + rng.normal(0.0, 0.2, size=300)
    y = 1.1 * z + rng.normal(0.0, 0.2, size=300)
    data = GraphCausalDataV1(
        data=np.column_stack([x, y, z]),
        column_names=["X", "Y", "Z"],
        treatment="X",
        outcome="Y",
        graph_gml="digraph { Z -> X; Z -> Y; }",
        graph_ref="cas:graph:workflow",
    )
    ctx, data_ref = admit_causal_evaluation(data)
    store = ctx.store

    state = ExperimentState(
        run_id=ctx.run.run_manifest.run_id,
        observational_data_ref=data_ref,
        causal_method_fqn="causal.inference.dowhy_identify_estimate@1.0.0",
        causal_method_params={"execution_profile": "legacy-inprocess"},
        params={"random_seed": 11},
    )
    outcome = RunCausalEvaluationNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert ARTIFACT_CAUSAL_REPORT_REF in outcome.state.artifacts_index

    report_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    report_payload = from_canonical_bytes(store.get_bytes(report_ref.artifact_id))
    assert report_payload["method"].startswith("dowhy_")


@pytest.mark.skipif(
    not _PYGRAPHVIZ_INSTALLED, reason="pygraphviz not installed — dowhy cannot build causal graphs"
)
def test_causal_evaluation_node_supports_graph_causal_data_v2(admit_causal_evaluation) -> None:
    rng = np.random.default_rng(9)
    z = rng.normal(size=300)
    x = 0.8 * z + rng.normal(0.0, 0.2, size=300)
    y = 1.1 * z + rng.normal(0.0, 0.2, size=300)
    data = GraphCausalData(
        data=np.column_stack([x, y, z]),
        column_names=["X", "Y", "Z"],
        treatment="X",
        outcome="Y",
        graph_dot="digraph { Z -> X; Z -> Y; }",
        graph_ref="cas:graph:workflow-v2",
    )
    ctx, data_ref = admit_causal_evaluation(data)

    state = ExperimentState(
        run_id=ctx.run.run_manifest.run_id,
        observational_data_ref=data_ref,
        causal_method_fqn="causal.inference.dowhy_identify_estimate@2.0.0",
        causal_method_params={"execution_profile": "legacy-inprocess"},
        params={"random_seed": 13},
    )
    outcome = RunCausalEvaluationNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert ARTIFACT_CAUSAL_REPORT_REF in outcome.state.artifacts_index


def test_selected_worker_refuses_legacy_graph_without_authority(admit_causal_evaluation) -> None:
    """The GML profile has no worker contract and cannot issue an estimate."""
    rng = np.random.default_rng(8)
    data = GraphCausalDataV1(
        data=rng.normal(size=(100, 3)),
        column_names=["X", "Y", "Z"],
        treatment="X",
        outcome="Y",
        graph_gml="digraph { Z -> X; Z -> Y; }",
        graph_ref="cas:graph:legacy-workflow",
    )
    ctx, source = admit_causal_evaluation(data)
    outcome = RunCausalEvaluationNode().execute(
        ctx,
        ExperimentState(
            run_id=ctx.run.run_manifest.run_id,
            observational_data_ref=source,
            causal_method_fqn="causal.inference.dowhy_identify_estimate@1.0.0",
            causal_method_params={"execution_profile": "dowhy-014"},
            params={"random_seed": 11, "enable_causal_refutation": False},
        ),
    )
    assert outcome.status == "ok", outcome.error
    ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    report = CausalEffectReport.model_validate(from_canonical_bytes(ctx.store.get_bytes(ref)))
    assert report.status == EstimationStatus.INPUT_INVALID
    assert report.point_estimate is None
    assert report.metadata["capability"] == "unsupported_worker_profile"
    assert "worker" not in report.metadata


def test_selected_worker_replays_graph_with_observation_source(
    admit_causal_evaluation, monkeypatch
) -> None:
    """Compare a real source-bound graph estimate with the independent OLS fit."""
    worker = os.environ.get("E02_TEST_DOWHY_WORKER_PYTHON")
    if not worker:
        pytest.skip("requires the isolated dowhy-014 Python 3.12 worker")
    assert Path(worker).is_file()
    monkeypatch.setenv("POLISYOS_DOWHY_WORKER_PYTHON", worker)
    rng = np.random.default_rng(9)
    z = rng.normal(size=300)
    x = rng.binomial(1, 1 / (1 + np.exp(-0.8 * z)))
    y = 1.1 * x + z + rng.normal(0.0, 0.2, size=300)
    report, source = _source_bound_graph_report(admit_causal_evaluation, x, y, z)
    assert report.status == EstimationStatus.SUCCESS, report.status_reason
    beta = np.linalg.lstsq(np.column_stack([np.ones(len(x)), x, z]), y, rcond=None)[0]
    assert report.point_estimate == pytest.approx(beta[1], abs=1e-10)
    assert report.metadata["worker"]["source"]["artifact_ref"] == source.model_dump(mode="json")


@pytest.mark.parametrize("exposure", ["continuous", "only_control", "only_treated", "third_arm"])
def test_selected_worker_refuses_unavailable_binary_contrast_before_launch(
    admit_causal_evaluation, monkeypatch, exposure: str
) -> None:
    """Incompatible observations cannot turn into an apparent numerical failure."""
    monkeypatch.delenv("POLISYOS_DOWHY_WORKER_PYTHON", raising=False)
    rng = np.random.default_rng(9)
    z = rng.normal(size=300)
    if exposure == "continuous":
        x = 0.8 * z + rng.normal(0.0, 0.2, size=300)
    elif exposure == "third_arm":
        x = np.arange(len(z)) % 3
    else:
        x = np.full(len(z), int(exposure == "only_treated"))
    y = 1.1 * x + z + rng.normal(0.0, 0.2, size=300)
    report, _ = _source_bound_graph_report(admit_causal_evaluation, x, y, z)
    assert report.status == EstimationStatus.INPUT_INVALID, report.status_reason
    assert report.point_estimate is None
    assert report.metadata["capability"] == "worker_binding_refused"
    assert "both binary treatment arms" in str(report.status_reason)
    assert "worker" not in report.metadata


def _source_bound_graph_report(
    admit_causal_evaluation, x: np.ndarray, y: np.ndarray, z: np.ndarray
) -> tuple[CausalEffectReport, ArtifactRef]:
    data = GraphCausalData(
        data=np.column_stack([x, y, z]),
        column_names=["X", "Y", "Z"],
        treatment="X",
        outcome="Y",
        covariates=["Z"],
        graph_dot="digraph { Z -> X; Z -> Y; X -> Y; }",
        graph_ref="cas:graph:worker-workflow",
    )
    ctx, source = admit_causal_evaluation(data)
    outcome = RunCausalEvaluationNode().execute(
        ctx,
        ExperimentState(
            run_id=ctx.run.run_manifest.run_id,
            observational_data_ref=source,
            causal_method_fqn="causal.inference.dowhy_identify_estimate@2.0.0",
            causal_method_params={"execution_profile": "dowhy-014"},
            params={"random_seed": 13, "enable_causal_refutation": False},
        ),
    )
    assert outcome.status == "ok", outcome.error
    ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    report = CausalEffectReport.model_validate(from_canonical_bytes(ctx.store.get_bytes(ref)))
    return report, source


def test_causal_evaluation_node_wires_query_treatment_and_sutva_risk(
    admit_causal_evaluation, monkeypatch
) -> None:
    rng = np.random.default_rng(21)
    x = rng.normal(size=200)
    y = 0.8 * x + rng.normal(0.0, 0.2, size=200)
    data = GraphCausalData(
        data=np.column_stack([x, y]),
        column_names=["tax_rate", "gdp_growth"],
        treatment="tax_rate",
        outcome="gdp_growth",
        graph_dot="digraph { tax_rate -> gdp_growth; }",
    )
    ctx, data_ref = admit_causal_evaluation(data)
    store = ctx.store

    def _fake_run_job(spec, *, cas_root, method_state):
        del cas_root, method_state
        report = CausalEffectReport(
            method=CausalMethod.DOWHY_BACKDOOR,
            status=EstimationStatus.SUCCESS,
            estimand="ATE",
            point_estimate=0.5,
            confidence_interval=(0.3, 0.7),
            inference_method="backdoor.linear_regression",
            sample_size=200,
            n_treated=100,
            n_control=100,
            pre_periods=0,
            post_periods=0,
        )
        return _job_result(ctx.store, spec, {"report": report})

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.ensure_causal_methods_registered",
        lambda: None,
    )
    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
        _fake_run_job,
    )

    state = ExperimentState(
        run_id=ctx.run.run_manifest.run_id,
        observational_data_ref=data_ref,
        causal_method_fqn="causal.inference.dowhy_identify_estimate@2.0.0",
        causal_method_params={"execution_profile": "legacy-inprocess"},
        params={"random_seed": 15, "enable_causal_refutation": False},
    )
    outcome = RunCausalEvaluationNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert outcome.state.params.get("query_treatment") == "tax_rate"

    report_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    report_payload = from_canonical_bytes(store.get_bytes(report_ref.artifact_id))
    assert report_payload["sutva_violation_risk"] == "high"


@pytest.mark.parametrize(
    ("case", "reason", "attempted"),
    [
        ("compatible", None, True),
        ("compatible_negative", None, True),
        ("primary_failed", "selected_estimate_unsuccessful", False),
        ("worker", "unsupported_refutation_execution_profile", False),
        ("target_units", "unsupported_refutation_target_or_contrast", False),
        ("contrast", "unsupported_refutation_target_or_contrast", False),
        ("failed", "refutation_report_unsuccessful", True),
        ("target", "refutation_report_basis_mismatch", True),
        ("graph", "refutation_report_basis_mismatch", True),
        ("method", "refutation_report_basis_mismatch", True),
        ("estimand", "refutation_report_basis_mismatch", True),
        ("effect", "refutation_report_original_effect_mismatch", True),
        ("row_effect", "refutation_report_original_effect_mismatch", True),
        ("foreign_data", "refutation_result_unbound", True),
        ("foreign_estimate", "refutation_result_unbound", True),
        ("divergent_report", "refutation_result_unbound", True),
    ],
)
def test_causal_evaluation_node_auto_refutation_merges_and_persists_lineage(
    admit_causal_evaluation,
    monkeypatch,
    case: str,
    reason: str | None,
    attempted: bool,
) -> None:
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner

    rng = np.random.default_rng(10)
    z = rng.normal(size=256)
    x = (0.9 * z + rng.normal(0.0, 0.3, size=256) > 0.0).astype(float)
    y = 1.2 * x + 1.0 * z + rng.normal(0.0, 0.3, size=256)
    data = GraphCausalData(
        data=np.column_stack([x, y, z]),
        column_names=["X", "Y", "Z"],
        treatment="X",
        outcome="Y",
        graph_dot="digraph { Z -> X; Z -> Y; X -> Y; }",
        graph_ref="cas:graph:auto-refute",
    )
    ctx, data_ref = admit_causal_evaluation(data)
    store = ctx.store

    observation_options = PutOptions(
        kind="ir.observational_data",
        media_type="application/json",
        schema=SchemaInfo(name="polisyos.ir.ObservationalData", version="1.0"),
    )
    canon = CanonSpec(forbid_floats=False)
    foreign_data = data.model_copy(update={"data": np.column_stack([x, y + 1, z])})
    foreign_ref = store.put_json(
        foreign_data.model_dump(mode="json"),
        observation_options,
        canon_spec=canon,
    )

    estimate_fqn = "causal.inference.dowhy_identify_estimate@2.0.0"
    refute_fqn = "causal.refutation.dowhy_refute@1.0.0"
    row = RefutationResult(
        test_type=RefutationTestType.RANDOM_COMMON_CAUSE,
        original_estimate=1.2,
        refuted_estimate=1.212,
        p_value=0.42,
        passed=True,
        effect_ratio=1.01,
        details={
            "rule": "refuter_target.v2",
            "reference_effect": 1.2,
            "effect_tolerance": 0.24,
            "p_value_threshold": 0.05,
        },
    )
    if case == "compatible_negative":
        row = row.model_copy(update={"refuted_estimate": 0.6, "effect_ratio": 0.5, "passed": False})
    diagnostic = DiagnosticTest(
        test_name="refutation.random_common_cause",
        statistic=row.effect_ratio,
        p_value=row.p_value,
        passed=row.passed,
    )
    n_treated = int(np.count_nonzero(x))
    selected = CausalEffectReport(
        method=CausalMethod.DOWHY_BACKDOOR,
        status=EstimationStatus.SUCCESS,
        estimand="nonparametric-ate",
        estimand_type="nonparametric-ate",
        identified_estimand="E[Y | do(X)]",
        graph_ref=data.graph_ref,
        point_estimate=1.2,
        confidence_interval=(1.0, 1.4),
        inference_method="backdoor.linear_regression",
        diagnostics=[DiagnosticTest(test_name="estimate.sanity", statistic=1.0, passed=True)],
        sample_size=256,
        n_treated=n_treated,
        n_control=256 - n_treated,
        pre_periods=0,
        post_periods=0,
        metadata={"treatment": "X", "outcome": "Y", "graph_supplied": True},
    )
    effective = selected
    if case == "primary_failed":
        effective = selected.model_copy(update={"status": EstimationStatus.NUMERICAL_FAILURE})
    if case == "worker":
        effective = selected.model_copy(update={"metadata": {**selected.metadata, "worker": {}}})
    if case == "target_units":
        effective = effective.model_copy(
            update={
                "refutation_results": [row],
                "diagnostics": [*selected.diagnostics, diagnostic],
                "metadata": {**effective.metadata, "refutation_auto": {"status": "success"}},
            }
        )

    selected_params: dict[str, str | int] = {"execution_profile": "legacy-inprocess"}
    if case == "target_units":
        selected_params["target_units"] = "att"
    if case == "contrast":
        selected_params["treatment_value"] = 2

    primary_result = None
    called_fqns = []

    def _fake_run_job(spec, *, cas_root, method_state):
        nonlocal primary_result
        assert method_state.model_dump(mode="json") == data.model_dump(mode="json")
        called_fqns.append(spec.method_fqn)
        if spec.method_fqn == estimate_fqn:
            primary_result = _job_result(store, spec, {"report": effective})
            return primary_result

        assert spec.method_fqn == refute_fqn
        assert primary_result is not None
        assert spec.input_refs == {
            "dowhy_observational_data": data_ref,
            "selected_estimate": primary_result.method_result_ref,
        }
        assert spec.method_params == {
            "method_name": "backdoor.linear_regression",
            "estimand_type": "nonparametric-ate",
            "p_value_threshold": 0.05,
        }
        changes = {
            "failed": {"status": EstimationStatus.NUMERICAL_FAILURE},
            "target": {"metadata": {**selected.metadata, "outcome": "Z"}},
            "graph": {"graph_ref": "cas:graph:foreign"},
            "method": {"inference_method": "backdoor.propensity_score_weighting"},
            "estimand": {"identified_estimand": "E[Y]"},
            "effect": {"point_estimate": 1.3},
            "row_effect": {
                "refutation_results": [
                    row.model_copy(
                        update={
                            "original_estimate": 1.3,
                            "refuted_estimate": 1.313,
                            "details": {**row.details, "reference_effect": 1.3},
                        }
                    )
                ]
            },
        }
        refuted = selected.model_copy(
            update={
                "diagnostics": [diagnostic],
                "refutation_results": [row],
                **changes.get(case, {}),
            }
        )
        bound_inputs = dict(spec.input_refs)
        if case == "foreign_data":
            bound_inputs["dowhy_observational_data"] = foreign_ref
        if case == "foreign_estimate":
            other = _job_result(
                store,
                spec,
                {"report": selected},
                bound_inputs={"dowhy_observational_data": foreign_ref},
            )
            assert other.method_result_ref is not None
            assert primary_result.method_result_ref is not None
            assert (
                other.method_result_ref.artifact_id == primary_result.method_result_ref.artifact_id
            )
            assert other.method_result_ref != primary_result.method_result_ref
            bound_inputs["selected_estimate"] = other.method_result_ref
        result = _job_result(store, spec, {"report": refuted}, bound_inputs=bound_inputs)
        if case == "divergent_report":
            result.final_state["report"] = refuted.model_copy(update={"point_estimate": 1.3})
        return result

    monkeypatch.setattr(owner, "ensure_causal_methods_registered", lambda: None)
    monkeypatch.setattr(owner, "run_job", _fake_run_job)
    state = ExperimentState(
        run_id=ctx.run.run_manifest.run_id,
        observational_data_ref=data_ref,
        causal_method_fqn=estimate_fqn,
        causal_method_params=selected_params,
        params={
            "random_seed": 5,
            "enable_causal_sensitivity": False,
            "causal_refutation_params": {
                "method_name": "iv.instrumental_variable",
                "estimand_type": "nonparametric-cde",
                "target_units": "att",
                "treatment_value": 99,
                "p_value_threshold": 0.05,
            },
        },
    )
    from polisyos.scientist.evidence.claims.head_index import UnappointedClaimLedgerOwner
    from polisyos.scientist.evidence.claims.models import ClaimLedger, ClaimSupportStatus
    from polisyos.scientist.nodes.builtins.state_keys import ARTIFACT_CLAIMS_REF
    from polisyos.scientist.orchestration.engine.context import ClaimCapableExecutionContext

    scoped = ClaimCapableExecutionContext(
        store=store,
        run=ctx.run,
        logger=ctx.logger,
        eval_safety_execution_context=ctx.eval_safety_execution_context,
        eval_safety_verifier=ctx.eval_safety_verifier,
        claim_ledger_owner=UnappointedClaimLedgerOwner(store),
    )
    outcome = RunCausalEvaluationNode().execute(scoped, state)
    assert outcome.status == "ok"
    claims = outcome.state.artifacts_index[ARTIFACT_CLAIMS_REF]
    ledger = ClaimLedger.model_validate(from_canonical_bytes(store.get_bytes(claims.artifact_id)))
    assert ledger.claims[0].support_status is (
        ClaimSupportStatus.NOT_EVALUABLE
        if case == "primary_failed"
        else ClaimSupportStatus.WEAKLY_SUPPORTED
    )
    if case in ("compatible", "compatible_negative"):
        assert ledger.claims[0].metadata["support_status_reason"] == (
            "current_refutation_evidence_not_established"
            if case == "compatible"
            else "failed_refutation_limits_support_without_materialized_conflict"
        )
    assert called_fqns == ([estimate_fqn, refute_fqn] if attempted else [estimate_fqn])

    report_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    report_payload = from_canonical_bytes(store.get_bytes(report_ref.artifact_id))
    assert report_payload["point_estimate"] == selected.point_estimate
    assert report_payload["status"] == effective.status.value
    auto = report_payload["metadata"]["refutation_auto"]
    assert auto["attempted"] is attempted
    assert auto.get("reason") == reason
    status_when_not_attached = "failed" if attempted else "skipped"
    assert auto["status"] == ("success" if reason is None else status_when_not_attached)
    if reason is None:
        assert auto["refutation_tests_total"] == 1
        assert auto["refutation_tests_passed"] == int(case == "compatible")
    assert [item["test_name"] for item in report_payload["diagnostics"]] == (
        ["estimate.sanity", diagnostic.test_name] if reason is None else ["estimate.sanity"]
    )
    assert report_payload["refutation_results"] == (
        [row.model_dump(mode="json")] if reason is None else []
    )

    manifest = store.get_manifest(report_ref.artifact_id)
    roles = {item.role for item in manifest.inputs}
    assert {"causal_method_result", "causal_method_evidence"} <= roles
    refute_roles = {"causal_refutation_method_result", "causal_refutation_method_evidence"}
    assert roles & refute_roles == (refute_roles if reason is None else set())

    assert primary_result is not None
    assert outcome.state.artifacts_index[ARTIFACT_CAUSAL_METHOD_RESULT_REF] == (
        primary_result.method_result_ref
    )


def test_causal_evaluation_node_auto_sensitivity_persists_and_links(
    admit_causal_evaluation, monkeypatch
) -> None:
    rng = np.random.default_rng(12)
    z = rng.normal(size=256)
    x = 0.9 * z + rng.normal(0.0, 0.3, size=256)
    y = 1.2 * x + 1.0 * z + rng.normal(0.0, 0.3, size=256)
    data = GraphCausalData(
        data=np.column_stack([x, y, z]),
        column_names=["X", "Y", "Z"],
        treatment="X",
        outcome="Y",
        graph_dot="digraph { Z -> X; Z -> Y; X -> Y; }",
        graph_ref="cas:graph:auto-sensitivity",
        covariates=["Z"],
    )
    ctx, data_ref = admit_causal_evaluation(data)
    store = ctx.store

    def _fake_run_job(spec, *, cas_root, method_state):
        del cas_root, method_state
        if spec.method_fqn == "causal.inference.dowhy_identify_estimate@2.0.0":
            estimate_report = CausalEffectReport(
                method=CausalMethod.DOWHY_BACKDOOR,
                status=EstimationStatus.SUCCESS,
                estimand="nonparametric-ate",
                point_estimate=1.2,
                confidence_interval=(1.0, 1.4),
                inference_method="backdoor.linear_regression",
                sample_size=256,
                n_treated=120,
                n_control=136,
                pre_periods=0,
                post_periods=0,
            )
            return _job_result(ctx.store, spec, {"report": estimate_report})
        if spec.method_fqn == "causal.sensitivity.sensitivity_metrics@1.0.0":
            sensitivity = SensitivityResult(
                e_value=1.9,
                e_value_ci_lower=1.2,
                conversion_method="ate_to_rr_log",
                robustness_value=0.08,
                rosenbaum_gamma=1.5,
                rosenbaum_p_value=0.12,
                is_robust=True,
                interpretation="synthetic sensitivity summary",
            )
            return _job_result(
                ctx.store, spec, {"sensitivity_result": sensitivity, "warnings": ["unit_test"]}
            )
        raise AssertionError(f"unexpected method_fqn: {spec.method_fqn}")

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.ensure_causal_methods_registered",
        lambda: None,
    )
    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
        _fake_run_job,
    )

    state = ExperimentState(
        run_id=ctx.run.run_manifest.run_id,
        observational_data_ref=data_ref,
        causal_method_fqn="causal.inference.dowhy_identify_estimate@2.0.0",
        causal_method_params={"execution_profile": "legacy-inprocess"},
        params={"random_seed": 9, "enable_causal_refutation": False},
    )
    outcome = RunCausalEvaluationNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert ARTIFACT_SENSITIVITY_RESULT_REF in outcome.state.artifacts_index

    report_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    report_payload = from_canonical_bytes(store.get_bytes(report_ref.artifact_id))
    sensitivity_meta = report_payload["metadata"]["sensitivity_auto"]
    assert sensitivity_meta["status"] == "success"
    assert sensitivity_meta["is_robust"] is True

    manifest = store.get_manifest(report_ref.artifact_id)
    roles = {item.role for item in manifest.inputs}
    assert "causal_sensitivity_method_result" in roles
    assert "causal_sensitivity_method_evidence" in roles


def test_causal_evaluation_node_sensitivity_failure_is_non_blocking(
    admit_causal_evaluation, monkeypatch
) -> None:
    rng = np.random.default_rng(13)
    z = rng.normal(size=256)
    x = 0.9 * z + rng.normal(0.0, 0.3, size=256)
    y = 1.2 * x + 1.0 * z + rng.normal(0.0, 0.3, size=256)
    data = GraphCausalData(
        data=np.column_stack([x, y, z]),
        column_names=["X", "Y", "Z"],
        treatment="X",
        outcome="Y",
        graph_dot="digraph { Z -> X; Z -> Y; X -> Y; }",
        graph_ref="cas:graph:auto-sensitivity-fail",
        covariates=["Z"],
    )
    ctx, data_ref = admit_causal_evaluation(data)
    store = ctx.store

    def _fake_run_job(spec, *, cas_root, method_state):
        del cas_root, method_state
        if spec.method_fqn == "causal.inference.dowhy_identify_estimate@2.0.0":
            estimate_report = CausalEffectReport(
                method=CausalMethod.DOWHY_BACKDOOR,
                status=EstimationStatus.SUCCESS,
                estimand="nonparametric-ate",
                point_estimate=1.2,
                confidence_interval=(1.0, 1.4),
                inference_method="backdoor.linear_regression",
                sample_size=256,
                n_treated=120,
                n_control=136,
                pre_periods=0,
                post_periods=0,
            )
            return _job_result(ctx.store, spec, {"report": estimate_report})
        if spec.method_fqn == "causal.sensitivity.sensitivity_metrics@1.0.0":
            return JobResult(
                job_key=JobKey.from_spec(spec),
                final_state={},
                issues=[{"error": "synthetic_failure"}],
            )
        raise AssertionError(f"unexpected method_fqn: {spec.method_fqn}")

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.ensure_causal_methods_registered",
        lambda: None,
    )
    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
        _fake_run_job,
    )

    state = ExperimentState(
        run_id=ctx.run.run_manifest.run_id,
        observational_data_ref=data_ref,
        causal_method_fqn="causal.inference.dowhy_identify_estimate@2.0.0",
        causal_method_params={"execution_profile": "legacy-inprocess"},
        params={"random_seed": 10, "enable_causal_refutation": False},
    )
    outcome = RunCausalEvaluationNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert ARTIFACT_CAUSAL_REPORT_REF in outcome.state.artifacts_index
    assert ARTIFACT_SENSITIVITY_RESULT_REF not in outcome.state.artifacts_index

    report_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    report_payload = from_canonical_bytes(store.get_bytes(report_ref.artifact_id))
    sensitivity_meta = report_payload["metadata"]["sensitivity_auto"]
    assert sensitivity_meta["status"] == "failed"
    assert "issues" in sensitivity_meta


def test_causal_evaluation_node_can_disable_auto_sensitivity(
    admit_causal_evaluation, monkeypatch
) -> None:
    rng = np.random.default_rng(14)
    z = rng.normal(size=128)
    x = 0.7 * z + rng.normal(0.0, 0.2, size=128)
    y = 1.1 * x + 0.8 * z + rng.normal(0.0, 0.2, size=128)
    data = GraphCausalData(
        data=np.column_stack([x, y, z]),
        column_names=["X", "Y", "Z"],
        treatment="X",
        outcome="Y",
        graph_dot="digraph { Z -> X; Z -> Y; X -> Y; }",
        graph_ref="cas:graph:auto-sensitivity-disabled",
        covariates=["Z"],
    )
    ctx, data_ref = admit_causal_evaluation(data)

    called_fqns: list[str] = []

    def _fake_run_job(spec, *, cas_root, method_state):
        del cas_root, method_state
        called_fqns.append(spec.method_fqn or "")
        if spec.method_fqn == "causal.inference.dowhy_identify_estimate@2.0.0":
            estimate_report = CausalEffectReport(
                method=CausalMethod.DOWHY_BACKDOOR,
                status=EstimationStatus.SUCCESS,
                estimand="nonparametric-ate",
                point_estimate=1.1,
                confidence_interval=(0.9, 1.3),
                inference_method="backdoor.linear_regression",
                sample_size=128,
                n_treated=64,
                n_control=64,
                pre_periods=0,
                post_periods=0,
            )
            return _job_result(ctx.store, spec, {"report": estimate_report})
        raise AssertionError(f"unexpected method_fqn: {spec.method_fqn}")

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.ensure_causal_methods_registered",
        lambda: None,
    )
    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
        _fake_run_job,
    )

    state = ExperimentState(
        run_id=ctx.run.run_manifest.run_id,
        observational_data_ref=data_ref,
        causal_method_fqn="causal.inference.dowhy_identify_estimate@2.0.0",
        causal_method_params={"execution_profile": "legacy-inprocess"},
        params={
            "random_seed": 4,
            "enable_causal_refutation": False,
            "enable_causal_sensitivity": False,
        },
    )
    outcome = RunCausalEvaluationNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert called_fqns == ["causal.inference.dowhy_identify_estimate@2.0.0"]
    assert ARTIFACT_SENSITIVITY_RESULT_REF not in outcome.state.artifacts_index


def test_causal_evaluation_node_persists_causal_validity_bundle_for_hte_inputs(
    admit_causal_evaluation,
    monkeypatch,
) -> None:
    rng = np.random.default_rng(41)
    x = rng.normal(size=(96, 2))
    treatment = rng.binomial(1, 0.5, size=96).astype(float)
    outcome = 0.7 * treatment + 0.4 * x[:, 0] + rng.normal(0.0, 0.2, size=96)
    treatment_proxy = (0.8 * x[:, 0] + rng.normal(0.0, 0.1, size=96)).tolist()
    outcome_proxy = (0.6 * x[:, 1] + rng.normal(0.0, 0.1, size=96)).tolist()
    data = HTEObservationalData(
        outcome=outcome,
        treatment=treatment,
        covariates=x,
        feature_names=["x0", "x1"],
        metadata={
            "causal_validity": {
                "domain_labels": ["A"] * 48 + ["B"] * 48,
                "proximal": {
                    "treatment_proxy": treatment_proxy,
                    "outcome_proxy": outcome_proxy,
                    "n_bootstrap": 32,
                },
            }
        },
    )
    ctx, data_ref = admit_causal_evaluation(data)
    store = ctx.store

    pag_graph = CausalGraphModel(
        graph_type=GraphType.PAG,
        nodes=["A", "B", "C"],
        edges=[
            CausalEdge(src="A", dst="B", mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW),
            CausalEdge(src="B", dst="C", mark_src=EdgeMark.CIRCLE, mark_dst=EdgeMark.TAIL),
        ],
    )
    pag_ref = persist_causal_graph_model(_ensure_ir_artifact_store(store), pag_graph)

    def _fake_run_job(spec, *, cas_root, method_state):
        del cas_root, method_state
        if spec.method_fqn == "causal.hte.causal_forest@1.0.0":
            report = CausalEffectReport(
                method=CausalMethod.CAUSAL_FOREST,
                status=EstimationStatus.SUCCESS,
                estimand="ATE_from_CATE",
                point_estimate=0.7,
                confidence_interval=(0.5, 0.9),
                inference_method="causal_forest_dml",
                sample_size=96,
                n_treated=48,
                n_control=48,
                pre_periods=0,
                post_periods=0,
            )
            hte_result = HTEResult(
                method=CausalMethod.CAUSAL_FOREST,
                ate=0.7,
                ate_ci_lower=0.5,
                ate_ci_upper=0.9,
                cate_values=[0.7] * 96,
                n_samples=96,
                n_treated=48,
                n_control=48,
                n_features=2,
                feature_names=["x0", "x1"],
            )
            return _job_result(ctx.store, spec, {"report": report, "hte_result": hte_result})
        if spec.method_fqn == "causal.sensitivity.sensitivity_metrics@1.0.0":
            return _job_result(
                ctx.store,
                spec,
                {
                    "sensitivity_result": SensitivityResult(
                        e_value=2.1,
                        e_value_ci_lower=1.4,
                        conversion_method="ate_to_rr_log",
                        robustness_value=0.11,
                        rosenbaum_gamma=1.6,
                        rosenbaum_p_value=0.09,
                        is_robust=True,
                        interpretation="hte sensitivity",
                    )
                },
            )
        if spec.method_fqn == "causal.diagnostics.invariance.icp_invariance@1.0.0":
            return _job_result(
                ctx.store,
                spec,
                {
                    "result": {
                        "passed": True,
                        "n_rejected": 0,
                        "invariant_features": [0, 1],
                        "variant_features": [],
                        "p_values": {"feature_0": 0.44, "feature_1": 0.62},
                        "correction_method": "bh",
                        "metadata": {"n_obs": 96},
                    }
                },
            )
        if spec.method_fqn == "causal.proximal.proximal_bridge@1.0.0":
            return _job_result(
                ctx.store,
                spec,
                {
                    "report": {"status": "success", "status_reason": None},
                    "proximal_result": {
                        "point_estimate": 0.68,
                        "confidence_interval": [0.51, 0.83],
                        "bridge_r_squared": 0.57,
                        "proxy_strength": 0.48,
                    },
                },
            )
        raise AssertionError(f"unexpected method_fqn: {spec.method_fqn}")

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.ensure_causal_methods_registered",
        lambda: None,
    )
    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
        _fake_run_job,
    )
    monkeypatch.setattr(
        "polisyos.scientist.methods.causal.validity.run_job",
        _fake_run_job,
    )

    state = ExperimentState(
        run_id=ctx.run.run_manifest.run_id,
        observational_data_ref=data_ref,
        causal_method_fqn="causal.hte.causal_forest@1.0.0",
        params={"random_seed": 6},
        artifacts_index={ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF: pag_ref},
    )
    outcome = RunCausalEvaluationNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert ARTIFACT_SENSITIVITY_RESULT_REF in outcome.state.artifacts_index
    assert ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF in outcome.state.artifacts_index

    report_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_REPORT_REF]
    report_payload = from_canonical_bytes(store.get_bytes(report_ref.artifact_id))
    assert report_payload["metadata"]["sensitivity_auto"]["status"] == "success"

    bundle_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF]
    bundle_payload = from_canonical_bytes(store.get_bytes(bundle_ref.artifact_id))
    checks = bundle_payload["checks"]
    assert checks["sensitivity"]["status"] == "success"
    assert checks["icp_invariance"]["status"] == "success"
    assert checks["proximal_bridge"]["status"] == "success"
    assert checks["pag_refinement"]["status"] == "success"
    assert bundle_payload["confidence"]["honest_hte"]["enabled"] is True
    assert bundle_payload["capability_matrix"]["icp_invariance"] == "available"
    frontier_runtime = bundle_payload["frontier_runtime"]
    proximal = next(
        item
        for item in frontier_runtime["capabilities"]
        if item["capability_id"] == "proximal_causal"
    )
    assert proximal["status"] == "offline_gated"


def test_causal_evaluation_node_surfaces_spatial_interference_validity_check(
    admit_causal_evaluation,
    monkeypatch,
) -> None:
    rng = np.random.default_rng(52)
    x = rng.normal(size=80)
    z = rng.normal(size=80)
    treatment = rng.binomial(1, 0.5, size=80).astype(float)
    outcome = 1.1 * treatment + 0.5 * x + rng.normal(0.0, 0.2, size=80)
    data = GraphCausalData(
        data=np.column_stack([treatment, outcome, x, z]),
        column_names=["T", "Y", "X", "Z"],
        treatment="T",
        outcome="Y",
        graph_dot="digraph { X -> T; X -> Y; Z -> T; T -> Y; }",
        covariates=["X", "Z"],
    )
    ctx, data_ref = admit_causal_evaluation(data)
    store = ctx.store

    def _fake_run_job(spec, *, cas_root, method_state):
        del cas_root, method_state
        if spec.method_fqn == "causal.inference.dowhy_identify_estimate@2.0.0":
            return _job_result(
                ctx.store,
                spec,
                {
                    "report": CausalEffectReport(
                        method=CausalMethod.DOWHY_BACKDOOR,
                        status=EstimationStatus.SUCCESS,
                        estimand="nonparametric-ate",
                        point_estimate=1.1,
                        confidence_interval=(0.8, 1.4),
                        inference_method="backdoor.linear_regression",
                        sample_size=80,
                        n_treated=40,
                        n_control=40,
                        pre_periods=0,
                        post_periods=0,
                        metadata={
                            "spatial_hodge_summary": {
                                "declared_scale_id": "district",
                                "declared_zoning_id": "admin_v1",
                                "aggregation_rule": "mean",
                                "weight_spec": "queen",
                                "zoning_hash": "zone_hash_1",
                                "weight_hash": "weight_hash_1",
                                "aggregation_hash": "agg_hash_1",
                                "eta_grad": 0.61,
                                "eta_curl": 0.14,
                                "eta_harm": 0.25,
                                "dominant_component": "grad",
                                "max_profile_l1_gap": 0.33,
                                "scale_instability": 0.33,
                                "zoning_instability": 0.18,
                                "topology_sensitivity": 0.07,
                                "candidate_partition_ids": ["admin_v2", "hex_2km"],
                                "warnings": [],
                                "blocker_codes": [],
                            },
                            "maup_invariance_certificate": {
                                "status": "warn",
                                "partitions_tested": 2,
                                "warnings": ["micro_ess_warn"],
                                "blocker_codes": [],
                            },
                        },
                    )
                },
            )
        raise AssertionError(f"unexpected method_fqn: {spec.method_fqn}")

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.ensure_causal_methods_registered",
        lambda: None,
    )
    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation.run_job",
        _fake_run_job,
    )
    monkeypatch.setattr("polisyos.scientist.methods.causal.validity.run_job", _fake_run_job)

    state = ExperimentState(
        run_id=ctx.run.run_manifest.run_id,
        observational_data_ref=data_ref,
        causal_method_fqn="causal.inference.dowhy_identify_estimate@2.0.0",
        causal_method_params={"execution_profile": "legacy-inprocess"},
        params={
            "random_seed": 2,
            "enable_causal_refutation": False,
            "enable_causal_sensitivity": False,
            "causal_validity": {
                "enable_icp": False,
                "enable_proximal": False,
                "enable_recoverability": False,
                "enable_pag_refinement": False,
            },
        },
    )
    outcome = RunCausalEvaluationNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF in outcome.state.artifacts_index

    bundle_ref = outcome.state.artifacts_index[ARTIFACT_CAUSAL_VALIDITY_BUNDLE_REF]
    bundle_payload = from_canonical_bytes(store.get_bytes(bundle_ref.artifact_id))
    spatial_check = bundle_payload["checks"]["spatial_interference"]
    assert spatial_check["status"] == "success"
    assert spatial_check["declared_scale_id"] == "district"
    assert spatial_check["eta_grad"] == pytest.approx(0.61)
    assert spatial_check["maup_status"] == "warn"
    assert bundle_payload["capability_matrix"]["spatial_interference_hodge"] == "available"
    assert bundle_payload["capability_matrix"]["maup_stability_surface"] == "available"
