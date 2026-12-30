from __future__ import annotations

from copy import deepcopy

# ruff: noqa: S101
import pytest

from polisyos.core import artifacts
from polisyos.runtime.quality.performance_budget import (
    SCHEMA_VERSION,
    build_canary_performance_budget,
    persist_canary_performance_budget,
    validate_canary_performance_budget_payload,
)
from polisyos.runtime.quality.report_registry import RUNTIME_QUALITY_OWNER_PRODUCER_VERSION


def _case_ref(
    store: artifacts.FileSystemCAS,
    *,
    producer_version: str,
) -> artifacts.ArtifactRef:
    return store.put_json(
        {"case_id": "pdc-budget-v2"},
        artifacts.PutOptions(
            kind="runtime.policy_design_case",
            media_type="application/json",
            schema=artifacts.SchemaInfo(
                name="polisyos.runtime.PolicyDesignCase",
                version="1.0",
            ),
            producer=artifacts.ProducerInfo(
                component="polisyos.runtime.quality.policy_design_case",
                version=producer_version,
            ),
        ),
        return_selected_profile=True,
    )


def _payload(owner_case_ref: artifacts.ArtifactRef) -> dict[str, object]:
    return build_canary_performance_budget(
        canary_kind="production",
        job_payload={
            "job_id": "job-budget-v2",
            "run_id": "run-budget-v2",
            "submitted_at": "2026-12-30T12:00:00+00:00",
            "finished_at": "2026-12-30T12:00:01.250+00:00",
        },
        runtime_binding={
            "job_id": "job-budget-v2",
            "run_id": "run-budget-v2",
            "core_run_id": "core-run-budget-v2",
            "attempt": 2,
            "binding_status": "independently_reconciled",
            "owner_case_ref": owner_case_ref.model_dump(mode="json", exclude_none=True),
        },
        now=None,
    )


def test_performance_budget_persists_cold_and_recomputes_timing_summary(tmp_path) -> None:
    store = artifacts.FileSystemCAS(tmp_path / "budget-cas")
    owner_case_ref = _case_ref(
        store,
        producer_version=RUNTIME_QUALITY_OWNER_PRODUCER_VERSION,
    )
    payload = _payload(owner_case_ref)
    ref = persist_canary_performance_budget(store, payload)

    cold_store = artifacts.FileSystemCAS(tmp_path / "budget-cas")
    reopened = artifacts.load_core_json_artifact(cold_store, ref)
    normalized = validate_canary_performance_budget_payload(reopened)

    assert normalized["schema_version"] == SCHEMA_VERSION
    assert normalized["runtime_binding"]["attempt"] == 2
    assert normalized["runtime_binding"]["owner_case_ref"] == owner_case_ref.model_dump(
        mode="json", exclude_none=True
    )
    manifest = cold_store.get_manifest(ref)
    assert manifest.inputs == [
        artifacts.input_ref_from_artifact_ref(
            owner_case_ref,
            role="performance_budget:owner_case",
        )
    ]
    rows = normalized["phase_budgets"]
    total = next(row for row in rows if row["phase"] == "control.job_total")
    assert total["observed_duration_ms"] == pytest.approx(1250)
    assert normalized["budget_summary"]["phase_count"] == len(rows)


def test_performance_budget_rejects_summary_tampering_and_cost_injection(tmp_path) -> None:
    store = artifacts.FileSystemCAS(tmp_path / "budget-cas")
    owner_case_ref = _case_ref(
        store,
        producer_version=RUNTIME_QUALITY_OWNER_PRODUCER_VERSION,
    )
    payload = _payload(owner_case_ref)

    bad_summary = deepcopy(payload)
    bad_summary["budget_summary"]["pass_count"] += 1
    with pytest.raises(ValueError, match="canary_performance_budget_summary_mismatch"):
        persist_canary_performance_budget(store, bad_summary)

    injected_cost = deepcopy(payload)
    injected_cost["actual_cost_usd"] = 0
    with pytest.raises(ValueError, match="canary_performance_budget_payload_shape_invalid"):
        persist_canary_performance_budget(store, injected_cost)


def test_performance_budget_rejects_substituted_owner_profile_and_provenance(tmp_path) -> None:
    store = artifacts.FileSystemCAS(tmp_path / "budget-cas")
    selected_owner_ref = _case_ref(
        store,
        producer_version=RUNTIME_QUALITY_OWNER_PRODUCER_VERSION,
    )
    substituted_owner_ref = _case_ref(store, producer_version="incorrect-producer-version")
    assert substituted_owner_ref.artifact_id == selected_owner_ref.artifact_id
    assert (
        substituted_owner_ref.manifest_profile_sha256 != selected_owner_ref.manifest_profile_sha256
    )

    with pytest.raises(
        ValueError,
        match="canary_performance_budget_owner_case_contract_mismatch",
    ):
        persist_canary_performance_budget(store, _payload(substituted_owner_ref))
