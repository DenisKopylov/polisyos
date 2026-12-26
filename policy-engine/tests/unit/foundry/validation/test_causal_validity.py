from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import numpy as np
import pytest

from polisyos.core.artifacts import load_core_json_artifact
from polisyos.core.artifacts.manifest import SchemaInfo, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.execution_plan import ArtifactRef
from polisyos.foundry.validation.causal_validity import (
    AIPW_REFERENCE_COMPARISON_KIND,
    AIPW_REFERENCE_ORACLE_KIND,
    REPORT_KIND,
    REPORT_REF_KEY,
    AIPWSyntheticReferenceOracle,
    build_aipw_synthetic_reference_comparison,
    build_causal_statistical_validity_report,
    persist_aipw_synthetic_reference_comparison,
    persist_aipw_synthetic_reference_oracle,
    persist_causal_statistical_validity_report,
    read_aipw_synthetic_reference_comparison,
)

FIXTURE_PATH = Path(__file__).parents[3] / "_golden" / "foundry" / "causal_validity" / "cases.json"
REQUIRED_SCENARIOS = {
    "known_answer",
    "placebo",
    "negative_control",
    "missingness_stress",
    "uncertainty_calibration",
}
REQUIRED_CONTRACT_FIELDS = {
    "expected_assumptions",
    "input_shape",
    "estimand",
    "uncertainty_type",
    "minimum_sample_diagnostics",
    "failure_modes",
}


def _fixture_cases() -> list[dict[str, object]]:
    payload = json.loads(FIXTURE_PATH.read_text())
    return list(payload["cases"])


def test_causal_validity_report_declares_method_contracts_and_passes_fixtures() -> None:
    report = build_causal_statistical_validity_report(
        benchmark_cases=_fixture_cases(),
        benchmark_suite_id="foundry-causal-statistical-validity-offline-v1",
    )

    assert report["schema_version"] == "policyos.foundry.causal_statistical_validity.v1"
    assert report["status"] == "pass"
    assert report["blocking_issue_count"] == 0
    assert report["ref_key"] == REPORT_REF_KEY
    assert set(report["summary"]["scenarios"]) >= REQUIRED_SCENARIOS

    families = report["method_families"]
    assert set(families) >= {
        "difference_in_differences",
        "synthetic_control",
        "regression_discontinuity",
    }
    for family in families.values():
        assert REQUIRED_CONTRACT_FIELDS.issubset(family)
        assert family["expected_assumptions"]
        assert family["failure_modes"]

    known_answers = [case for case in report["cases"] if case["scenario"] == "known_answer"]
    assert known_answers
    assert all(case["known_answer"]["within_tolerance"] for case in known_answers)


def test_known_answer_fixture_fails_outside_declared_tolerance() -> None:
    cases = _fixture_cases()
    cases[0] = deepcopy(cases[0])
    cases[0]["observed_effect"] = 0.061

    report = build_causal_statistical_validity_report(benchmark_cases=cases)

    issue_codes = {issue["code"] for issue in report["issues"]}
    assert report["status"] == "fail"
    assert "known_answer_outside_tolerance" in issue_codes


def test_placebo_and_negative_controls_block_confident_causal_outputs() -> None:
    cases = _fixture_cases()
    placebo = deepcopy(next(case for case in cases if case["scenario"] == "placebo"))
    placebo["case_id"] = "did_bad_placebo"
    placebo["observed_effect"] = 0.05
    placebo["recommendation_confidence"] = 0.93
    placebo["degradation_status"] = "pass"
    placebo["uncertainty"] = {
        "type": "cluster_bootstrap_ci",
        "level": 0.95,
        "interval": [0.031, 0.069],
        "standard_error": 0.01,
    }
    negative_control = deepcopy(
        next(case for case in cases if case["scenario"] == "negative_control")
    )
    negative_control["case_id"] = "synthetic_control_bad_negative_control"
    negative_control["observed_effect"] = -0.04
    negative_control["recommendation_confidence"] = 0.91
    negative_control["degradation_status"] = "pass"
    negative_control["uncertainty"] = {
        "type": "placebo_permutation_interval",
        "level": 0.9,
        "interval": [-0.055, -0.023],
        "standard_error": 0.009,
    }

    report = build_causal_statistical_validity_report(benchmark_cases=[placebo, negative_control])

    issue_codes = {issue["code"] for issue in report["issues"]}
    assert report["status"] == "fail"
    assert "placebo_confident_effect" in issue_codes
    assert "negative_control_confident_effect" in issue_codes


