from __future__ import annotations

# ruff: noqa: S101
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

import polisyos.runtime.quality as runtime_quality
from polisyos.core import artifacts, canon
from polisyos.runtime.http.services.debug import _ScorecardControlJobOwnerSource
from polisyos.runtime.quality.performance_budget import (
    build_canary_performance_budget,
    persist_canary_performance_budget,
)
from polisyos.runtime.quality.policy_benchmarking import (
    POLICY_BENCHMARKING_RECORD_SCHEMA_VERSION,
    PolicyBenchmarkingError,
    best_in_class_benchmarking_record_id,
    validate_policy_benchmarking_record,
    validate_policy_design_best_in_class_benchmarking_records,
)
from polisyos.runtime.quality.report_registry import (
    RUNTIME_QUALITY_OWNER_PRODUCER_VERSION,
    runtime_quality_report_owner_contract,
)
from polisyos.runtime.quality.run_cost_proportionality import (
    RUN_COST_PROPORTIONALITY_LEDGER_ARTIFACT_KIND,
    RUN_COST_PROPORTIONALITY_LEDGER_LEGACY_SCHEMA_VERSION,
    RunCostProportionalityError,
    load_run_cost_proportionality_ledger,
    persist_run_cost_proportionality_ledger,
    persist_run_cost_proportionality_ledger_from_quality_context,
    validate_run_cost_proportionality_ledger,
)
from polisyos.runtime.quality.scorecard import (
    _build_quality_scorecard_impl,
    build_quality_scorecard,
)
from tests._helpers.hds_quality import (
    blocking_codes,
    complete_job_payload,
    complete_quality_evidence,
    normalize_quality_evidence,
    scorecard_for,
    sha,
)


def _metric(
    observed: float,
    target: float,
    *,
    direction: str,
    ref_char: str,
    sample_size: int = 12,
) -> dict[str, object]:
    return {
        "observed_value": observed,
        "target_value": target,
        "direction": direction,
        "sample_size": sample_size,
        "evidence_ref": sha(ref_char),
        "runtime_event_ref": f"event://policy-design-case/benchmarking/{ref_char}",
    }


def _record() -> dict[str, object]:
    return {
        "schema_version": POLICY_BENCHMARKING_RECORD_SCHEMA_VERSION,
        "record_id": "best-in-class-benchmarking-R_wave31",
        "case_id": "pdc-R_wave31",
        "run_id": "R_wave31",
        "job_id": "job-wave31",
        "authority_level": "production",
        "domain": "wartime_msme_support",
        "status": "pass",
        "benchmark_claim_ids": ["rec_1"],
        "run_cost_ledger_refs": [sha("1")],
        "proportionality_evidence_refs": [sha("2")],
        "metrics": {
            "external_audit_pass_rate": _metric(
                0.98,
                0.95,
                direction="higher_is_better",
                ref_char="3",
            ),
            "human_team_benchmark": _metric(
                0.91,
                0.9,
                direction="higher_is_better",
                ref_char="4",
            ),
            "reversal_rate": _metric(
                0.01,
                0.03,
                direction="lower_is_better",
                ref_char="5",
            ),
            "retraction_rate": _metric(
                0.005,
                0.02,
                direction="lower_is_better",
                ref_char="b",
            ),
            "calibration_error": _metric(
                0.025,
                0.04,
                direction="lower_is_better",
                ref_char="6",
            ),
            "claim_substantiation_rate": _metric(
                0.96,
                0.95,
                direction="higher_is_better",
                ref_char="7",
            ),
            "triangulation_coverage": _metric(
                0.94,
                0.9,
                direction="higher_is_better",
                ref_char="8",
            ),
            "operator_time_to_root_cause_seconds": _metric(
                900,
                1200,
                direction="lower_is_better",
                ref_char="9",
            ),
        },
        "evidence_ref": sha("a"),
        "runtime_event_ref": "event://policy-design-case/benchmarking/R_wave31",
    }


