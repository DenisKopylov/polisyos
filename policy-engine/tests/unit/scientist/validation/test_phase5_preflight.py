from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import ArtifactRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.ir.analytics.sensitivity import (
    EValueResult,
    SensitivityAnalysisBundle,
    SensitivityAnalysisIndex,
    SensitivityResult,
    persist_sensitivity_analysis_bundle,
    persist_sensitivity_result,
)
from polisyos.ir.governance.validation import (
    Phase5GateComponent,
    ValidationReport,
    load_validation_report,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_EXPLANATION_BUNDLE_REF,
    ARTIFACT_FAIRNESS_AUDIT_REPORT_REF,
    ARTIFACT_SENSITIVITY_ANALYSIS_BUNDLE_REF,
    ARTIFACT_SENSITIVITY_RESULT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.validation.phase5_preflight import (
    Phase5ArtifactPreflightInput,
    Phase5ValidationBlocked,
    build_phase5_validation_report,
    enforce_phase5_validation_report,
    run_phase5_artifact_preflight,
)


def _ctx() -> ExecutionContext:
    return cast("ExecutionContext", object())


def _state(**params: object) -> ExperimentState:
    return ExperimentState(run_id="phase5-test", params=dict(params))


def _passing_judge_verdict() -> dict[str, object]:
    return {
        "per_judge": {
            name: {"judge_name": name, "passed": True, "is_fatal": True}
            for name in (
                "structural",
                "statistical",
                "robustness",
                "governance",
                "reproducibility",
                "compute",
            )
        },
        "composite_decision": "promote",
        "blocking_failures": [],
        "warnings": [],
    }


def test_validation_report_v2_accepts_legacy_and_phase5_payloads() -> None:
    legacy = ValidationReport(error_summary="ok", issues=[])
    assert legacy.schema_version == "2.0"
    assert legacy.verdict == "pass"
    assert legacy.readiness == "ready"

    report = ValidationReport(
        error_summary="blocked",
        issues=[],
        verdict="blocked",
        readiness="blocked",
        phase5_components=[
            Phase5GateComponent(
                name="prior_sensitivity",
                status="blocked",
                blockers=["Prior-sensitivity checks were not run."],
            )
        ],
        gate_failures=["Prior-sensitivity checks were not run."],
    )
    assert report.phase5_components[0].name == "prior_sensitivity"


def test_preflight_blocks_prior_sensitivity_not_run() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "contract_id": "foundry.bayesian.posterior_result.v1",
            "prior_sensitivity": {"status": "NOT_RUN"},
        },
        artifact_kind="posterior_result",
    )

    assert report.verdict == "blocked"
    assert "Prior-sensitivity checks were not run." in report.gate_failures
    with pytest.raises(Phase5ValidationBlocked):
        enforce_phase5_validation_report(report)


def test_preflight_blocks_missing_conditional_coverage_for_interval_claim() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "contract_id": "foundry.ml.prediction_interval_result.v1",
            "lower": [0.1],
            "upper": [0.9],
        },
        artifact_kind="prediction_interval_result",
    )

    assert report.verdict == "blocked"
    assert any("conditional coverage" in failure.lower() for failure in report.gate_failures)


def test_preflight_blocks_unbounded_diagnostic_only_explanations() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "kind": "scientist.explanation_bundle",
            "faithfulness_claim": "diagnostic_only",
            "display_policy": "diagnostic_only",
            "berl_validation": {"status": "pass"},
        },
        artifact_kind="scientist.explanation_bundle",
    )

    assert report.verdict == "blocked"
    assert any("bounded-infidelity" in failure for failure in report.gate_failures)
    assert any("diagnostic-only" in failure for failure in report.gate_failures)


def test_preflight_blocks_required_fairness_refusal() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(high_impact=True),
        artifact_payload={"fairness_audit": {"status": "REFUSE"}},
        artifact_kind="scientist.fairness_audit_report",
    )

    assert report.verdict == "blocked"
    assert any(failure == "Fairness audit status is refuse." for failure in report.gate_failures)


