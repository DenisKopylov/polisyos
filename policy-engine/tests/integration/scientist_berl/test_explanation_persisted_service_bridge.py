from __future__ import annotations

from dataclasses import replace
from math import fsum
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from polisyos.berl import ExplanationRequest
from polisyos.core.artifacts.store import FileSystemCAS

if TYPE_CHECKING:
    from collections.abc import Mapping

    from polisyos.berl.adapters.protocol import ExplanationContext, RawExplanation, ScalarModel
    from polisyos.ir import ExplanationBundleRef
    from polisyos.scientist.orchestration.engine.context import ExecutionContext

pytestmark = pytest.mark.integration


def _model(features: Mapping[str, float]) -> float:
    return features["x1"] + 2 * features["x2"]


def _request(
    *,
    methods: tuple[str, ...] = ("kernel_shap_marginal", "kernel_shap"),
    feature_dependence_policy: str = "marginal_interventional",
) -> ExplanationRequest:
    return ExplanationRequest(
        prediction_id="berl-service-bridge-prediction",
        row_id="row-1",
        x={"x1": 1.0, "x2": 1.0},
        feature_names=("x1", "x2"),
        methods=methods,
        feature_dependence_policy=feature_dependence_policy,
        model_hash="sha256:berl-service-bridge-model",
        feature_schema_version="berl-service-bridge-v1",
        background_rows=(
            {"x1": 0.0, "x2": 0.0},
            {"x1": 1.0, "x2": 0.0},
            {"x1": 0.0, "x2": 1.0},
        ),
        n_eval_perturbations=16,
        residual_cap=0.05,
        random_seed=11,
        adapter_params={"max_exact_shap_features": 2},
    )


def _phase5_result(store_root: Path, ref: ExplanationBundleRef, run_id: str):
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.validation.phase5_preflight import (
        Phase5ArtifactPreflightInput,
        run_phase5_artifact_preflight,
    )

    result = run_phase5_artifact_preflight(
        cast("ExecutionContext", SimpleNamespace(store=FileSystemCAS(store_root))),
        ExperimentState(run_id=run_id),
        Phase5ArtifactPreflightInput(
            artifact_ref=ref,
            artifact_kind="scientist.explanation_bundle",
            analyst_facing=False,
        ),
    )
    basis = result.validation_report.phase5_basis
    assert basis is not None
    assert basis.assessment == "not_established"
    assert "phase5_engine_attempt_not_established" in basis.limitation_codes
    assert result.currentness == "not_established"
    assert not result.publishable
    return result