def _cost_ledger(source_ref: str, *, run_id: str, job_id: str) -> dict[str, object]:
    def component(cost: float) -> dict[str, object]:
        return {
            "budget_usd": cost + 1.0,
            "actual_cost_usd": cost,
            "evidence_ref": source_ref,
        }

    return {
        "schema_version": RUN_COST_PROPORTIONALITY_LEDGER_LEGACY_SCHEMA_VERSION,
        "ledger_id": f"run-cost-ledger-{run_id}",
        "run_id": run_id,
        "job_id": job_id,
        "authority_level": "production",
        "public_impact": "high",
        "runtime_performance_budget": component(3.0),
        "foundry_cost_model": component(4.0),
        "scientist_budget": component(5.0),
        "doe_search_budget": component(2.5),
        "provider_cost": component(1.5),
        "elapsed_time_budget": {
            "budget_seconds": 3600.0,
            "actual_seconds": 1800.0,
            "evidence_ref": source_ref,
        },
        "human_review_burden": {
            "budget_reviewer_hours": 3.0,
            "actual_reviewer_hours": 1.5,
            "evidence_ref": source_ref,
        },
        "evidence_depth_budget": {
            "authority_level": "production",
            "public_impact": "high",
            "observed_heterogeneity": "moderate",
            "effective_independent_evidence_count": 4,
            "minimum_effective_independent_evidence_count": 4,
            "stopping_rule": "stop after declared evidence saturation",
            "stopping_decision": "stop",
            "stopping_rule_result_ref": source_ref,
        },
        "proportionality_evidence": {
            "status": "proportional",
            "rationale": "Declared budgets match the controlled test input.",
            "evidence_ref": source_ref,
        },
        "budget_change_records": [],
        "evidence_ref": source_ref,
        "runtime_event_ref": f"event://runtime/run-cost/{run_id}",
    }


def test_best_in_class_benchmarking_record_covers_required_metrics_and_cost_refs() -> None:
    validated = validate_policy_benchmarking_record(_record())

    assert validated["schema_version"] == POLICY_BENCHMARKING_RECORD_SCHEMA_VERSION
    assert best_in_class_benchmarking_record_id(validated) == (
        "best-in-class-benchmarking-R_wave31"
    )
    assert set(validated["metrics"]) == {
        "external_audit_pass_rate",
        "human_team_benchmark",
        "reversal_rate",
        "retraction_rate",
        "calibration_error",
        "claim_substantiation_rate",
        "triangulation_coverage",
        "operator_time_to_root_cause_seconds",
    }
    assert validated["run_cost_ledger_refs"] == [sha("1")]
    assert validated["proportionality_evidence_refs"] == [sha("2")]


def test_best_in_class_claim_without_benchmark_evidence_is_blocked() -> None:
    case = {
        "final_major_claims": [
            {
                "claim_id": "rec_1",
                "major": True,
                "text": "This recommendation is best in class for wartime MSME support.",
                "best_in_class": True,
            }
        ]
    }

    result = validate_policy_design_best_in_class_benchmarking_records(case)

    assert result.status == "fail"
    assert {issue.code for issue in result.issues} == {
        "policy_design_best_in_class_benchmarking_record_missing"
    }


def test_best_in_class_benchmarking_record_rejects_missing_required_metric() -> None:
    record = deepcopy(_record())
    metrics = record["metrics"]
    assert isinstance(metrics, dict)
    metrics.pop("triangulation_coverage")

    with pytest.raises(
        PolicyBenchmarkingError,
        match="policy_design_best_in_class_benchmark_metric_missing",
    ):
        validate_policy_benchmarking_record(record)


def test_best_in_class_benchmarking_rejects_combined_reversal_retraction_substitute() -> None:
    record = deepcopy(_record())
    metrics = record["metrics"]
    assert isinstance(metrics, dict)
    metrics["reversal_retraction_rate"] = metrics.pop("reversal_rate")
    metrics.pop("retraction_rate")

    with pytest.raises(
        PolicyBenchmarkingError,
        match="policy_design_best_in_class_benchmark_metric_missing",
    ):
        validate_policy_benchmarking_record(record)


def test_best_in_class_benchmarking_record_rejects_local_cost_refs() -> None:
    record = deepcopy(_record())
    record["run_cost_ledger_refs"] = ["quality_evidence/run_cost.json"]

    with pytest.raises(
        PolicyBenchmarkingError,
        match="policy_design_best_in_class_run_cost_ref_invalid",
    ):
        validate_policy_benchmarking_record(record)