def test_preflight_blocks_sensitivity_indices_without_uncertainty() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "kind": "scientist.sensitivity_analysis_bundle",
            "bundle_id": "bundle-1",
            "indices": [{"name": "sobol_total", "estimate": 0.42}],
        },
        artifact_kind="scientist.sensitivity_analysis_bundle",
    )

    assert report.verdict == "blocked"
    assert any("lacks uncertainty evidence" in failure for failure in report.gate_failures)


def test_preflight_blocks_canonical_sensitivity_bundle_without_indices() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "kind": "scientist.sensitivity_analysis_bundle",
            "bundle_id": "bundle-1",
            "indices": [],
        },
        artifact_kind="scientist.sensitivity_analysis_bundle",
    )

    assert report.verdict == "blocked"
    assert any("no normalized index list" in failure for failure in report.gate_failures)


@pytest.mark.parametrize(
    "source",
    ["historical_bundle", "asserted_scale_index", "legacy_result", "nested_legacy_bundle"],
)
def test_analyst_publication_blocks_selected_unbound_e_value(tmp_path: Path, source: str) -> None:
    writer = FileSystemCAS(tmp_path)
    ir_store = ensure_ir_artifact_store(writer)
    if source == "legacy_result":
        key = ARTIFACT_SENSITIVITY_RESULT_REF
        saved_ref = persist_sensitivity_result(
            ir_store,
            SensitivityResult(
                e_value=1.8,
                e_value_ci_lower=1.3,
                conversion_method="risk_ratio",
                e_value_result=EValueResult(
                    raw_effect=1.25,
                    rr_equivalent=1.25,
                    method="risk_ratio",
                    ci_rr=(1.08, 1.52),
                ),
                rosenbaum_gamma=1.4,
            ),
        )
    else:
        key = ARTIFACT_SENSITIVITY_ANALYSIS_BUNDLE_REF
        source_payloads = {}
        if source == "historical_bundle":
            index = SensitivityAnalysisIndex(name="e_value", estimate=1.8, ci=(1.3, 1.8))
        elif source == "asserted_scale_index":
            index = SensitivityAnalysisIndex(
                name="sensitivity",
                parameter="E-Value",
                estimate=1.8,
                standard_error=0.1,
                metadata={"effect_scale": "risk_ratio", "run_id": "phase5-test"},
            )
        else:
            index = SensitivityAnalysisIndex(
                name="rosenbaum_gamma", estimate=1.4, standard_error=0.1
            )
            source_payloads = {
                "legacy": {"sensitivity_auto": {"e_value": 1.8, "conversion_method": "risk_ratio"}}
            }
        saved_ref = persist_sensitivity_analysis_bundle(
            ir_store,
            SensitivityAnalysisBundle(
                bundle_id=source, indices=[index], source_payloads=source_payloads
            ),
        )
    ref = ArtifactRef.model_validate(saved_ref.model_dump(mode="json"))
    historical_bytes = writer.get_bytes(ref)
    state = ExperimentState(
        run_id="phase5-test",
        params={"judge_verdict": _passing_judge_verdict()},
        artifacts_index={key: ref},
    )
    reader = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=reader))

    result = run_phase5_artifact_preflight(
        ctx, state, Phase5ArtifactPreflightInput(artifact_kind="scientist.decision_packet")
    )

    reopened = FileSystemCAS.open_existing_read_only(tmp_path)
    report = load_validation_report(ensure_ir_artifact_store(reopened), result.validation_ref)
    sensitivity = next(c for c in report.phase5_components if c.name == "sensitivity")
    assert not result.publishable
    assert report.verdict == sensitivity.status == "blocked"
    assert str(ref.artifact_id) in sensitivity.evidence_refs
    assert report.gate_failures == sensitivity.blockers
    assert any("selected_effect_scale_not_established" in item for item in sensitivity.blockers)
    assert reopened.get_bytes(ref) == historical_bytes