def test_explain_and_persist_persists_aliases_for_fresh_berl_phase5_and_runtime_readers(
    tmp_path: Path,
) -> None:
    from polisyos.berl import (
        ExplanationBundle,
        explain_and_persist,
        load_explanation_bundle,
    )
    from polisyos.ir import ExplanationBundleRef
    from polisyos.runtime.quality.explanation_reliability import (
        build_berl_warrant_reliability_record,
        evaluate_warrant_berl_reliability,
    )

    request = _request(methods=("tree_shap", "kernel_shap"))
    store_root = tmp_path / "service-cas"
    ref = explain_and_persist(_model, request, FileSystemCAS(store_root))

    assert isinstance(ref, ExplanationBundleRef)
    assert ref.kind == "scientist.explanation_bundle"
    assert ref.media_type == "application/json"
    assert ref.manifest_profile_sha256 is not None

    # A newly opened BERL reader resolves the exact selected view emitted by the operation.
    loaded = load_explanation_bundle(FileSystemCAS(store_root), ref)
    assert isinstance(loaded, ExplanationBundle)
    assert [method.requested_method_id for method in loaded.methods] == list(request.methods)
    assert [method.effective_method_id for method in loaded.methods] == [
        "kernel_shap",
        "kernel_shap",
    ]
    assert loaded.methods[0].fallback is True
    assert "empirical" in str(loaded.methods[0].fallback_reason)
    assert loaded.methods[0].assumptions["tree_exactness_claimed"] is False
    assert loaded.methods[1].fallback is False
    assert loaded.methods[1].fallback_reason is None
    assert loaded.methods[1].params["reused_method_index"] == 0
    assert [method.params.get("prediction_baseline") for method in loaded.methods] == [1.0, 1.0]
    # The two requests share one effective adapter run, so the existing producer has
    # no disagreement report; its diagnostic-only profile must survive persistence.
    assert loaded.disagreement is None
    assert loaded.display_policy == "diagnostic_only"
    assert loaded.faithfulness_claim == "unbounded"
    assert loaded.analyst_warning == "alias_only_no_independent_disagreement"

    # Phase 5 independently opens CAS and preserves the same fail-closed result.
    phase5 = _phase5_result(store_root, ref, "phase5-berl-service-bridge")
    phase5_explanation = next(
        component
        for component in phase5.validation_report.phase5_components
        if component.name == "explanation"
    )
    assert phase5.validation_report.verdict == "blocked"
    assert phase5_explanation.status == "blocked"
    assert any(
        "alias_only_no_independent_disagreement" in item for item in phase5_explanation.blockers
    )

    # The inline candidate is deliberately contradictory; Runtime must resolve the stored ref.
    inline_candidate = loaded.model_dump(mode="json")
    inline_candidate["assumptions"]["feature_dependence_policy"]["primary"] = (
        "conditional_observational"
    )
    for method in inline_candidate["methods"]:
        method["assumptions"]["feature_removal"] = "conditional_observational"
    record = build_berl_warrant_reliability_record(
        reliability_id="berl-service-bridge-record",
        claim_id="claim-1",
        explanation_bundle_ref=ref.model_dump_json(),
        validation_thresholds={"max_p95_infidelity_upper_bound": 0.05},
        explanation_bundle=inline_candidate,
        expected_explanation_subject={
            "prediction_id": request.prediction_id,
            "model_hash": request.model_hash,
            "feature_schema_version": request.feature_schema_version,
        },
    )
    assert record["candidate_diagnostics_status"] == "fail"

    runtime_result = evaluate_warrant_berl_reliability(
        {"warrant_reliability_records": [record]},
        {
            "claim_id": "claim-1",
            "warrant_id": "warrant-1",
            "berl_reliability_refs": [record["reliability_id"]],
        },
        claim_id="claim-1",
        artifact_store=FileSystemCAS(store_root),
    )
    runtime_record = runtime_result.records[0]
    candidate_diagnostics = runtime_record["candidate_diagnostics"]
    assert candidate_diagnostics["source"] == "selected_cas_bundle"
    assert candidate_diagnostics["threshold_decision"]["display_policy"] == loaded.display_policy
    assert (
        "alias_only_no_independent_disagreement"
        in candidate_diagnostics["threshold_decision"]["violations"]
    )
    assert (
        "conditional_feature_law_unverified"
        not in candidate_diagnostics["threshold_decision"]["violations"]
    )
    assert [
        method["requested_method_id"] for method in runtime_record["explanation_bundle"]["methods"]
    ] == list(request.methods)
    assert runtime_record["candidate_diagnostics_status"] == "fail"
    assert runtime_record["threshold_decision"]["candidate_status"] == "fail"
    assert runtime_record["threshold_decision"]["status"] == "fail"
    assert any(
        issue.code == "policy_design_warrant_berl_subject_context_not_established"
        for issue in runtime_result.issues
    )
    assert not any(
        "conditional_feature_law_unverified" in issue.message for issue in runtime_result.issues
    )