def test_saved_cost_ledger_reopens_without_local_copy_and_blocks_missing_source(tmp_path) -> None:
    store = artifacts.FileSystemCAS(tmp_path / "cas")
    source_ref = store.put_json(
        {"source": "controlled run-cost input"},
        artifacts.PutOptions(
            kind="test.policy_design_run_cost_input",
            media_type="application/json",
            schema=artifacts.SchemaInfo(name="test.run_cost_input", version="1"),
        ),
        return_selected_profile=True,
    )
    source_id = str(source_ref.artifact_id)
    run_id = "R_hds_red_control"
    job_id = "job-hds-red-control"
    ledger = _cost_ledger(source_id, run_id=run_id, job_id=job_id)
    stale_schema_ref = store.put_json(
        ledger,
        artifacts.PutOptions(
            kind=RUN_COST_PROPORTIONALITY_LEDGER_ARTIFACT_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(name="polisyos.runtime.RunCostLedger", version="0"),
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_artifact_schema_invalid",
    ):
        load_run_cost_proportionality_ledger(store, stale_schema_ref)
    source_roles = (
        "ledger",
        "runtime_performance_budget",
        "foundry_cost_model",
        "scientist_budget",
        "doe_search_budget",
        "provider_cost",
        "elapsed_time_budget",
        "human_review_burden",
        "evidence_depth_budget",
        "proportionality_evidence",
    )
    ledger_ref = persist_run_cost_proportionality_ledger(
        store,
        ledger,
        source_refs=dict.fromkeys(source_roles, source_ref),
    )
    assert ledger_ref.manifest_profile_sha256 is not None
    reopened = load_run_cost_proportionality_ledger(
        store, ledger_ref, expected_run_id=run_id, expected_job_id=job_id
    )
    assert reopened["verification_status"] == "historical_unverified"

    assert reopened["ledger_id"] == f"run-cost-ledger-{run_id}"

    record = _record()
    record["run_id"] = run_id
    record["job_id"] = job_id
    record["run_cost_ledger_refs"] = [str(ledger_ref.artifact_id)]
    record["run_cost_ledger_artifact_refs"] = [ledger_ref.model_dump(mode="json")]
    case = {
        "final_major_claims": [{"claim_id": "rec_1", "major": True, "best_in_class": True}],
        "best_in_class_benchmarking_records": [record],
    }
    # The consumer must reopen the ledger after its local mapping copy is gone.
    result = validate_policy_design_best_in_class_benchmarking_records(case, artifact_store=store)
    assert result.status == "fail"
    assert "policy_design_run_cost_historical_unverified" in {issue.code for issue in result.issues}

    def scorecard_codes() -> set[str]:
        evidence = complete_quality_evidence()
        scorecard_case = evidence["policy_design_case"]
        assert isinstance(scorecard_case, dict)
        scorecard_case.pop("run_cost_proportionality_ledgers", None)
        scorecard_case["final_major_claims"] = case["final_major_claims"]
        scorecard_case["best_in_class_benchmarking_records"] = [record]
        normalized = normalize_quality_evidence(evidence, canary_kind="production")
        scorecard = build_quality_scorecard(
            canary_kind="production",
            job_id=job_id,
            run_id=run_id,
            execution_status="completed",
            job_payload=complete_job_payload(),
            run_payload=None,
            provider_preflight={"status": "passed"},
            quality_evidence=normalized,
            artifact_store=store,
        )
        return blocking_codes(scorecard)

    positive_codes = scorecard_codes()
    assert "policy_design_best_in_class_run_cost_selected_ref_missing" not in positive_codes
    assert "policy_design_run_cost_source_unavailable" not in positive_codes

    legacy_record = deepcopy(record)
    legacy_record.pop("run_cost_ledger_artifact_refs")
    legacy_case = {**case, "best_in_class_benchmarking_records": [legacy_record]}
    legacy_result = validate_policy_design_best_in_class_benchmarking_records(
        legacy_case, artifact_store=store
    )
    assert "policy_design_best_in_class_run_cost_selected_ref_missing" in {
        issue.code for issue in legacy_result.issues
    }

    source_blob = store._member_path(source_ref.artifact_id, "blob", None)
    source_blob.unlink()
    unavailable = validate_policy_design_best_in_class_benchmarking_records(
        case, artifact_store=store
    )
    assert "policy_design_run_cost_source_unavailable" in {
        issue.code for issue in unavailable.issues
    }
    assert "policy_design_run_cost_source_unavailable" in scorecard_codes()


def test_wave30_runtime_producer_persists_and_reopens_only_selected_cost_sources(tmp_path) -> None:
    store = artifacts.FileSystemCAS(tmp_path / "runtime-cost-cas")

    def put_source(payload: dict[str, object], role: str) -> artifacts.ArtifactRef:
        if role == "performance_budget":
            return persist_canary_performance_budget(store, payload)
        owner_role = {
            "foundry_method_report": ("foundry_method_report", "foundry_method_report_ref"),
            "provider_ledger": (
                "provider_model_quality_ledger",
                "provider_model_quality_ledger_ref",
            ),
            "human_review": (
                "human_review_calibration",
                "human_review_calibration_report_ref",
            ),
        }.get(role)
        if role == "policy_design_case":
            artifact_kind = "runtime.policy_design_case"
            schema = artifacts.SchemaInfo(name="polisyos.runtime.PolicyDesignCase", version="1.0")
            producer = artifacts.ProducerInfo(
                component="polisyos.runtime.quality.policy_design_case",
                version=RUNTIME_QUALITY_OWNER_PRODUCER_VERSION,
            )
        else:
            assert owner_role is not None
            owner = runtime_quality_report_owner_contract(*owner_role)
            assert owner is not None
            artifact_kind = owner.artifact_kind
            schema = artifacts.SchemaInfo(name=owner.schema_name, version=owner.schema_version)
            producer = artifacts.ProducerInfo(
                component=owner.producer_component,
                version=owner.producer_version,
            )
        return store.put_json(
            payload,
            artifacts.PutOptions(
                kind=artifact_kind,
                media_type="application/json",
                schema=schema,
                producer=producer,
            ),
            return_selected_profile=True,
        )

    case: dict[str, object] = {
        "case_id": "pdc-R_wave30_context",
        "run_id": "R_wave30_context",
        "job_id": "job-wave30-context",
        "authority_level": "production",
        "public_impact": "high",
        "evidence_lines": [
            {"line_id": f"line-{index}", "source_ref": f"source-{index}"} for index in range(4)
        ],
        "scientist_budget_usd": 6,
        "scientist_actual_cost_usd": 5,
        "search_budget_records": [{"actual_cost_usd": 2, "budget_usd": 3}],
        "synthesis_reports": [
            {
                "stopping_rule": "stop after saturation and no recent direction changes",
                "stopping_decision": "stop",
                "information_saturation": {
                    "status": "saturated",
                    "observed_heterogeneity": "moderate",
                    "recent_direction_changes": 0,
                },
            }
        ],
    }
    base_job_payload = {
        "job_id": "job-wave30-context",
        "run_id": "R_wave30_context",
        "state": "completed",
        "submitted_at": "2026-12-30T12:00:00+00:00",
        "started_at": "2026-12-30T12:00:00.200+00:00",
        "finished_at": "2026-12-30T12:00:01.200+00:00",
    }
    case_ref = put_source(case, "policy_design_case")
    performance = build_canary_performance_budget(
        canary_kind="production",
        job_payload=base_job_payload,
        runtime_binding={
            "job_id": "job-wave30-context",
            "run_id": "R_wave30_context",
            "core_run_id": "R_wave30_context",
            "attempt": 2,
            "binding_status": "independently_reconciled",
            "owner_case_ref": case_ref.model_dump(mode="json", exclude_none=True),
        },
    )
    foundry = {
        "budget_usd": 4,
        "selected_methods": [{"actual_cost_usd": 3}],
    }
    provider = {
        "budget_usd": 2,
        "entries": [{"metrics": {"cost_usd_total": 1}}],
        "summary": {"review_count": 0},
        "reviewer_burden": {"reviewer_hours": 0, "budget_reviewer_hours": 1},
    }
    review = {
        "summary": {"review_count": 0},
        "reviewer_burden": {"reviewer_hours": 0, "budget_reviewer_hours": 1},
    }
    selected_sources = {
        "policy_design_case_ref": case_ref,
        "performance_budget_ref": put_source(performance, "performance_budget"),
        "foundry_method_report_ref": put_source(foundry, "foundry_method_report"),
        "provider_model_quality_ledger_ref": put_source(provider, "provider_ledger"),
        "human_review_calibration_report_ref": put_source(review, "human_review"),
    }
    runtime_refs = {key: str(ref.artifact_id) for key, ref in selected_sources.items()}
    runtime_artifact_refs = {
        key: ref.model_dump(mode="json") for key, ref in selected_sources.items()
    }
    job_payload = {
        "job_id": "job-wave30-context",
        "run_id": "R_wave30_context",
        "state": "completed",
        "submitted_at": base_job_payload["submitted_at"],
        "started_at": base_job_payload["started_at"],
        "finished_at": base_job_payload["finished_at"],
        "runtime_event_ref": "event://runtime/R_wave30_context/closed",
        "progress": {
            "details": {
                "runtime_quality_refs": runtime_refs,
                "runtime_quality_artifact_refs": runtime_artifact_refs,
                "canary_performance_budget": performance,
            }
        },
    }
    quality_evidence = {
        "policy_design_case": case,
        "foundry_method_report": foundry,
        "provider_model_quality_ledger": provider,
        "human_review_calibration": review,
    }

    owner_source = _ScorecardControlJobOwnerSource(
        job_id="job-wave30-context",
        run_id="R_wave30_context",
        tenant_id="tenant-wave30",
        cell_id="cell-wave30",
        requested_execution_profile="production",
        effective_execution_profile="production",
        attempt=2,
        lease_owner="worker-wave30",
        completion_event_id=17,
        completion_event_payload_sha256="a" * 64,
        completion_outbox_event_id="outbox-event-17",
        core_run_id="R_wave30_context",
    )
    scorecard = _build_quality_scorecard_impl(
        canary_kind="production",
        job_id="job-wave30-context",
        run_id="R_wave30_context",
        execution_status="completed",
        job_payload=job_payload,
        run_payload=None,
        provider_preflight={"status": "passed"},
        quality_evidence=quality_evidence,
        artifact_store=store,
        _verified_owner_source=owner_source,
    )

    persisted_gate = next(
        (
            gate
            for gate in scorecard["quality_gates"]
            if gate["code"] == "policy_design_run_cost_ledger_persisted"
        ),
        None,
    )
    assert persisted_gate is not None, "; ".join(
        f"{gate.get('code')}={gate.get('status')}: {gate.get('message')}"
        for gate in scorecard["quality_gates"]
    )
    assert persisted_gate["status"] == "warn"
    ledger_ref = artifacts.ArtifactRef.model_validate(
        scorecard["run_cost_proportionality_ledger_artifact_ref"]
    )
    cold_store = artifacts.FileSystemCAS(tmp_path / "runtime-cost-cas")
    recomputed_only = load_run_cost_proportionality_ledger(
        cold_store,
        ledger_ref,
        expected_run_id="R_wave30_context",
        expected_job_id="job-wave30-context",
    )
    assert recomputed_only["verification_status"] == "source_recomputed_owner_unverified"
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_terminal_attempt_source_missing",
    ):
        load_run_cost_proportionality_ledger(
            cold_store,
            ledger_ref,
            expected_run_id="R_wave30_context",
            expected_job_id="job-wave30-context",
            require_verified=True,
        )
    ledger = load_run_cost_proportionality_ledger(
        cold_store,
        ledger_ref,
        expected_run_id="R_wave30_context",
        expected_job_id="job-wave30-context",
        verified_owner_source=owner_source,
        require_verified=True,
    )
    run_cost_schema = json.loads(
        (
            Path(__file__).resolve().parents[4]
            / "schemas/runtime_quality/policy_design_run_cost_proportionality_ledger_v2.schema.json"
        ).read_text(encoding="utf-8")
    )
    Draft202012Validator(run_cost_schema).validate(ledger)
    assert ledger["runtime_performance_budget"]["actual_cost_usd"] is None
    assert ledger["runtime_performance_budget"]["actual_cost_status"] == "not_established"
    assert ledger["provider_cost"]["actual_cost_usd"] == pytest.approx(1)
    assert ledger["provider_cost"]["budget_usd"] == pytest.approx(2)
    assert ledger["elapsed_time_budget"]["actual_seconds"] == pytest.approx(1.2)
    assert ledger["elapsed_time_budget"]["actual_seconds_status"] == "independently_reconciled"
    assert ledger["total_actual_cost_usd"] is None
    assert ledger["total_budget_usd"] is None
    assert ledger["cost_measurement_status"] == "partial"
    for total_field in ("total_actual_cost_usd", "total_budget_usd"):
        for invalid_total in (False, True, 0, "0", float("nan"), float("inf")):
            tampered_total = deepcopy(ledger)
            tampered_total[total_field] = invalid_total
            with pytest.raises(
                RunCostProportionalityError,
                match="policy_design_run_cost_source_recomputation_mismatch",
            ):
                validate_run_cost_proportionality_ledger(tampered_total)
    assert scorecard["evidence_refs"]["run_cost_proportionality_ledger"] == str(
        ledger_ref.artifact_id
    )

    benchmark = _record()
    benchmark["run_id"] = "R_wave30_context"
    benchmark["job_id"] = "job-wave30-context"
    benchmark["run_cost_ledger_refs"] = [str(ledger_ref.artifact_id)]
    benchmark["run_cost_ledger_artifact_refs"] = [ledger_ref.model_dump(mode="json")]
    case_for_consumer = {
        "final_major_claims": [{"claim_id": "rec_1", "major": True, "best_in_class": True}],
        "best_in_class_benchmarking_records": [benchmark],
    }
    result = validate_policy_design_best_in_class_benchmarking_records(
        case_for_consumer,
        artifact_store=cold_store,
        verified_owner_source=owner_source,
    )
    assert "policy_design_run_cost_total_not_established" in {issue.code for issue in result.issues}

    source_refs = {
        "ledger": selected_sources["policy_design_case_ref"],
        "runtime_performance_budget": selected_sources["performance_budget_ref"],
        "foundry_cost_model": selected_sources["foundry_method_report_ref"],
        "scientist_budget": selected_sources["policy_design_case_ref"],
        "doe_search_budget": selected_sources["policy_design_case_ref"],
        "provider_cost": selected_sources["provider_model_quality_ledger_ref"],
        "elapsed_time_budget": selected_sources["performance_budget_ref"],
        "human_review_burden": selected_sources["human_review_calibration_report_ref"],
        "evidence_depth_budget": selected_sources["policy_design_case_ref"],
    }

    wrong_attempt_performance = build_canary_performance_budget(
        canary_kind="production",
        job_payload=base_job_payload,
        runtime_binding={
            "job_id": "job-wave30-context",
            "run_id": "R_wave30_context",
            "core_run_id": "R_wave30_context",
            "attempt": 3,
            "binding_status": "independently_reconciled",
            "owner_case_ref": case_ref.model_dump(mode="json", exclude_none=True),
        },
    )
    wrong_attempt_performance_ref = persist_canary_performance_budget(
        cold_store, wrong_attempt_performance
    )
    wrong_attempt_ledger = deepcopy(ledger)
    wrong_attempt_ledger["runtime_performance_budget"]["evidence_ref"] = str(
        wrong_attempt_performance_ref.artifact_id
    )
    wrong_attempt_ledger["elapsed_time_budget"]["evidence_ref"] = str(
        wrong_attempt_performance_ref.artifact_id
    )
    wrong_attempt_sources = {
        **source_refs,
        "runtime_performance_budget": wrong_attempt_performance_ref,
        "elapsed_time_budget": wrong_attempt_performance_ref,
    }
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_performance_source_binding_mismatch",
    ):
        persist_run_cost_proportionality_ledger(
            cold_store,
            wrong_attempt_ledger,
            source_refs=wrong_attempt_sources,
        )

    case_dependency_ref = cold_store.put_json(
        {"dependency": "same case content, alternate selected manifest"},
        artifacts.PutOptions(
            kind="test.policy_design_case_dependency",
            media_type="application/json",
            schema=artifacts.SchemaInfo(name="test.PolicyDesignCaseDependency", version="1"),
        ),
        return_selected_profile=True,
    )
    substituted_case_ref = cold_store.put_json(
        case,
        artifacts.PutOptions(
            kind="runtime.policy_design_case",
            media_type="application/json",
            schema=artifacts.SchemaInfo(name="polisyos.runtime.PolicyDesignCase", version="1.0"),
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.quality.policy_design_case",
                version=RUNTIME_QUALITY_OWNER_PRODUCER_VERSION,
            ),
            inputs=[
                artifacts.input_ref_from_artifact_ref(
                    case_dependency_ref,
                    role="policy_design_case:dependency",
                )
            ],
        ),
        return_selected_profile=True,
    )
    assert substituted_case_ref.artifact_id == case_ref.artifact_id
    assert substituted_case_ref.manifest_profile_sha256 != case_ref.manifest_profile_sha256
    substituted_performance = build_canary_performance_budget(
        canary_kind="production",
        job_payload=base_job_payload,
        runtime_binding={
            "job_id": "job-wave30-context",
            "run_id": "R_wave30_context",
            "core_run_id": "R_wave30_context",
            "attempt": 2,
            "binding_status": "independently_reconciled",
            "owner_case_ref": substituted_case_ref.model_dump(
                mode="json",
                exclude_none=True,
            ),
        },
    )
    substituted_performance_ref = persist_canary_performance_budget(
        cold_store,
        substituted_performance,
    )
    substituted_profile_ledger = deepcopy(ledger)
    substituted_profile_ledger["runtime_performance_budget"]["evidence_ref"] = str(
        substituted_performance_ref.artifact_id
    )
    substituted_profile_ledger["elapsed_time_budget"]["evidence_ref"] = str(
        substituted_performance_ref.artifact_id
    )
    substituted_profile_sources = {
        **source_refs,
        "runtime_performance_budget": substituted_performance_ref,
        "elapsed_time_budget": substituted_performance_ref,
    }
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_performance_source_binding_mismatch",
    ):
        persist_run_cost_proportionality_ledger(
            cold_store,
            substituted_profile_ledger,
            source_refs=substituted_profile_sources,
        )

    foreign_case = {
        **case,
        "job_id": "job-other-owner",
        "run_id": "R_other_owner",
        "tenant_id": "tenant-other-owner",
    }
    foreign_case_ref = put_source(foreign_case, "policy_design_case")
    foreign_performance = build_canary_performance_budget(
        canary_kind="production",
        job_payload=base_job_payload,
        runtime_binding={
            "job_id": "job-wave30-context",
            "run_id": "R_wave30_context",
            "core_run_id": "R_wave30_context",
            "attempt": 2,
            "binding_status": "independently_reconciled",
            "owner_case_ref": foreign_case_ref.model_dump(
                mode="json",
                exclude_none=True,
            ),
        },
    )
    foreign_performance_ref = persist_canary_performance_budget(
        cold_store,
        foreign_performance,
    )
    foreign_job_payload = deepcopy(job_payload)
    foreign_details = foreign_job_payload["progress"]["details"]
    foreign_runtime_refs = foreign_details["runtime_quality_refs"]
    foreign_artifact_refs = foreign_details["runtime_quality_artifact_refs"]
    foreign_runtime_refs["policy_design_case_ref"] = str(foreign_case_ref.artifact_id)
    foreign_runtime_refs["performance_budget_ref"] = str(foreign_performance_ref.artifact_id)
    foreign_artifact_refs["policy_design_case_ref"] = foreign_case_ref.model_dump(
        mode="json",
        exclude_none=True,
    )
    foreign_artifact_refs["performance_budget_ref"] = foreign_performance_ref.model_dump(
        mode="json",
        exclude_none=True,
    )
    foreign_details["canary_performance_budget"] = foreign_performance
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_case_owner_scope_mismatch",
    ):
        persist_run_cost_proportionality_ledger_from_quality_context(
            cold_store,
            quality_evidence={**quality_evidence, "policy_design_case": foreign_case},
            selected_refs={
                **selected_sources,
                "policy_design_case_ref": foreign_case_ref,
                "performance_budget_ref": foreign_performance_ref,
            },
            runtime_event_ref="event://runtime/R_wave30_context/closed",
            job_payload=foreign_job_payload,
            canary_kind="production",
            verified_owner_source=owner_source,
        )

    wrong_role_ledger = deepcopy(ledger)
    wrong_role_ledger.pop("verification_status", None)
    wrong_role_ledger["human_review_burden"]["evidence_ref"] = str(
        selected_sources["provider_model_quality_ledger_ref"].artifact_id
    )
    wrong_role_sources = {
        **source_refs,
        "human_review_burden": selected_sources["provider_model_quality_ledger_ref"],
    }
    wrong_role_ref = cold_store.put_json(
        wrong_role_ledger,
        artifacts.PutOptions(
            kind=RUN_COST_PROPORTIONALITY_LEDGER_ARTIFACT_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name="polisyos.runtime.PolicyDesignRunCostProportionalityLedger",
                version="2.0",
            ),
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.quality.run_cost_proportionality",
                version="2.0",
            ),
            inputs=[
                artifacts.input_ref_from_artifact_ref(ref, role=f"run_cost:{role}")
                for role, ref in wrong_role_sources.items()
            ],
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    wrong_role_benchmark = deepcopy(benchmark)
    wrong_role_benchmark["run_cost_ledger_refs"] = [str(wrong_role_ref.artifact_id)]
    wrong_role_benchmark["run_cost_ledger_artifact_refs"] = [wrong_role_ref.model_dump(mode="json")]
    wrong_role_result = validate_policy_design_best_in_class_benchmarking_records(
        {
            "final_major_claims": [{"claim_id": "rec_1", "major": True, "best_in_class": True}],
            "best_in_class_benchmarking_records": [wrong_role_benchmark],
        },
        artifact_store=cold_store,
        verified_owner_source=owner_source,
    )
    assert "policy_design_run_cost_source_contract_mismatch" in {
        issue.code for issue in wrong_role_result.issues
    }

    wrong_authority = deepcopy(ledger)
    wrong_authority["authority_level"] = "research"
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_effective_authority_mismatch",
    ):
        validate_run_cost_proportionality_ledger(wrong_authority)

    nonterminal_binding = deepcopy(ledger)
    nonterminal_binding["runtime_attempt_binding"]["terminal_state"] = "running"
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_terminal_attempt_not_completed",
    ):
        validate_run_cost_proportionality_ledger(nonterminal_binding)

    altered_measurement = deepcopy(ledger)
    altered_measurement["runtime_performance_budget"]["actual_cost_usd"] = 40
    altered_measurement["runtime_performance_budget"]["actual_cost_status"] = "recomputed"
    altered_measurement["total_actual_cost_usd"] = 51
    altered_measurement["total_actual_cost_status"] = "recomputed"
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_source_recomputation_mismatch",
    ):
        persist_run_cost_proportionality_ledger(
            cold_store,
            altered_measurement,
            source_refs=source_refs,
        )

    tampered_payload = deepcopy(ledger)
    tampered_payload.pop("verification_status", None)
    tampered_payload["runtime_performance_budget"]["actual_cost_usd"] = 40
    tampered_payload["runtime_performance_budget"]["actual_cost_status"] = "recomputed"
    tampered_payload["total_actual_cost_usd"] = 51
    tampered_payload["total_actual_cost_status"] = "recomputed"
    tampered_ref = cold_store.put_json(
        tampered_payload,
        artifacts.PutOptions(
            kind=RUN_COST_PROPORTIONALITY_LEDGER_ARTIFACT_KIND,
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name="polisyos.runtime.PolicyDesignRunCostProportionalityLedger",
                version="2.0",
            ),
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.quality.run_cost_proportionality",
                version="2.0",
            ),
            inputs=[
                artifacts.input_ref_from_artifact_ref(ref, role=f"run_cost:{role}")
                for role, ref in source_refs.items()
            ],
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    tampered_benchmark = deepcopy(benchmark)
    tampered_benchmark["run_cost_ledger_refs"] = [str(tampered_ref.artifact_id)]
    tampered_benchmark["run_cost_ledger_artifact_refs"] = [tampered_ref.model_dump(mode="json")]
    tampered_result = validate_policy_design_best_in_class_benchmarking_records(
        {
            "final_major_claims": [{"claim_id": "rec_1", "major": True, "best_in_class": True}],
            "best_in_class_benchmarking_records": [tampered_benchmark],
        },
        artifact_store=cold_store,
        verified_owner_source=owner_source,
    )
    assert "policy_design_run_cost_source_recomputation_mismatch" in {
        issue.code for issue in tampered_result.issues
    }

    foreign_provider = cold_store.put_json(
        {"budget_usd": 2, "entries": [{"metrics": {"cost_usd_total": 99}}]},
        artifacts.PutOptions(
            kind="test.runtime_cost_source.foreign_provider",
            media_type="application/json",
            schema=artifacts.SchemaInfo(name="test.foreign_provider", version="1"),
        ),
        return_selected_profile=True,
    )
    foreign_measurement = deepcopy(ledger)
    foreign_measurement["provider_cost"]["evidence_ref"] = str(foreign_provider.artifact_id)
    foreign_refs = {**source_refs, "provider_cost": foreign_provider}
    with pytest.raises(
        RunCostProportionalityError,
        match="policy_design_run_cost_source_contract_mismatch",
    ):
        persist_run_cost_proportionality_ledger(
            cold_store,
            foreign_measurement,
            source_refs=foreign_refs,
        )

    mismatched_attempt = replace(owner_source, attempt=owner_source.attempt + 1)
    wrong_attempt_result = validate_policy_design_best_in_class_benchmarking_records(
        case_for_consumer,
        artifact_store=artifacts.FileSystemCAS(tmp_path / "runtime-cost-cas"),
        verified_owner_source=mismatched_attempt,
    )
    assert "policy_design_run_cost_terminal_attempt_binding_mismatch" in {
        issue.code for issue in wrong_attempt_result.issues
    }

    source_blob = cold_store._member_path(
        selected_sources["provider_model_quality_ledger_ref"].artifact_id, "blob", None
    )
    source_blob.unlink()
    unavailable = validate_policy_design_best_in_class_benchmarking_records(
        case_for_consumer,
        artifact_store=artifacts.FileSystemCAS(tmp_path / "runtime-cost-cas"),
    )
    assert "policy_design_run_cost_source_unavailable" in {
        issue.code for issue in unavailable.issues
    }