def test_sensitivity_power_missingness_and_uncertainty_failures_are_blocking() -> None:
    cases = _fixture_cases()
    bad = deepcopy(cases[0])
    bad["case_id"] = "did_underpowered_sensitivity_failure"
    bad["sample_diagnostics"] = {
        "sample_size": 88,
        "min_required_sample_size": 240,
        "effective_sample_size": 71,
        "power": 0.41,
        "min_power": 0.8,
    }
    bad["sensitivity"] = {"status": "fail", "reason": "e_value_below_floor"}
    bad["missingness"] = {
        "status": "fail",
        "missing_rate": 0.18,
        "max_missing_rate": 0.1,
    }
    bad["uncertainty_calibration"] = {
        "status": "fail",
        "coverage": 0.81,
        "target_coverage": 0.95,
        "tolerance": 0.03,
    }

    report = build_causal_statistical_validity_report(benchmark_cases=[bad])

    issues = {issue["code"]: issue for issue in report["issues"]}
    assert report["status"] == "fail"
    assert issues["sample_adequacy_failure"]["severity"] == "fail"
    assert issues["power_failure"]["quality_blocking"] is True
    assert issues["sensitivity_failure"]["quality_blocking"] is True
    assert issues["missingness_stress_failure"]["quality_blocking"] is True
    assert issues["uncertainty_calibration_failure"]["quality_blocking"] is True


def test_report_persistence_uses_causal_statistical_validity_ref_key(tmp_path: Path) -> None:
    report = build_causal_statistical_validity_report(benchmark_cases=_fixture_cases())
    store = FileSystemCAS(tmp_path)

    ref = persist_causal_statistical_validity_report(store, report)

    assert ref.kind == REPORT_KIND
    assert report["ref_key"] == REPORT_REF_KEY
    assert store.has(ref.artifact_id)