@pytest.mark.parametrize(
    ("methods", "include_disagreement", "residual_cap", "compared", "expected_refusals"),
    [
        (
            ("tree_shap", "kernel_shap"),
            True,
            0.6,
            None,
            {
                "alias_only_no_independent_disagreement",
                "p95_infidelity_upper_bound_exceeds_tolerance",
            },
        ),
        (
            ("kernel_shap", "gradient"),
            True,
            0.05,
            ["kernel_shap", "finite_difference_gradient"],
            set(),
        ),
        (
            ("kernel_shap", "gradient"),
            False,
            0.05,
            None,
            {"missing_disagreement_report"},
        ),
        (
            ("kernel_shap", "gradient"),
            True,
            0.6,
            ["kernel_shap", "finite_difference_gradient"],
            {"p95_infidelity_upper_bound_exceeds_tolerance"},
        ),
    ],
)
def test_selected_display_uses_actual_independent_comparison_and_heldout_bounds(
    tmp_path: Path,
    methods: tuple[str, ...],
    include_disagreement: bool,
    residual_cap: float,
    compared: list[str] | None,
    expected_refusals: set[str],
) -> None:
    from polisyos.berl import (
        explain_and_persist,
        load_explanation_bundle,
        validate_persisted_explanation_bundle_payload,
    )
    from polisyos.berl.contracts import can_show_bare_bar_chart

    request = replace(
        _request(methods=methods),
        include_disagreement=include_disagreement,
        residual_cap=residual_cap,
    )
    root = tmp_path / "selected"
    ref = explain_and_persist(_model, request, FileSystemCAS(root))
    loaded = load_explanation_bundle(FileSystemCAS(root), ref)
    parsed, result = validate_persisted_explanation_bundle_payload(loaded.model_dump(mode="json"))

    assert parsed == loaded
    assert set(result.violations) == expected_refusals
    assert can_show_bare_bar_chart(loaded) is (not expected_refusals)
    assert (loaded.disagreement.methods_compared if loaded.disagreement else None) == compared
    if compared:
        assert loaded.disagreement is not None
        assert loaded.disagreement.top_k_jaccard_median == pytest.approx(1.0)
    for method in loaded.methods:
        assert method.infidelity is not None
        assert method.infidelity.confidence == pytest.approx(0.975)
        assert method.infidelity.upper_bound == pytest.approx(
            0.04488273508858168 if residual_cap < 0.1 else 0.53859282106298
        )
    phase5 = _phase5_result(root, ref, "phase5-berl-display-truth-table")
    component = next(
        item for item in phase5.validation_report.phase5_components if item.name == "explanation"
    )
    assert component.status == ("blocked" if expected_refusals else "pass")
    for reason in expected_refusals:
        assert any(reason in item for item in component.blockers)