def test_best_in_class_benchmarking_scorecard_blocks_unfalsifiable_claim() -> None:
    evidence = complete_quality_evidence()
    case = evidence["policy_design_case"]
    assert isinstance(case, dict)
    case["final_major_claims"] = [
        {
            "claim_id": "rec_1",
            "major": True,
            "text": "PolicyOS output is best-in-class for wartime MSME support.",
            "best_in_class": True,
        }
    ]

    scorecard = scorecard_for(quality_evidence=evidence)

    assert "policy_design_best_in_class_benchmarking_record_missing" in blocking_codes(scorecard)


def test_best_in_class_benchmarking_record_is_public_runtime_quality_api() -> None:
    assert (
        runtime_quality.POLICY_BENCHMARKING_RECORD_SCHEMA_VERSION
        == POLICY_BENCHMARKING_RECORD_SCHEMA_VERSION
    )
    assert runtime_quality.validate_policy_benchmarking_record is (
        validate_policy_benchmarking_record
    )


def test_best_in_class_benchmarking_contract_has_schema_and_reference_docs() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    schema_path = (
        repo_root
        / "schemas/runtime_quality/policy_design_best_in_class_benchmarking_v1.schema.json"
    )
    docs_path = repo_root / "docs/reference/runtime/best-in-class-benchmarking.md"

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    current = validate_policy_benchmarking_record(_record())
    validator.validate(current)
    selected = deepcopy(_record())
    selected["run_cost_ledger_artifact_refs"] = [
        artifacts.ArtifactRef(
            artifact_id=artifacts.ArtifactID(sha("1")),
            kind=RUN_COST_PROPORTIONALITY_LEDGER_ARTIFACT_KIND,
            media_type="application/json",
            manifest_profile_sha256=sha("f"),
        ).model_dump(mode="json")
    ]
    selected_current = validate_policy_benchmarking_record(selected)
    validator.validate(selected_current)
    stale = {
        **selected_current,
        "schema_version": f"{POLICY_BENCHMARKING_RECORD_SCHEMA_VERSION}.old",
    }
    assert not validator.is_valid(stale)
    assert docs_path.exists()
    assert POLICY_BENCHMARKING_RECORD_SCHEMA_VERSION in docs_path.read_text(encoding="utf-8")
