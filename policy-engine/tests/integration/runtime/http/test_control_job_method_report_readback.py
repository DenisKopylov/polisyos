"""Exercise the scoped Foundry method report readback on the public job GET."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any

import pytest

from polisyos.core.artifacts import (
    ArtifactGovernanceInfo,
    ArtifactRef,
    ProducerInfo,
    SchemaInfo,
    input_ref_from_artifact_ref,
    read_core_json_artifact,
)
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec
from polisyos.runtime.http.services.control.artifacts import write_runtime_authority_artifact
from polisyos.runtime.quality.report_registry import runtime_quality_report_owner_contract
from tests._helpers.candidate_cycle_source_profile import (
    build_candidate_cycle_catalog_serving_source,
)
from tests.integration.runtime.http.test_control_job_status_audience import _CanonicalPolicy
from tests.unit.runtime.http.test_runtime_api_authz import _build_secure_client, _claims

if TYPE_CHECKING:
    from pathlib import Path


def _headers(token: str, tenant: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": tenant}


def _create_running_job(
    store: Any,
    *,
    job_id: str,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    actor_subject: str,
    issuer: str,
) -> tuple[str, int]:
    """Create one owner-scoped job and return its active worker fence."""
    profile = "research"
    store.create_job(
        job_id=job_id,
        kind="natural_language_run",
        run_id=run_id,
        pipeline_id=None,
        requested_execution_profile=profile,
        effective_execution_profile=profile,
        policy_flags={},
        capability_manifest_ref=None,
        payload_ref=None,
        submitted_by=actor_subject,
        creation_event_payload={
            "actor_issuer_sha256": "sha256:" + sha256(issuer.encode()).hexdigest(),
            "job_id": job_id,
            "run_id": run_id,
            "job_kind": "natural_language_run",
            "pipeline_id": None,
            "payload_ref": None,
            "submitted_by": actor_subject,
            "requested_execution_profile": profile,
            "effective_execution_profile": profile,
            "policy_flags": {},
            "capability_manifest_ref": None,
            "execution_scope": {
                "schema_version": "polisyos.runtime.control_execution_scope.v1",
                "status": "established",
                "tenant_id": tenant_id,
                "cell_id": cell_id,
                "actor_subject": actor_subject,
                "actor_authenticated": True,
                "actor_roles": ["analyst"],
            },
        },
    )
    worker_id = f"method-report-test:{job_id}"
    leased = store.lease_next_job(worker_id=worker_id, lease_seconds=60)
    assert leased is not None and leased.job_id == job_id
    return worker_id, leased.attempt


def _complete_job_with_report_ref(
    store: Any,
    *,
    job_id: str,
    run_id: str,
    worker_id: str,
    attempt: int,
    report_ref: ArtifactRef,
) -> None:
    """Persist the exact runtime-selected report view on its owning job."""
    store.complete_job(
        job_id=job_id,
        run_id=run_id,
        progress={
            "foundry_method_report_ref": str(report_ref.artifact_id),
            "runtime_quality_artifact_refs": {
                "foundry_method_report_ref": report_ref.model_dump(mode="json")
            },
        },
        expected_lease_owner=worker_id,
        expected_attempt=attempt,
    )


def _write_owned_method_report(
    service: Any,
    *,
    job_id: str,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    comparison_ref: ArtifactRef,
) -> ArtifactRef:
    """Persist a report under its runtime owner envelope for one exact run."""
    from polisyos.foundry.validation.causal_validity import (
        AIPWSyntheticReferenceComparison,
    )
    from polisyos.foundry.validation.method_quality import (
        build_foundry_method_report,
        persist_foundry_method_report,
    )

    store = service._artifact_store
    comparison = AIPWSyntheticReferenceComparison.model_validate(
        read_core_json_artifact(store, comparison_ref).value
    )
    report = build_foundry_method_report(
        selected_methods=[
            {
                "method_id": comparison.method_fqn,
                "result_refs": {
                    "method_result_ref": str(comparison.method_result_ref.artifact_id),
                    "method_evidence_ref": str(comparison.method_evidence_ref.artifact_id),
                    "causal_report_ref": str(comparison.causal_report_ref.artifact_id),
                },
            }
        ],
        canary_kind="research",
    )
    report["synthetic_reference_comparison_ref"] = comparison_ref.model_dump(mode="json")
    base_ref = persist_foundry_method_report(store, report)
    report_payload = read_core_json_artifact(store, base_ref).value
    base_manifest = store.get_manifest(base_ref)
    contract = runtime_quality_report_owner_contract(
        "foundry_method_report", "foundry_method_report_ref"
    )
    assert contract is not None
    options = ArtifactWriteOptions(
        kind=contract.artifact_kind,
        media_type=contract.media_type,
        schema=SchemaInfo(name=contract.schema_name, version=contract.schema_version),
        producer=ProducerInfo(
            component=contract.producer_component,
            version=contract.producer_version,
        ),
        governance=ArtifactGovernanceInfo(classification="runtime_quality_evidence"),
        inputs=list(base_manifest.inputs),
    )
    input_ids = [str(item.artifact_id) for item in options.inputs or []]
    now = datetime.now(UTC).replace(microsecond=0).isoformat()
    result = write_runtime_authority_artifact(
        store,
        service._diagnostic_event_log,
        report_payload,
        options,
        evidence_id="runtime_quality_ref#foundry_method_report_ref",
        evidence_class="authority_bearing",
        authority_role="runtime_blocker",
        provenance_kind="runtime_blocker",
        owner="team-runtime",
        reader_contract="runtime_quality.foundry_method_report.v1",
        reader_contract_version="1.0",
        tenant_id=tenant_id,
        cell_id=cell_id,
        run_id=run_id,
        job_id=job_id,
        trace_id=f"{run_id}:runtime-quality",
        span_id="foundry_method_report:cas_write",
        parent_span_id=None,
        requested_execution_profile="research",
        effective_execution_profile="research",
        phase=contract.phase,
        generated_at=now,
        as_of_time=now,
        same_input_closure={
            "closure_id": f"{run_id}:runtime_quality",
            "status": "not_closed",
            "run_id": run_id,
            "job_id": job_id,
            "tenant_id": tenant_id,
            "cell_id": cell_id,
            "evidence_input_refs": input_ids,
        },
        input_refs=input_ids,
        effective_mode_ref="runtime-mode:research",
        validation_status="blocked",
        blocking_status="blocking",
        governance={
            "classification": "runtime_quality_evidence",
            "authority_boundary": "runtime_control_plane",
            "pii": "redacted_or_absent",
            "retention_policy": "runtime_quality_retention",
            "review_status": "machine_checked",
            "override_policy": "no_silent_override",
            "approval_policy": "scorecard_readiness_required",
        },
        canon_spec=CanonSpec(forbid_floats=False),
    )
    return result.cas_ref


def _persist_valid_aipw_comparison(store: Any) -> tuple[ArtifactRef, ArtifactRef]:
    """Persist a small source-bound AIPW comparison without running an estimator."""
    from polisyos.core.artifacts import ensure_ir_artifact_store
    from polisyos.foundry.validation.causal_validity import (
        AIPWSyntheticReferenceOracle,
        persist_aipw_synthetic_reference_comparison,
        persist_aipw_synthetic_reference_oracle,
    )
    from polisyos.ir.analytics.causal import (
        CausalEffectReport,
        CausalMethod,
        EstimationStatus,
        persist_causal_effect_report,
    )

    method_fqn = "causal.treatment_effects.aipw@1.0.0"
    source_ref = store.put_json(
        {
            "outcome": [10.0, 11.0],
            "treatment": [0.0, 1.0],
            "metadata": {"outcome_unit": "usd"},
        },
        ArtifactWriteOptions(
            kind="ir.observational_data",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.HTEObservationalData", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    oracle_ref = persist_aipw_synthetic_reference_oracle(
        store,
        AIPWSyntheticReferenceOracle(
            oracle_id="http-valid-unit",
            source_ref=source_ref,
            outcome_unit="usd",
            control_potential_outcomes=(10.0, 10.0),
            treated_potential_outcomes=(11.0, 11.0),
            tolerance=0.1,
        ),
    )
    causal_report = CausalEffectReport(
        method=CausalMethod.AIPW,
        status=EstimationStatus.SUCCESS,
        estimand="ATE",
        point_estimate=1.0,
        standard_error=0.1,
        confidence_interval=(0.8, 1.2),
        inference_method="deterministic_fixture",
        sample_size=2,
        n_treated=1,
        n_control=1,
        pre_periods=0,
        post_periods=0,
        metadata={"producer_fqn": method_fqn},
    )
    method_result_ref = store.put_json(
        {"result": {"ate": 1.0}, "report": causal_report.model_dump(mode="json")},
        ArtifactWriteOptions(
            kind="scientist.method_result.causal",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.MethodResult", version="0.1.0"),
            inputs=[input_ref_from_artifact_ref(source_ref, role="source")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    method_evidence_ref = store.put_json(
        {
            "method_fqn": method_fqn,
            "method_result_ref": method_result_ref.model_dump(mode="json"),
        },
        ArtifactWriteOptions(
            kind="scientist.method_evidence",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.MethodExecutionEvidence", version="0.1.0"),
            inputs=[input_ref_from_artifact_ref(method_result_ref, role="method_result")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    causal_report_ref = persist_causal_effect_report(
        ensure_ir_artifact_store(store),
        causal_report,
        inputs=[input_ref_from_artifact_ref(method_result_ref, role="native_method_result")],
        return_selected_profile=True,
    )
    causal_report_ref = ArtifactRef.model_validate(causal_report_ref.model_dump(mode="python"))
    comparison_ref = persist_aipw_synthetic_reference_comparison(
        store,
        oracle_ref=oracle_ref,
        method_result_ref=method_result_ref,
        method_evidence_ref=method_evidence_ref,
        causal_report_ref=causal_report_ref,
    )
    return source_ref, comparison_ref


@pytest.mark.integration
def test_control_job_get_recomputes_run_bound_foundry_method_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET exposes only a current verified candidate audit and degrades stale or bad inputs."""
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.foundry.validation.causal_validity import (
        AIPW_REFERENCE_COMPARISON_KIND,
        AIPWSyntheticReferenceComparison,
        AIPWSyntheticReferenceOracle,
        persist_aipw_synthetic_reference_oracle,
    )

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))

    tenant = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    other_tenant = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    app_inputs = {"cas_root": tmp_path / "cas", "tenant_a": tenant, "tenant_b": other_tenant}
    catalog, _ = build_candidate_cycle_catalog_serving_source(tmp_path)
    client, cell, identities = _build_secure_client(
        app_inputs,
        opa_client=_CanonicalPolicy(),
        claims_by_token={},
        catalog_source_selection=catalog,
        repo_root=tmp_path,
    )
    author = _claims(tenant_id=tenant, cell_id=cell.cell_id, jti="method-report-get-owner")
    identities.put_claim("author", author)

    with client:
        service = client.app.state._control_service
        store = service._artifact_store
        with tenant_scope(None, tenant_id=tenant, cell_id=cell.cell_id):
            source_ref, valid_comparison = _persist_valid_aipw_comparison(store)
            wrong_unit_oracle_ref = persist_aipw_synthetic_reference_oracle(
                store,
                AIPWSyntheticReferenceOracle(
                    oracle_id="http-wrong-unit",
                    source_ref=source_ref,
                    outcome_unit="eur",
                    control_potential_outcomes=(10.0, 10.0),
                    treated_potential_outcomes=(11.0, 11.0),
                    tolerance=0.1,
                ),
            )
            original_comparison = AIPWSyntheticReferenceComparison.model_validate(
                read_core_json_artifact(store, valid_comparison).value
            )

            def comparison_ref(oracle_ref: ArtifactRef) -> ArtifactRef:
                comparison = original_comparison.model_copy(update={"oracle_ref": oracle_ref})
                comparison_inputs = [
                    input_ref_from_artifact_ref(oracle_ref, role="oracle"),
                    input_ref_from_artifact_ref(source_ref, role="synthetic_source"),
                    input_ref_from_artifact_ref(comparison.method_result_ref, role="method_result"),
                    input_ref_from_artifact_ref(
                        comparison.method_evidence_ref, role="method_evidence"
                    ),
                    input_ref_from_artifact_ref(comparison.causal_report_ref, role="causal_report"),
                ]
                ref = store.put_json(
                    comparison.model_dump(mode="json"),
                    ArtifactWriteOptions(
                        kind=AIPW_REFERENCE_COMPARISON_KIND,
                        media_type="application/json",
                        schema=SchemaInfo(
                            name="polisyos.foundry.AIPWSyntheticReferenceComparison",
                            version="1.0",
                        ),
                        inputs=comparison_inputs,
                    ),
                    canon_spec=CanonSpec(forbid_floats=False),
                    return_selected_profile=True,
                )
                return ref

            wrong_unit_comparison = comparison_ref(wrong_unit_oracle_ref)

            def completed_owned_job(*, job_id: str, run_id: str, ref: ArtifactRef) -> None:
                worker_id, attempt = _create_running_job(
                    service._control_store,
                    job_id=job_id,
                    run_id=run_id,
                    tenant_id=tenant,
                    cell_id=cell.cell_id,
                    actor_subject=author.sub,
                    issuer=author.iss,
                )
                report_ref = _write_owned_method_report(
                    service,
                    job_id=job_id,
                    run_id=run_id,
                    tenant_id=tenant,
                    cell_id=cell.cell_id,
                    comparison_ref=ref,
                )
                _complete_job_with_report_ref(
                    service._control_store,
                    job_id=job_id,
                    run_id=run_id,
                    worker_id=worker_id,
                    attempt=attempt,
                    report_ref=report_ref,
                )

            completed_owned_job(
                job_id="job_method_valid",
                run_id="run_method_valid",
                ref=valid_comparison,
            )
            completed_owned_job(
                job_id="job_method_wrong_unit",
                run_id="run_method_wrong_unit",
                ref=wrong_unit_comparison,
            )
            valid_record = service._control_store.get_job("job_method_valid")
            assert valid_record is not None
            valid_report_ref = ArtifactRef.model_validate(
                valid_record.progress["runtime_quality_artifact_refs"]["foundry_method_report_ref"]
            )

            # Even an ambient matching tenant is not job creation evidence.
            unbound = service._current_foundry_method_report_readback_response(
                valid_record, valid_record.to_response(request_id="unbound"), evidence=None
            )
            assert unbound.progress["foundry_method_report_readback"]["reason_code"] == (
                "foundry_method_report_job_scope_not_established"
            )
            conflicting = valid_record.to_response(request_id="conflicting-profile")
            conflicting.progress["foundry_method_report_ref"] = {
                **valid_report_ref.model_dump(mode="json"),
                "manifest_profile_sha256": "sha256:" + "0" * 64,
            }
            mismatch = service._current_foundry_method_report_readback_response(
                valid_record, conflicting, evidence=None
            )
            assert mismatch.progress["foundry_method_report_readback"]["reason_code"] == (
                "foundry_method_report_progress_ref_mismatch"
            )

            foreign_worker, foreign_attempt = _create_running_job(
                service._control_store,
                job_id="job_method_foreign_ref",
                run_id="run_method_foreign_ref",
                tenant_id=tenant,
                cell_id=cell.cell_id,
                actor_subject=author.sub,
                issuer=author.iss,
            )
            _complete_job_with_report_ref(
                service._control_store,
                job_id="job_method_foreign_ref",
                run_id="run_method_foreign_ref",
                worker_id=foreign_worker,
                attempt=foreign_attempt,
                report_ref=valid_report_ref,
            )
            stale_worker, stale_attempt = _create_running_job(
                service._control_store,
                job_id="job_method_stale_progress_ref",
                run_id="run_method_stale_progress_ref",
                tenant_id=tenant,
                cell_id=cell.cell_id,
                actor_subject=author.sub,
                issuer=author.iss,
            )
            service._control_store.complete_job(
                job_id="job_method_stale_progress_ref",
                run_id="run_method_stale_progress_ref",
                progress={
                    "selected_variant_id": "old-variant",
                    "foundry_method_report_ref": str(valid_report_ref.artifact_id),
                    "runtime_quality_refs": {
                        "foundry_method_report_ref": str(valid_report_ref.artifact_id)
                    },
                    "variants": {
                        "old-variant": {
                            "foundry_method_report_ref": str(valid_report_ref.artifact_id)
                        }
                    },
                },
                expected_lease_owner=stale_worker,
                expected_attempt=stale_attempt,
            )

        audit = client.app.state.runtime_container.runtime_access_audit
        before_reads = len(audit.scan_read_only().entries)
        headers = _headers("author", tenant)
        wrong_unit = client.get("/api/v1/control/jobs/job_method_wrong_unit", headers=headers)
        valid = client.get("/api/v1/control/jobs/job_method_valid", headers=headers)
        # Withhold only the test oracle after the intact read, leaving the
        # stored report and all selected lineage intact for the next GET.
        from polisyos.core.artifacts.store import FileSystemCAS

        blob, _ = FileSystemCAS(tmp_path / "cas")._paths(original_comparison.oracle_ref.artifact_id)
        assert blob.resolve().is_relative_to(tmp_path.resolve()) and blob.stat().st_nlink == 1
        withheld = tmp_path / "withheld-oracle"
        blob.rename(withheld)
        try:
            missing_oracle = client.get("/api/v1/control/jobs/job_method_valid", headers=headers)
        finally:
            withheld.rename(blob)
        restored = client.get("/api/v1/control/jobs/job_method_valid", headers=headers)
        assert restored.status_code == 200, restored.text
        assert (
            restored.json()["progress"]["foundry_method_report_readback"]
            == valid.json()["progress"]["foundry_method_report_readback"]
        )
        foreign = client.get("/api/v1/control/jobs/job_method_foreign_ref", headers=headers)
        stale_progress = client.get(
            "/api/v1/control/jobs/job_method_stale_progress_ref", headers=headers
        )

        entries = [
            row
            for row in audit.scan_read_only().entries[before_reads:]
            if row.get("outcome") == "foundry_method_report_rechecked"
        ]

    from polisyos.core.canon import fingerprint

    assert len(entries) == 6
    for event, response in zip(
        entries, (wrong_unit, valid, missing_oracle, restored, foreign, stale_progress), strict=True
    ):
        assert response.status_code == 200, response.text
        projection = response.json()["progress"]["foundry_method_report_readback"]
        assert event["tenant_id"] == tenant and event["resource_id"] == response.json()["job_id"]
        assert event["metadata"] == {
            "record_state": projection["record_state"],
            "report_ref": projection.get("report_ref"),
            "projection_hash": fingerprint(
                projection, prefix=True, canon_spec=CanonSpec(forbid_floats=False)
            ),
            "publication_authority": False,
        }
    assert entries[1]["metadata"]["report_ref"] == valid_report_ref.model_dump(mode="json")
    assert entries[1]["metadata"] == entries[3]["metadata"]
    assert entries[1]["metadata"]["projection_hash"] != entries[2]["metadata"]["projection_hash"]
    assert entries[4]["metadata"]["report_ref"] is None
    assert valid.status_code == 200, valid.text
    assert valid.json()["state"] == "completed"
    valid_projection = valid.json()["progress"]["foundry_method_report_readback"]
    assert valid_projection["record_state"] == "recomputed_synthetic_reference_only"
    assert valid_projection["synthetic_reference_audit"]["synthetic_measurement_status"] == (
        "within_tolerance"
    )
    assert valid_projection["method_validity"] == "not_established"
    assert valid_projection["publication_authority"] is False

    assert wrong_unit.status_code == 200, wrong_unit.text
    wrong_projection = wrong_unit.json()["progress"]["foundry_method_report_readback"]
    assert wrong_projection["record_state"] == "untrusted"
    assert (
        wrong_projection["synthetic_reference_audit"]["reason_code"]
        == "aipw_reference_outcome_unit_mismatch"
    )
    assert wrong_projection["method_validity"] == "not_established"
    assert wrong_projection["publication_authority"] is False

    assert missing_oracle.status_code == 200, missing_oracle.text
    missing_projection = missing_oracle.json()["progress"]["foundry_method_report_readback"]
    assert missing_projection["record_state"] == "untrusted"
    assert (
        missing_projection["synthetic_reference_audit"]["reason_code"]
        == "aipw_reference_oracle_unavailable"
    )
    assert missing_projection["publication_authority"] is False

    assert foreign.status_code == 200, foreign.text
    foreign_projection = foreign.json()["progress"]["foundry_method_report_readback"]
    assert foreign_projection["record_state"] == "untrusted"
    assert foreign_projection["reason_code"] == "foundry_method_report_job_binding_mismatch"
    assert "synthetic_reference_audit" not in foreign_projection

    assert stale_progress.status_code == 200, stale_progress.text
    stale_projection = stale_progress.json()["progress"]["foundry_method_report_readback"]
    assert stale_projection["record_state"] == "untrusted"
    assert stale_projection["reason_code"] == "foundry_method_report_job_binding_missing"