def test_selected_kernel_prediction_baseline_reconstructs_independent_prediction(
    tmp_path: Path,
) -> None:
    from polisyos.berl import (
        explain_and_persist,
        load_explanation_bundle,
        persist_explanation_bundle,
    )
    from polisyos.berl.contracts.schema import explanation_bundle_schema_id
    from polisyos.core.artifacts.manifest import SchemaInfo
    from polisyos.core.artifacts.store import PutOptions
    from polisyos.core.canon import CanonSpec

    request = _request(methods=("kernel_shap", "gradient"))
    request = replace(
        request, adapter_params={**request.adapter_params, "prediction_baseline": 123.0}
    )
    store = FileSystemCAS(tmp_path)
    ref = explain_and_persist(_model, request, store)
    fresh_store = FileSystemCAS(tmp_path)
    bundle = load_explanation_bundle(fresh_store, ref)
    kernel, gradient = bundle.methods
    baseline = kernel.params.get("prediction_baseline")
    assert isinstance(baseline, float)
    assert ref.manifest_profile_sha256 is not None
    assert bundle.schema_version == "1.0.0"
    assert bundle.prediction.prediction_id == request.prediction_id
    assert bundle.prediction.row_id == request.row_id
    assert bundle.prediction.output_scale == request.output_scale
    assert bundle.model.model_hash == request.model_hash
    assert bundle.feature_context.feature_schema_version == request.feature_schema_version
    background_mean = fsum(_model(row) for row in request.background_rows) / len(
        request.background_rows
    )
    assert baseline == background_mean == 1.0
    assert bundle.prediction.raw_score == _model(request.x) == 3.0
    assert {attribution.feature: attribution.value for attribution in kernel.attributions} == {
        "x1": pytest.approx(2 / 3),
        "x2": pytest.approx(4 / 3),
    }
    assert baseline + fsum(a.value for a in kernel.attributions) == pytest.approx(
        bundle.prediction.raw_score
    )
    assert "prediction_baseline" not in gradient.params
    phase5 = _phase5_result(tmp_path, ref, "phase5-kernel-prediction-baseline")
    explanation = next(
        item for item in phase5.validation_report.phase5_components if item.name == "explanation"
    )
    assert explanation.status == "pass", explanation.blockers

    foreign_view = store.put_json(
        bundle.model_dump(mode="json", round_trip=True),
        PutOptions(
            kind=ref.kind,
            media_type=ref.media_type,
            schema=SchemaInfo(name=explanation_bundle_schema_id(), version="0.9.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    assert str(foreign_view.artifact_id) == str(ref.artifact_id)
    assert foreign_view.manifest_profile_sha256 is not None
    assert foreign_view.manifest_profile_sha256 != ref.manifest_profile_sha256
    for invalid_profile in (foreign_view.manifest_profile_sha256, f"sha256:{'0' * 64}"):
        invalid_ref = ref.model_copy(update={"manifest_profile_sha256": invalid_profile})
        with pytest.raises(ValueError, match="explanation_bundle_manifest_contract_mismatch"):
            load_explanation_bundle(fresh_store, invalid_ref)
    assert load_explanation_bundle(fresh_store, ref) == bundle

    # Old v1 writers could place arbitrary numbers in this open parameter map.
    legacy_params = {**kernel.params, "prediction_baseline": 99.0}
    legacy_kernel = kernel.model_copy(update={"params": legacy_params})
    legacy_bundle = bundle.model_copy(update={"methods": [legacy_kernel, gradient]})
    legacy_ref = persist_explanation_bundle(store, legacy_bundle)
    historical = load_explanation_bundle(fresh_store, legacy_ref)
    assert historical == legacy_bundle
    assert historical.methods[0].params["prediction_baseline"] == 99.0
    assert getattr(historical.methods[0], "prediction_baseline", None) is None
    phase5_legacy = _phase5_result(tmp_path, legacy_ref, "phase5-kernel-legacy-baseline")
    explanation = next(
        item
        for item in phase5_legacy.validation_report.phase5_components
        if item.name == "explanation"
    )
    assert explanation.status == "pass", explanation.blockers


def test_selected_kernel_baseline_is_reserved_to_the_stock_adapter(tmp_path: Path) -> None:
    from polisyos.berl import ExplanationOrchestrator, explain_and_persist, load_explanation_bundle
    from polisyos.berl.adapters import KernelSHAPAdapter

    class CallerAdapter(KernelSHAPAdapter):
        def explain(
            self, model: ScalarModel, x: Mapping[str, float], context: ExplanationContext
        ) -> RawExplanation:
            assert "prediction_baseline" not in context.params
            raw = super().explain(model, x, context)
            return replace(raw, prediction_baseline=99.0, params={"prediction_baseline": 99.0})

    request = _request(methods=("kernel_shap",))
    request = replace(
        request, adapter_params={**request.adapter_params, "prediction_baseline": 111.0}
    )
    ref = explain_and_persist(
        _model,
        request,
        FileSystemCAS(tmp_path),
        orchestrator=ExplanationOrchestrator(adapters={"kernel_shap": CallerAdapter()}),
    )
    (method,) = load_explanation_bundle(FileSystemCAS(tmp_path), ref).methods
    assert method.effective_method_id == "kernel_shap"
    assert "prediction_baseline" not in method.params


def test_alias_display_requires_bound_reuse_evidence_and_refuses_fabricated_comparison() -> None:
    from polisyos.berl import ExplanationOrchestrator, validate_persisted_explanation_bundle_payload

    bundle = ExplanationOrchestrator().explain(_model, _request())
    payload = bundle.model_dump(mode="json")
    method = payload["methods"][1]
    assert method["params"]["reused_method_index"] == 0
    for absent_or_invalid in (None, False, 1):
        method["params"].pop("reused_method_index", None)
        if absent_or_invalid is not None:
            method["params"]["reused_method_index"] = absent_or_invalid
        parsed, validation = validate_persisted_explanation_bundle_payload(payload)
        assert parsed is not None
        assert "missing_disagreement_report" in validation.violations
        assert "alias_only_no_independent_disagreement" not in validation.violations

    method["params"]["reused_method_index"] = 0
    original = method["attributions"][0]["value"]
    method["attributions"][0]["value"] = original + 1.0
    _, validation = validate_persisted_explanation_bundle_payload(payload)
    assert "missing_disagreement_report" in validation.violations

    method["attributions"][0]["value"] = original
    payload.update(
        faithfulness_claim="bounded",
        display_policy="analyst_display",
        disagreement={
            "methods_compared": ["kernel_shap_marginal", "kernel_shap"],
            "top_k_jaccard_median": 1.0,
        },
    )
    _, validation = validate_persisted_explanation_bundle_payload(payload)
    assert not validation.passed
    assert validation.violations == ("alias_only_no_independent_disagreement",)


@pytest.mark.parametrize(
    ("mutation", "expected_error"),
    [
        ("wire_type", "explanation_bundle_persisted_payload_invalid"),
        ("wire_version", "explanation_bundle_manifest_contract_mismatch"),
        ("blob_digest", "explanation_bundle_persisted_payload_invalid"),
    ],
)
def test_selected_wire_refusal_reaches_fresh_phase5_and_runtime(
    tmp_path: Path, mutation: str, expected_error: str
) -> None:
    from polisyos.berl import explain_and_persist, load_explanation_bundle
    from polisyos.berl.contracts.schema import explanation_bundle_schema_id
    from polisyos.core.artifacts.manifest import SchemaInfo
    from polisyos.core.artifacts.store import PutOptions
    from polisyos.core.canon import CanonSpec
    from polisyos.ir import ExplanationBundleRef
    from polisyos.runtime.quality.explanation_reliability import (
        build_berl_warrant_reliability_record,
        evaluate_warrant_berl_reliability,
    )

    root = tmp_path / "selected"
    store = FileSystemCAS(root)
    positive_ref = explain_and_persist(_model, _request(methods=("kernel_shap",)), store)
    original = load_explanation_bundle(FileSystemCAS(root), positive_ref)
    invalid = original.model_dump(mode="json", round_trip=True)
    invalid["bundle_id"] = "independent-invalid-variant"
    if mutation == "wire_type":
        invalid["prediction"]["raw_score"] = str(original.prediction.raw_score)
    if mutation == "wire_version":
        invalid["schema_version"] = "9.9.9"
    stored = store.put_json(
        invalid,
        PutOptions(
            kind="scientist.explanation_bundle",
            media_type="application/json",
            schema=SchemaInfo(name=explanation_bundle_schema_id(), version=original.schema_version),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    assert stored.manifest_profile_sha256 is not None
    bad_ref = ExplanationBundleRef(
        artifact_id=stored.artifact_id, manifest_profile_sha256=stored.manifest_profile_sha256
    )
    if mutation == "blob_digest":
        store._member_path(stored.artifact_id, "blob", None).write_bytes(b"{}")

    with pytest.raises(ValueError, match=expected_error):
        load_explanation_bundle(FileSystemCAS(root), bad_ref)
    blocked = _phase5_result(root, bad_ref, "phase5-berl-wire-refused")
    assert not blocked.publishable
    assert any(expected_error in item for item in blocked.validation_report.gate_failures)

    record = build_berl_warrant_reliability_record(
        reliability_id="berl-wire-refusal",
        claim_id="claim-1",
        explanation_bundle_ref=bad_ref.model_dump_json(),
        validation_thresholds={"max_p95_infidelity_upper_bound": 0.05},
        explanation_bundle=original.model_dump(mode="json"),
    )
    assert record["candidate_diagnostics_status"] == "pass"
    failed = evaluate_warrant_berl_reliability(
        {"warrant_reliability_records": [record]},
        {
            "claim_id": "claim-1",
            "warrant_id": "warrant-1",
            "berl_reliability_refs": [record["reliability_id"]],
        },
        claim_id="claim-1",
        artifact_store=FileSystemCAS(root),
    )
    assert failed.records[0]["threshold_decision"]["status"] == "fail"
    assert any(
        issue.code == "policy_design_warrant_berl_bundle_unresolved" for issue in failed.issues
    )
    assert load_explanation_bundle(FileSystemCAS(root), positive_ref) == original
    restored = _phase5_result(root, positive_ref, "phase5-berl-wire-restored")
    explanation = next(
        item for item in restored.validation_report.phase5_components if item.name == "explanation"
    )
    assert explanation.status == "pass", explanation.blockers


def test_explanation_orchestrator_explain_keeps_its_in_memory_bundle_contract() -> None:
    from polisyos.berl import ExplanationBundle, ExplanationOrchestrator

    bundle = ExplanationOrchestrator().explain(_model, _request())

    assert isinstance(bundle, ExplanationBundle)
    assert [method.requested_method_id for method in bundle.methods] == [
        "kernel_shap_marginal",
        "kernel_shap",
    ]
    assert all(method.effective_method_id == "kernel_shap" for method in bundle.methods)


def test_explain_and_persist_propagates_writer_failure_without_a_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.berl import explain_and_persist
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.artifacts.store import PutOptions

    def fail_put_bytes(
        self: FileSystemCAS,
        data: bytes,
        opts: PutOptions,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef:
        raise OSError("simulated BERL CAS writer failure")

    monkeypatch.setattr(FileSystemCAS, "put_bytes", fail_put_bytes)
    store = FileSystemCAS(tmp_path / "writer-failure")

    with pytest.raises(OSError, match="simulated BERL CAS writer failure"):
        explain_and_persist(_model, _request(), store)

    assert store.iter_artifact_ids() == []


def test_explain_and_persist_keeps_unsupported_conditional_request_diagnostic(
    tmp_path: Path,
) -> None:
    from polisyos.berl import explain_and_persist, load_explanation_bundle
    from polisyos.runtime.quality.explanation_reliability import (
        build_berl_warrant_reliability_record,
        evaluate_warrant_berl_reliability,
    )

    store_root = tmp_path / "conditional-cas"
    request = _request(
        methods=("kernel_shap_conditional",),
        feature_dependence_policy="conditional_observational",
    )
    ref = explain_and_persist(_model, request, FileSystemCAS(store_root))
    loaded = load_explanation_bundle(FileSystemCAS(store_root), ref)
    method = loaded.methods[0]

    assert method.requested_method_id == "kernel_shap_conditional"
    assert method.effective_method_id is None
    assert method.scope == "diagnostic"
    assert method.attributions == []
    assert method.infidelity is None
    assert loaded.display_policy == "diagnostic_only"
    assert loaded.faithfulness_claim == "unbounded"

    phase5 = _phase5_result(store_root, ref, "phase5-conditional-diagnostic")
    phase5_explanation = next(
        component
        for component in phase5.validation_report.phase5_components
        if component.name == "explanation"
    )
    assert phase5.validation_report.verdict == "blocked"
    assert phase5_explanation.status == "blocked"
    assert any("conditional_feature_law_unverified" in item for item in phase5_explanation.blockers)

    record = build_berl_warrant_reliability_record(
        reliability_id="berl-service-bridge-conditional-record",
        claim_id="claim-conditional",
        explanation_bundle_ref=ref.model_dump_json(),
        validation_thresholds={"max_p95_infidelity_upper_bound": 0.05},
        explanation_bundle=loaded.model_dump(mode="json"),
        expected_explanation_subject={
            "prediction_id": request.prediction_id,
            "model_hash": request.model_hash,
            "feature_schema_version": request.feature_schema_version,
        },
    )
    runtime = evaluate_warrant_berl_reliability(
        {"warrant_reliability_records": [record]},
        {
            "claim_id": "claim-conditional",
            "warrant_id": "warrant-conditional",
            "berl_reliability_refs": [record["reliability_id"]],
        },
        claim_id="claim-conditional",
        artifact_store=FileSystemCAS(store_root),
    )
    runtime_record = runtime.records[0]
    runtime_diagnostics = runtime_record["candidate_diagnostics"]
    assert runtime_diagnostics["source"] == "selected_cas_bundle"
    assert runtime_diagnostics["threshold_decision"]["status"] == "fail"
    assert (
        "conditional_feature_law_unverified"
        in runtime_diagnostics["threshold_decision"]["violations"]
    )
    assert runtime_record["threshold_decision"]["status"] == "fail"
    assert any("conditional_feature_law_unverified" in issue.message for issue in runtime.issues)