def test_aipw_reference_comparison_is_source_bound_and_recomputed_on_fresh_read(
    tmp_path: Path,
) -> None:
    """One pinned AIPW run is compared to persisted synthetic potential outcomes."""
    from polisyos.core.artifacts import ensure_ir_artifact_store
    from polisyos.foundry.methods.catalog.causal import ensure_causal_methods_registered
    from polisyos.foundry.methods.catalog.causal.protocols import HTEObservationalData
    from polisyos.foundry.methods.catalog.causal.treatment_effects import AIPWEstimator
    from polisyos.foundry.validation.method_quality import (
        REPORT_KIND as METHOD_QUALITY_REPORT_KIND,
    )
    from polisyos.foundry.validation.method_quality import (
        build_foundry_method_report_from_execution_outputs,
        normalize_foundry_method_report,
        normalize_foundry_method_report_with_aipw_reference,
        persist_foundry_method_report,
        read_foundry_method_report_with_aipw_reference,
    )
    from polisyos.ir.analytics.causal import persist_causal_effect_report
    from polisyos.scientist.compute.job_spec import JobSpec
    from polisyos.scientist.compute.runner import run_job

    ensure_causal_methods_registered()
    store = FileSystemCAS(tmp_path / "cas")
    covariate = np.repeat(np.asarray([0.0, 0.0, 1.0, 1.0]), 50)
    treatment = np.repeat(np.asarray([0.0, 1.0, 0.0, 1.0]), 50)
    control = 10.0 + 3.0 * covariate
    treated = control + 1.0 + 2.0 * covariate
    observed = np.where(treatment == 1.0, treated, control)
    source = HTEObservationalData(
        outcome=observed,
        treatment=treatment,
        covariates=covariate[:, None],
        feature_names=["baseline_covariate"],
        sample_ids=np.arange(len(treatment)),
        metadata={"outcome_unit": "usd", "fixture_id": "aipw-balanced-panel-v1"},
    )
    source_ref = store.put_json(
        source.model_dump(mode="json"),
        PutOptions(
            kind="ir.observational_data",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.HTEObservationalData", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    loaded_source = HTEObservationalData.model_validate(load_core_json_artifact(store, source_ref))
    params = {
        "propensity_backend": "logistic",
        "outcome_backend": "linear",
        "calibration_mode": "none",
        "outcome_scaling": "raw",
        "crossfit_folds": 2,
        "n_repeats": 1,
        "random_seed": 18,
        "ci_mode": "wald",
        "inference_profile": "regular_iid",
        "coverage_guard": "off",
    }
    job = run_job(
        JobSpec(
            job_kind="method",
            method_fqn=AIPWEstimator.signature.fqn,
            method_version="1.0.0",
            method_params=params,
            seed=18,
            input_refs={"causal_observational_data": source_ref},
        ),
        cas_root=store.root,
        method_state=loaded_source,
    )
    assert not job.issues, job.issues
    assert job.method_result_ref is not None and job.method_evidence_ref is not None
    assert job.method_result_ref.manifest_profile_sha256 is not None
    assert job.method_evidence_ref.manifest_profile_sha256 is not None
    report = job.final_state["report"]
    report_ref = persist_causal_effect_report(
        ensure_ir_artifact_store(store),
        report,
        inputs=[input_ref_from_artifact_ref(job.method_result_ref, role="native_method_result")],
        return_selected_profile=True,
    )
    report_ref_core = ArtifactRef.model_validate(report_ref.model_dump(mode="python"))

    oracle = AIPWSyntheticReferenceOracle(
        oracle_id="aipw-balanced-panel-ate-v1",
        method_fqn=AIPWEstimator.signature.fqn,
        source_ref=source_ref,
        outcome_unit="usd",
        control_potential_outcomes=tuple(float(value) for value in control),
        treated_potential_outcomes=tuple(float(value) for value in treated),
        tolerance=1e-8,
    )
    oracle_ref = persist_aipw_synthetic_reference_oracle(store, oracle)
    comparison_ref = persist_aipw_synthetic_reference_comparison(
        store,
        oracle_ref=oracle_ref,
        method_result_ref=job.method_result_ref,
        method_evidence_ref=job.method_evidence_ref,
        causal_report_ref=report_ref_core,
    )
    fresh = FileSystemCAS(store.root)
    comparison = read_aipw_synthetic_reference_comparison(fresh, comparison_ref)
    assert read_aipw_synthetic_reference_comparison(fresh, comparison_ref) == comparison
    assert comparison.status == "within_tolerance"
    assert comparison.expected_effect == pytest.approx(2.0, abs=1e-12)
    assert comparison.observed_effect == pytest.approx(2.0, abs=1e-8)
    assert comparison.absolute_error <= comparison.tolerance
    assert comparison.method_fqn == "causal.treatment_effects.aipw@1.0.0"
    assert comparison.outcome_unit == "usd"
    assert comparison.method_validity == "not_established"
    assert comparison.publication_authority is False

    method_quality_report = build_foundry_method_report_from_execution_outputs(
        method_outputs=[
            {
                "method_fqn": comparison.method_fqn,
                "method_result_ref": job.method_result_ref,
                "method_evidence_ref": job.method_evidence_ref,
                "causal_report_ref": report_ref_core,
                "method_result": load_core_json_artifact(fresh, job.method_result_ref),
                "method_evidence": load_core_json_artifact(fresh, job.method_evidence_ref),
                "causal_report": load_core_json_artifact(fresh, report_ref_core),
            }
        ],
        canary_kind="local",
    )
    forged_audit = {
        "record_state": "approved",
        "synthetic_measurement_status": "within_tolerance",
        "method_validity": "established",
        "publication_authority": True,
    }
    normalized_without_ref = normalize_foundry_method_report(
        {**method_quality_report, "synthetic_reference_audit": forged_audit}
    )
    untrusted_without_ref = normalized_without_ref["synthetic_reference_audit"]
    assert untrusted_without_ref["record_state"] == "untrusted"
    assert untrusted_without_ref["reason_code"] == "synthetic_reference_comparison_ref_missing"
    assert "synthetic_measurement_status" not in untrusted_without_ref
    assert untrusted_without_ref["publication_authority"] is False

    bound_method_quality_report = normalize_foundry_method_report_with_aipw_reference(
        fresh,
        {
            **method_quality_report,
            "synthetic_reference_audit": forged_audit,
            "synthetic_reference_comparison_ref": {"artifact_id": "sha256:" + "f" * 64},
        },
        comparison_ref=comparison_ref,
    )
    assert bound_method_quality_report["status"] == method_quality_report["status"]
    assert [method["method_id"] for method in bound_method_quality_report["selected_methods"]] == [
        method["method_id"] for method in method_quality_report["selected_methods"]
    ]
    audit_projection = bound_method_quality_report["synthetic_reference_audit"]
    assert audit_projection["record_state"] == "recomputed_synthetic_reference_only"
    assert audit_projection["comparison_ref"] == comparison_ref.model_dump(mode="json")
    assert audit_projection["synthetic_measurement_status"] == "within_tolerance"
    assert audit_projection["observed_effect"] == pytest.approx(2.0, abs=1e-8)
    assert audit_projection["authority_role"] == "candidate_diagnostic"
    assert audit_projection["authoritative_for"] == []
    assert "method_validity" in audit_projection["may_not_use_for"]
    assert audit_projection["method_validity"] == "not_established"
    assert audit_projection["publication_authority"] is False

    wrong_method_binding = deepcopy(method_quality_report)
    wrong_method_binding["selected_methods"][0]["result_refs"]["method_result_ref"] = (
        "sha256:" + "0" * 64
    )
    rejected_method_binding = normalize_foundry_method_report_with_aipw_reference(
        fresh,
        wrong_method_binding,
        comparison_ref=comparison_ref,
    )["synthetic_reference_audit"]
    assert rejected_method_binding["record_state"] == "untrusted"
    assert rejected_method_binding["reason_code"] == "method_quality_aipw_binding_mismatch"
    assert "synthetic_measurement_status" not in rejected_method_binding

    method_quality_ref = persist_foundry_method_report(fresh, bound_method_quality_report)
    persisted_method_quality = load_core_json_artifact(fresh, method_quality_ref)
    quality_manifest = fresh.get_manifest(method_quality_ref)
    comparison_inputs = [
        item for item in quality_manifest.inputs if item.role == "synthetic_reference_comparison"
    ]
    assert len(comparison_inputs) == 1
    assert comparison_inputs[0].artifact_id == comparison_ref.artifact_id
    assert comparison_inputs[0].manifest_profile_sha256 == comparison_ref.manifest_profile_sha256
    fresh_method_quality = read_foundry_method_report_with_aipw_reference(fresh, method_quality_ref)
    assert (
        fresh_method_quality["synthetic_reference_audit"]
        == persisted_method_quality["synthetic_reference_audit"]
    )
    assert fresh_method_quality["synthetic_reference_audit"]["publication_authority"] is False

    unbound_method_quality_ref = fresh.put_json(
        {**persisted_method_quality, "synthetic_reference_audit": forged_audit},
        PutOptions(
            kind=METHOD_QUALITY_REPORT_KIND,
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.foundry.MethodQualityReport", version="1.0"),
            inputs=[],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    unbound_readback = read_foundry_method_report_with_aipw_reference(
        fresh, unbound_method_quality_ref
    )["synthetic_reference_audit"]
    assert unbound_readback["record_state"] == "untrusted"
    assert unbound_readback["reason_code"] == "method_quality_comparison_lineage_mismatch"
    assert unbound_readback["comparison_ref_id"] == str(comparison_ref.artifact_id)
    assert "synthetic_measurement_status" not in unbound_readback

    neutral_json = json.dumps(comparison.model_dump(mode="json"), indent=2)
    assert type(comparison).model_validate(json.loads(neutral_json)) == comparison

    neutral_ref = fresh.put_json(
        json.loads(neutral_json),
        PutOptions(
            kind="foundry.aipw_synthetic_reference_comparison",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.foundry.AIPWSyntheticReferenceComparison", version="1.0"
            ),
            inputs=fresh.get_manifest(comparison_ref).inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    assert read_aipw_synthetic_reference_comparison(fresh, neutral_ref) == comparison
    neutral_method_quality = normalize_foundry_method_report_with_aipw_reference(
        fresh,
        method_quality_report,
        comparison_ref=neutral_ref,
    )
    neutral_audit = neutral_method_quality["synthetic_reference_audit"]
    assert neutral_method_quality["status"] == bound_method_quality_report["status"]
    assert neutral_audit["record_state"] == audit_projection["record_state"]
    assert (
        neutral_audit["synthetic_measurement_status"]
        == audit_projection["synthetic_measurement_status"]
    )
    assert neutral_audit["comparison_ref"] == neutral_ref.model_dump(mode="json")

    evidence_payload = load_core_json_artifact(fresh, job.method_evidence_ref)
    changed_version_evidence_ref = fresh.put_json(
        {
            **evidence_payload,
            "method_fqn": "causal.treatment_effects.aipw@2.0.0",
            "method_version": "2.0.0",
        },
        PutOptions(
            kind="scientist.method_evidence",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.MethodExecutionEvidence", version="0.1.0"),
            inputs=[input_ref_from_artifact_ref(job.method_result_ref, role="method_result")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="aipw_reference_method_fqn_binding_mismatch"):
        build_aipw_synthetic_reference_comparison(
            fresh,
            oracle_ref=oracle_ref,
            method_result_ref=job.method_result_ref,
            method_evidence_ref=changed_version_evidence_ref,
            causal_report_ref=report_ref_core,
        )

    missing_oracle_ref = ArtifactRef.model_validate(
        {
            **oracle_ref.model_dump(mode="python"),
            "artifact_id": "sha256:" + "f" * 64,
        }
    )
    with pytest.raises(ValueError, match="aipw_reference_oracle_unavailable"):
        build_aipw_synthetic_reference_comparison(
            fresh,
            oracle_ref=missing_oracle_ref,
            method_result_ref=job.method_result_ref,
            method_evidence_ref=job.method_evidence_ref,
            causal_report_ref=report_ref_core,
        )

    wrong_unit_oracle_ref = persist_aipw_synthetic_reference_oracle(
        fresh,
        oracle.model_copy(update={"outcome_unit": "eur"}),
    )
    with pytest.raises(ValueError, match="aipw_reference_outcome_unit_mismatch"):
        build_aipw_synthetic_reference_comparison(
            fresh,
            oracle_ref=wrong_unit_oracle_ref,
            method_result_ref=job.method_result_ref,
            method_evidence_ref=job.method_evidence_ref,
            causal_report_ref=report_ref_core,
        )

    def _persist_comparison_with_oracle(oracle_ref: ArtifactRef) -> ArtifactRef:
        payload = {
            **comparison.model_dump(mode="json"),
            "oracle_ref": oracle_ref.model_dump(mode="json"),
        }
        comparison_inputs = [
            input_ref_from_artifact_ref(oracle_ref, role="oracle"),
            *[item for item in fresh.get_manifest(comparison_ref).inputs if item.role != "oracle"],
        ]
        ref = fresh.put_json(
            payload,
            PutOptions(
                kind=AIPW_REFERENCE_COMPARISON_KIND,
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.foundry.AIPWSyntheticReferenceComparison", version="1.0"
                ),
                inputs=comparison_inputs,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        return ArtifactRef.model_validate(ref.model_dump(mode="python"))

    missing_oracle_comparison_ref = _persist_comparison_with_oracle(missing_oracle_ref)
    wrong_unit_comparison_ref = _persist_comparison_with_oracle(wrong_unit_oracle_ref)
    for comparison_ref_with_bad_oracle, reason in (
        (missing_oracle_comparison_ref, "aipw_reference_oracle_unavailable"),
        (wrong_unit_comparison_ref, "aipw_reference_outcome_unit_mismatch"),
    ):
        limited_report = normalize_foundry_method_report_with_aipw_reference(
            fresh,
            method_quality_report,
            comparison_ref=comparison_ref_with_bad_oracle,
        )
        limited_audit = limited_report["synthetic_reference_audit"]
        assert limited_audit["record_state"] == "untrusted"
        assert limited_audit["reason_code"] == reason
        assert limited_audit["comparison_ref"] == comparison_ref_with_bad_oracle.model_dump(
            mode="json"
        )
        assert "synthetic_measurement_status" not in limited_audit
        assert limited_audit["method_validity"] == "not_established"
        assert limited_audit["publication_authority"] is False

        persisted_limited_ref = persist_foundry_method_report(fresh, limited_report)
        read_limited_audit = read_foundry_method_report_with_aipw_reference(
            fresh, persisted_limited_ref
        )["synthetic_reference_audit"]
        assert read_limited_audit == limited_audit

    changed_covariate = np.zeros_like(covariate)
    changed_control = 10.0 + 3.0 * changed_covariate
    changed_treated = changed_control + 1.0 + 2.0 * changed_covariate
    changed_observed = np.where(treatment == 1.0, changed_treated, changed_control)
    assert np.mean(changed_treated - changed_control) == pytest.approx(1.0)
    changed_source = source.model_copy(
        update={
            "outcome": changed_observed,
            "covariates": changed_covariate[:, None],
            "metadata": {**source.metadata, "fixture_revision": "changed-population"},
        }
    )
    changed_source_ref = fresh.put_json(
        changed_source.model_dump(mode="json"),
        PutOptions(
            kind="ir.observational_data",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.HTEObservationalData", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    changed_source_oracle_ref = persist_aipw_synthetic_reference_oracle(
        fresh,
        oracle.model_copy(
            update={
                "source_ref": changed_source_ref,
                "control_potential_outcomes": tuple(float(value) for value in changed_control),
                "treated_potential_outcomes": tuple(float(value) for value in changed_treated),
            }
        ),
    )
    with pytest.raises(ValueError, match="aipw_reference_method_source_mismatch"):
        build_aipw_synthetic_reference_comparison(
            fresh,
            oracle_ref=changed_source_oracle_ref,
            method_result_ref=job.method_result_ref,
            method_evidence_ref=job.method_evidence_ref,
            causal_report_ref=report_ref_core,
        )

    assert store.get_manifest(oracle_ref).kind == AIPW_REFERENCE_ORACLE_KIND