@pytest.mark.parametrize("source", ["inline_raw", "inline_typed", "typed_ref", "hash_ref"])
def test_analyst_publication_blocks_e_value_in_sensitivity_target(
    tmp_path: Path, source: str
) -> None:
    store = FileSystemCAS(tmp_path)
    candidate = SensitivityResult(e_value=1.8, e_value_ci_lower=1.3, conversion_method="risk_ratio")
    artifact_payload: object = None
    artifact_ref: ArtifactRef | str | None = None
    artifact_kind: str | None = "ir.sensitivity_result"
    if source == "inline_raw":
        artifact_payload = candidate.model_dump(mode="json")
    elif source == "inline_typed":
        artifact_payload = candidate
    else:
        saved_ref = persist_sensitivity_result(ensure_ir_artifact_store(store), candidate)
        artifact_ref = ArtifactRef.model_validate(saved_ref.model_dump(mode="json"))
        if source == "hash_ref":
            artifact_ref = str(artifact_ref.artifact_id)
            artifact_kind = None
    ctx = cast("ExecutionContext", SimpleNamespace(store=FileSystemCAS(tmp_path)))

    result = run_phase5_artifact_preflight(
        ctx,
        _state(judge_verdict=_passing_judge_verdict()),
        Phase5ArtifactPreflightInput(
            artifact_payload=artifact_payload,
            artifact_ref=artifact_ref,
            artifact_kind=artifact_kind,
        ),
    )

    reopened = FileSystemCAS.open_existing_read_only(tmp_path)
    report = load_validation_report(ensure_ir_artifact_store(reopened), result.validation_ref)
    sensitivity = next(c for c in report.phase5_components if c.name == "sensitivity")
    assert not result.publishable
    assert report.verdict == sensitivity.status == "blocked"
    assert report.gate_failures == sensitivity.blockers
    assert any("selected_effect_scale_not_established" in item for item in sensitivity.blockers)


def test_analyst_publication_preserves_independent_sensitivity_indices(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    bundle = SensitivityAnalysisBundle(
        bundle_id="non-e-indices",
        indices=[
            SensitivityAnalysisIndex(
                name="sobol_total", estimate=0.42, ci=(0.2, 0.6), parameter="dose"
            ),
            SensitivityAnalysisIndex(name="rosenbaum_gamma", estimate=1.4, standard_error=0.1),
        ],
        diagnostics={"e_value_status": "not_established", "e_value": None},
        source_payloads={
            "legacy": {
                "sensitivity_auto": {"e_value": None},
                "metadata": {
                    "thresholds": {"e_value": 2.0},
                    "audit_note": "The prior E-value was 1.8",
                },
            }
        },
    )
    saved_ref = persist_sensitivity_analysis_bundle(ensure_ir_artifact_store(store), bundle)
    ref = ArtifactRef.model_validate(saved_ref.model_dump(mode="json"))
    state = ExperimentState(
        run_id="phase5-test",
        params={"judge_verdict": _passing_judge_verdict()},
        artifacts_index={ARTIFACT_SENSITIVITY_ANALYSIS_BUNDLE_REF: ref},
    )

    result = run_phase5_artifact_preflight(
        ctx,
        state,
        Phase5ArtifactPreflightInput(
            artifact_kind="scientist.decision_packet",
            artifact_payload={
                "sensitivity_indices": [bundle.indices[0].model_dump(mode="json")],
                "audit": {
                    "standalone_candidate": {
                        "kind": "ir.sensitivity_result",
                        "e_value": 1.8,
                        "conversion_method": "risk_ratio",
                    }
                },
            },
        ),
    )

    sensitivity = next(
        c for c in result.validation_report.phase5_components if c.name == "sensitivity"
    )
    assert result.publishable
    assert sensitivity.status == "pass"
    assert str(ref.artifact_id) in sensitivity.evidence_refs
    assert not sensitivity.blockers


def test_sensitivity_bundle_requires_uncertainty_or_explicit_blocking_reason() -> None:
    with pytest.raises(ValidationError):
        SensitivityAnalysisBundle(
            bundle_id="bundle-1",
            indices=[{"name": "sobol_total", "estimate": 0.42}],
        )

    bundle = SensitivityAnalysisBundle(
        bundle_id="bundle-1",
        indices=[{"name": "sobol_total", "estimate": 0.42, "ci": (0.2, 0.6)}],
    )
    assert bundle.indices[0].ci == (0.2, 0.6)


def test_preflight_blocks_strict_advisor_disagreement_states() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(phase5_require_advisor_consensus=True),
        artifact_payload={
            "cross_method_consensus": {
                "status": "not_comparable",
                "recommendation_allowed": False,
            }
        },
        artifact_kind="scientist.method_advisor_result",
    )

    assert report.verdict == "blocked"
    assert any("not_comparable" in failure for failure in report.gate_failures)


