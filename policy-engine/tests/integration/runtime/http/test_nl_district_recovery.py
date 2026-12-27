"""Keep ordinary two-district NL request retries bound to one durable job."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ArtifactWriteOptions,
    FileSystemCAS,
    SchemaInfo,
    input_ref_from_artifact_ref,
)
from polisyos.core.contracts import DataSnapshot
from polisyos.core.contracts.fabric import DataSnapshotRef
from polisyos.core.security import tenant_scope
from polisyos.runtime.http import dev_identity_middleware
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.security import build_fixture_identity_claims
from polisyos.runtime.http.services.adapters.core_run import (
    load_completed_control_job_core_run_source,
)
from polisyos.runtime.http.services.run_paper_contracts import UnavailableRunPaperCase
from polisyos.runtime.http.services.source_retirement import SourceDeliveryMarker
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.runtime_http import build_runtime_api_env, close_runtime_api_env

_PROJECT_ROOT = Path(__file__).resolve().parents[4]
_LAUNCH = "/api/v1/control/runs/nl"
_REQUEST_KEY = "d35-two-district-recovery-request-0001"


def _persist_two_district_snapshot(*, root: Path, tenant_id: str, cell_id: str) -> DataSnapshotRef:
    """Persist only synthetic observations, leaving the policy choice to the NL run."""
    store = FileSystemCAS(
        root,
        tenant_id=tenant_id,
        cell_id=cell_id,
        ownership_enforced=True,
    )
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        observations_ref = store.put_json(
            {
                "observations": [
                    {
                        "district_id": "north",
                        "period": "2026-Q3",
                        "indicator": "service_wait_days",
                        "value": 12,
                    },
                    {
                        "district_id": "south",
                        "period": "2026-Q3",
                        "indicator": "service_wait_days",
                        "value": 17,
                    },
                ]
            },
            ArtifactWriteOptions(
                kind="tests.d35_district_observations",
                media_type="application/json",
            ),
            return_selected_profile=True,
        )
        snapshot_ref = store.put_json(
            DataSnapshot(data_ref=observations_ref),
            ArtifactWriteOptions(
                kind=DataSnapshot.ARTIFACT_KIND,
                media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                    version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
                ),
                inputs=[input_ref_from_artifact_ref(observations_ref, role="data_ref")],
            ),
            return_selected_profile=True,
        )
    return DataSnapshotRef.model_validate(snapshot_ref.model_dump(mode="json"))


def _ordinary_request(snapshot_ref: DataSnapshotRef) -> dict[str, Any]:
    return {
        "request": (
            "Compare options for the fictional north and south districts using their local "
            "service observations. Explain what is missing and keep the recommendation "
            "candidate-only."
        ),
        "execution_profile": "dev",
        "llm_model": "simulated-qwen",
        "max_iterations": 1,
        "data_source": {"data_snapshot_ref": snapshot_ref.model_dump(mode="json")},
    }


def test_ordinary_nl_recovery_replays_only_exact_persisted_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exact retry after API restart reuses its queued job and rejects changed intent."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "local-simulated-only")
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))

    principal = build_fixture_identity_claims().model_copy(update={"cell_id": "cell-a"})
    monkeypatch.setattr(
        dev_identity_middleware,
        "build_fixture_identity_claims",
        lambda: principal,
    )
    env = build_runtime_api_env(
        tmp_path,
        app_kwargs={"repo_root": _PROJECT_ROOT},
        cell_id=principal.cell_id,
    )
    service = env["app"].state._control_service
    stop_embedded_control_worker(service)
    cas_root = Path(env["cas_root"])
    selected_snapshot = _persist_two_district_snapshot(
        root=cas_root,
        tenant_id=principal.tenant_id,
        cell_id=principal.cell_id,
    )
    payload = _ordinary_request(selected_snapshot)
    headers = {"Idempotency-Key": _REQUEST_KEY}
    first_client = env["client"]

    try:
        with first_client:
            first = first_client.post(_LAUNCH, headers=headers, json=payload)
            assert first.status_code == 200, first.text
            first_launch = first.json()
            assert first_launch["status"] == "accepted"
            attempt_id = first.headers.get("X-Control-Admission-Attempt-ID")
            assert attempt_id
            first_job = service._control_store.get_job(first_launch["job_id"])
            assert first_job is not None and first_job.state == "pending"

        close_runtime_api_env(env)

        reopened_app = create_runtime_api_app(
            cas_root=cas_root,
            core_runs_root=cas_root / "runs",
            enable_security_middlewares=False,
            repo_root=_PROJECT_ROOT,
            allow_fixture_identity=True,
        )
        reopened_env = {"app": reopened_app, "client": None}
        try:
            with TestClient(reopened_app) as reopened_client:
                reopened_env["client"] = reopened_client
                reopened_service = reopened_app.state._control_service
                assert reopened_service._control_store.backend == "sqlite"

                exact_retry = reopened_client.post(_LAUNCH, headers=headers, json=payload)
                assert exact_retry.status_code == 200, exact_retry.text
                retry_launch = exact_retry.json()
                assert (retry_launch["run_id"], retry_launch["job_id"]) == (
                    first_launch["run_id"],
                    first_launch["job_id"],
                )
                assert exact_retry.headers.get("X-Control-Admission-Attempt-ID") == attempt_id

                jobs = reopened_service._control_store.list_jobs_by_run_and_kind(
                    run_id=first_launch["run_id"],
                    kind="natural_language_run",
                    limit=2,
                )
                assert tuple(job.job_id for job in jobs) == (first_launch["job_id"],)
                persisted = reopened_service._control_store.get_job(first_launch["job_id"])
                assert persisted is not None and persisted.state == "pending"

                changed_objective = {
                    **payload,
                    "request": (
                        "For the same fictional north and south districts, prioritize minimizing "
                        "total cost while preserving equitable service access."
                    ),
                }
                conflict = reopened_client.post(
                    _LAUNCH,
                    headers=headers,
                    json=changed_objective,
                )
                assert conflict.status_code == 409, conflict.text
                assert conflict.json()["code"] == "control_pre_admission_idempotency_conflict"
                assert conflict.headers.get("X-Control-Admission-Attempt-ID") == attempt_id

                stale_ref = selected_snapshot.model_copy(
                    update={"manifest_profile_sha256": "sha256:" + "0" * 64}
                )
                stale = reopened_client.post(
                    _LAUNCH,
                    headers={"Idempotency-Key": "d35-two-district-stale-source-0001"},
                    json={
                        **payload,
                        "data_source": {"data_snapshot_ref": stale_ref.model_dump(mode="json")},
                    },
                )
                assert stale.status_code == 422, stale.text
                assert stale.json()["code"] == "nl_data_snapshot_not_admitted"
                assert stale.headers.get("X-Control-Pre-Admission-Outcome") == "not_created"

                job_id = first_launch["job_id"]
                queue = reopened_service._control_store
                assert (
                    dispatch_one_control_job(
                        store=queue,
                        handler=reopened_service._process_control_job,
                        expected_job_id=job_id,
                    )
                    == job_id
                )
                delivered = queue.get_job(job_id)
                assert delivered is not None
                assert delivered.state == "completed", (
                    delivered.error_message,
                    delivered.progress.get("phase"),
                    delivered.progress.get("core_terminal_status"),
                )
                served = reopened_client.get(f"/api/v1/control/jobs/{job_id}")
                assert served.status_code == 200, served.text
                assert served.json()["job_id"] == job_id
                selected_store = FileSystemCAS(cas_root).for_tenant(
                    principal.tenant_id, principal.cell_id
                )
                terminal = load_completed_control_job_core_run_source(
                    store=selected_store,
                    core_runs_root=cas_root / "runs",
                    job=delivered,
                    expected_control_run_id=first_launch["run_id"],
                    tenant_id=principal.tenant_id,
                    cell_id=principal.cell_id,
                )
                assert (
                    terminal.manifest_ref.model_dump(mode="json")
                    == delivered.progress["core_manifest_artifact_ref"]
                )
                registry = terminal.manifest.registry_bundle
                assert registry.manifest_profile_sha256
                registry_view = selected_store.get_manifest(registry)
                assert registry_view.inputs
                assert all(member.manifest_profile_sha256 for member in registry_view.inputs)
                manifest_view = selected_store.get_manifest(terminal.manifest_ref)
                assert manifest_view.inputs == [
                    input_ref_from_artifact_ref(registry, role="registry_bundle")
                ]
                evidence = reopened_client.get(f"/api/v1/runs/{terminal.run_id}/evidence-context")
                assert evidence.status_code == 200, evidence.text
                assert evidence.json()["context"][
                    "data_snapshot_ref"
                ] == selected_snapshot.model_dump(mode="json")
                assert [ref.kind for ref in terminal.manifest.outputs] == [
                    "runtime.quality.n4_candidate_proposal"
                ]
                admit = SourceDeliveryMarker.admit_egress
                read_job = queue.get_job
                changes = []

                def change_attempt_before_egress(marker: SourceDeliveryMarker, stack: Any) -> Any:
                    def reread(job_id_to_read: str) -> Any:
                        row = read_job(job_id_to_read)
                        if row is not None and row.job_id == job_id:
                            changes.append(row.attempt)
                            return replace(row, attempt=row.attempt + 1)
                        return row

                    with monkeypatch.context() as late:
                        late.setattr(queue, "get_job", reread)
                        return admit(marker, stack)

                for surface in ("paper", "case-inspection"):
                    path = f"/api/v1/runs/{terminal.run_id}/{surface}"
                    paper = reopened_client.get(path)
                    assert paper.status_code == 200, paper.text
                    body = paper.json()
                    assert body["run"]["run_id"] == terminal.run_id
                    assert body["case_record"] == UnavailableRunPaperCase().model_dump(mode="json")
                    basis = body["basis_binding"]
                    assert basis["binding_status"] == "not_established"
                    assert basis["predicate_class"] == "not_established"
                    assert basis["may_authorize"] is False
                    assert basis.get("decision_packet_ref") is None
                    assert basis.get("claim_head_ref") is None
                    assert body["case_record"]["may_not_use_for"] == [
                        "case_identity",
                        "design_record",
                        "grounding_state",
                        "admission_state",
                        "promotion_state",
                        "blockers",
                        "limitations",
                        "objections",
                        "abstentions",
                    ]
                    changes.clear()
                    with monkeypatch.context() as late:
                        late.setattr(
                            SourceDeliveryMarker, "admit_egress", change_attempt_before_egress
                        )
                        refused = reopened_client.get(path)
                    assert changes and set(changes) == {delivered.attempt}
                    assert refused.status_code == 409, refused.text
                    assert refused.json()["code"] == "run_paper_proposal_changed"
                    assert "case_record" not in refused.json()
                    assert refused.headers["cache-control"] == "no-store"
                after = reopened_client.post(_LAUNCH, headers=headers, json=payload)
                assert after.status_code == 200, after.text
                assert after.json()["job_id"] == job_id
                assert (
                    dispatch_one_control_job(
                        store=queue,
                        handler=reopened_service._process_control_job,
                    )
                    is None
                )
        finally:
            close_runtime_api_env(reopened_env)
    finally:
        close_runtime_api_env(env)