def test_preflight_blocks_missing_required_six_judge_stack() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(phase5_require_judge_verdict=True),
        artifact_payload={"summary": "candidate decision packet"},
        artifact_kind="scientist.decision_packet",
    )

    assert report.verdict == "blocked"
    assert any("six-judge" in failure.lower() for failure in report.gate_failures)


def test_preflight_loads_fairness_ref_from_cas(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    fairness_ref = store.put_json(
        {
            "kind": "scientist.fairness_audit_report",
            "status": "REFUSE",
            "deployable": False,
            "auto_decision_allowed": False,
            "audit_id": "audit-1",
        },
        PutOptions(
            kind="scientist.fairness_audit_report",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.fairness_audit_report", version="1.0"),
        ),
    )
    state = ExperimentState(
        run_id="phase5-test",
        params={"high_impact": True},
        artifacts_index={ARTIFACT_FAIRNESS_AUDIT_REPORT_REF: fairness_ref},
    )

    report = build_phase5_validation_report(
        ctx,
        state,
        artifact_payload={"requires_fairness_audit": True},
        artifact_kind="scientist.decision_packet",
    )

    assert report.verdict == "blocked"
    assert str(fairness_ref.artifact_id) in report.evidence_refs
    assert any(failure == "Fairness audit status is refuse." for failure in report.gate_failures)


@pytest.mark.parametrize(
    ("reference", "expected_error"),
    [
        ("not-an-artifact-ref", "explanation_bundle_ref_invalid"),
        ("sha256:" + "1" * 64, "explanation_bundle_ref_invalid"),
        (
            {
                "artifact_id": "sha256:" + "0" * 64,
                "kind": "scientist.other_bundle",
                "media_type": "application/json",
            },
            "explanation_bundle_ref_invalid",
        ),
        (
            {
                "artifact_id": "sha256:" + "0" * 64,
                "kind": "scientist.explanation_bundle",
                "media_type": "application/json",
            },
            "explanation_bundle_manifest_contract_mismatch",
        ),
        (
            {
                "artifact_id": "sha256:" + "0" * 64,
                "kind": "scientist.explanation_bundle",
                "media_type": "application/json",
                "manifest_profile_sha256": "sha256:not-a-digest",
            },
            "explanation_bundle_ref_invalid",
        ),
    ],
)
def test_preflight_refuses_present_malformed_explanation_refs(
    tmp_path, reference: object, expected_error: str
) -> None:
    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    report = build_phase5_validation_report(
        ctx,
        _state(),
        artifact_payload={ARTIFACT_EXPLANATION_BUNDLE_REF: reference},
        artifact_kind="scientist.decision_packet",
    )

    resolution = next(
        component
        for component in report.phase5_components
        if component.name == "evidence_resolution"
    )
    assert resolution.status == "blocked"
    failed_refs = report.normalized_payload["phase5"]["failed_evidence_refs"]
    assert any(expected_error in str(item) for item in failed_refs)


def test_preflight_blocks_underachieved_prior_sensitivity_tier() -> None:
    report = build_phase5_validation_report(
        _ctx(),
        _state(),
        artifact_payload={
            "prior_sensitivity": {
                "status": "PASS",
                "readiness_tier_requested": "ReadinessTier.TIER_2",
                "readiness_tier_achieved": "tier_1",
            }
        },
        artifact_kind="foundry.bayesian.posterior_result.v2",
    )

    assert report.verdict == "blocked"
    assert any("tier was not achieved" in failure for failure in report.gate_failures)


def test_analyst_publication_persists_blocking_judge_verdict_when_missing_input(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    result = run_phase5_artifact_preflight(
        ctx,
        _state(),
        Phase5ArtifactPreflightInput(
            artifact_payload={"summary": "analyst packet"},
            artifact_kind="scientist.decision_packet",
            analyst_facing=True,
        ),
    )

    assert not result.publishable
    assert result.judge_verdict_ref is not None
    assert result.validation_report.judge_verdict_ref == str(result.judge_verdict_ref.artifact_id)
    assert any("judge" in failure.lower() for failure in result.validation_report.gate_failures)


def test_analyst_publication_accepts_attached_full_judge_verdict(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    result = run_phase5_artifact_preflight(
        ctx,
        _state(judge_verdict=_passing_judge_verdict()),
        Phase5ArtifactPreflightInput(
            artifact_payload={"summary": "analyst packet"},
            artifact_kind="scientist.decision_packet",
            analyst_facing=True,
        ),
    )

    assert result.publishable
    assert result.judge_verdict_ref is not None
    assert result.validation_report.verdict == "pass"


def _present_berl_payload() -> dict[str, object]:
    """Portable real BERL contract input, independently bounded heldout evidence."""
    return {
        "kind": "scientist.explanation_bundle",
        "schema_version": "1.0.0",
        "bundle_id": "portable-berl",
        "created_at": "2026-10-08T00:00:00Z",
        "faithfulness_claim": "bounded",
        "display_policy": "analyst_display",
        "model": {"model_id": "model", "model_hash": "sha256:fixture", "model_class": "linear"},
        "prediction": {
            "prediction_id": "p",
            "row_id": "r",
            "output_name": "y",
            "output_scale": "kg",
            "raw_score": 1.0,
        },
        "feature_context": {
            "feature_values_ref": "fixture:features",
            "feature_schema_version": "1",
        },
        "assumptions": {
            "perturbation_distribution": {"name": "portable"},
            "feature_dependence_policy": {"primary": "marginal"},
        },
        "methods": [
            {
                "method_id": "portable",
                "library": "fixture",
                "library_version": "1",
                "params": {"draws": 100},
                "infidelity": {
                    "point_estimate": 0.002,
                    "upper_bound": 0.01,
                    "confidence": 0.95,
                    "n_eval_perturbations": 100,
                    "residual_cap": 1.0,
                    "bound_type": "empirical_bernstein_heldout",
                    "evaluation_split": "heldout",
                },
            }
        ],
        "audit": {"code_version": "fixture@1", "random_seeds": [1]},
        "validity": {"support_check": {}},
    }


def test_preflight_runs_present_berl_input_and_ignores_success_marker() -> None:
    payload = _present_berl_payload()
    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    component = next(c for c in report.phase5_components if c.name == "explanation")
    assert component.status == "pass"
    payload["methods"][0]["infidelity"]["upper_bound"] = 0.9
    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    assert any("p95_infidelity_upper_bound_exceeds_tolerance" in x for x in report.gate_failures)


@pytest.mark.parametrize(
    ("mutation", "wire_error"),
    [
        ("unknown_version", "explanation_bundle_manifest_contract_mismatch"),
        ("omitted_version", "explanation_bundle_persisted_field_missing"),
        ("coercible_score", "explanation_bundle_persisted_payload_invalid"),
    ],
)
def test_preflight_refuses_construction_only_persisted_explanation_inputs(
    mutation: str, wire_error: str
) -> None:
    payload = _present_berl_payload()
    if mutation == "unknown_version":
        payload["schema_version"] = "9.9.9"
    elif mutation == "omitted_version":
        del payload["schema_version"]
    else:
        payload["prediction"]["raw_score"] = "1.0"

    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    component = next(c for c in report.phase5_components if c.name == "explanation")

    assert component.status == "blocked"
    assert any(wire_error in blocker for blocker in component.blockers)


@pytest.mark.parametrize(
    ("profile", "expected_violation"),
    [
        ("conditional_observational", "conditional_feature_law_unverified"),
        ("future_profile", "feature_dependence_profile_unsupported"),
    ],
)
def test_preflight_blocks_unadmitted_feature_dependence_profiles(
    profile: str,
    expected_violation: str,
) -> None:
    payload = _present_berl_payload()
    policy = payload["assumptions"]["feature_dependence_policy"]
    policy["primary"] = profile
    method = payload["methods"][0]
    method["assumptions"] = {"feature_dependence_policy": profile}
    payload["audit"]["artifact_refs"] = ["cas://self-attested/conditional-law-verified"]

    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    component = next(c for c in report.phase5_components if c.name == "explanation")

    assert component.status == "blocked"
    assert any(expected_violation in blocker for blocker in component.blockers)


def test_preflight_preserves_typed_reason_for_malformed_profile() -> None:
    payload = _present_berl_payload()
    payload["assumptions"]["feature_dependence_policy"]["primary"] = {
        "profile": "conditional_observational"
    }

    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    component = next(c for c in report.phase5_components if c.name == "explanation")

    assert component.status == "blocked"
    assert any("feature_dependence_profile_malformed" in item for item in component.blockers)


def test_preflight_blocks_method_policy_profile_mismatch() -> None:
    payload = _present_berl_payload()
    payload["methods"][0]["assumptions"] = {"feature_dependence_policy": "marginal_interventional"}

    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    component = next(c for c in report.phase5_components if c.name == "explanation")

    assert component.status == "blocked"
    assert any("method_feature_dependence_profile_mismatch" in item for item in component.blockers)


@pytest.mark.parametrize("mutation", ["marker_only", "malformed", "unavailable"])
def test_preflight_fails_closed_when_actual_berl_validation_is_unavailable(
    mutation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _present_berl_payload()
    if mutation == "marker_only":
        payload = {
            "kind": "scientist.explanation_bundle",
            "faithfulness_claim": "bounded",
            "berl_validation": {"status": "pass"},
        }
    elif mutation == "malformed":
        payload["model"] = {"model_id": "model"}
    else:
        import polisyos.scientist.validation.phase5_preflight as phase5

        monkeypatch.setattr(phase5, "_run_berl_validation", lambda record: None)
    report = build_phase5_validation_report(
        _ctx(), _state(), artifact_payload=payload, artifact_kind="scientist.explanation_bundle"
    )
    expected_reason = {
        "marker_only": "feature_dependence_profile_malformed",
        "malformed": "explanation_bundle_persisted_payload_invalid",
        "unavailable": "validation unavailable or input malformed",
    }[mutation]
    assert any(expected_reason in x for x in report.gate_failures)


def test_publication_result_uses_same_persisted_owner_loaded_report(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polisyos.scientist.validation.phase5_preflight as phase5_preflight

    store = FileSystemCAS(tmp_path / "cas")
    ctx = cast("ExecutionContext", SimpleNamespace(store=store))
    original_loader = phase5_preflight.load_validation_report
    loaded: list[tuple[object, object]] = []

    def observe_owner_load(store_arg, ref_arg):
        report_arg = original_loader(store_arg, ref_arg)
        loaded.append((ref_arg, report_arg))
        return report_arg

    monkeypatch.setattr(phase5_preflight, "load_validation_report", observe_owner_load)
    result = run_phase5_artifact_preflight(
        ctx,
        _state(judge_verdict=_passing_judge_verdict()),
        Phase5ArtifactPreflightInput(
            artifact_payload={"summary": "analyst packet"},
            artifact_kind="scientist.decision_packet",
            analyst_facing=True,
        ),
    )

    assert result.publishable
    assert len(loaded) == 1
    loaded_ref, loaded_report = loaded[0]
    assert loaded_ref == result.validation_ref
    assert result.validation_report is loaded_report
    assert result.readiness == loaded_report.readiness
    assert result.publishable == (
        loaded_report.verdict not in {"fail", "blocked"}
        and loaded_report.readiness not in {"restricted", "blocked"}
    )
