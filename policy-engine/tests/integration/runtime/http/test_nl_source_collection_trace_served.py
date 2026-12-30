"""Verify the actual served source boundary and its fail-closed reader behavior."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, read_core_json_artifact
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.data_plane.modes import run_batch_incremental
from polisyos.fabric.ingestion.ingestion_providers import resolve_ingestion_dependencies
from polisyos.fabric.storage.tenant_cas import TenantSidecarScope
from polisyos.ir.connectors import VersionStrategy
from polisyos.runtime.http.services.adapters.core_run import (
    load_completed_control_job_core_run_source,
)
from polisyos.scientist.evidence.source_quality import build_source_quality_report
from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
from tests._helpers.control_worker import dispatch_one_control_job, stop_embedded_control_worker
from tests._helpers.controlled_candidate_profile import (
    ControlledCandidateGateway,
    _controlled_procurement_recording,
    _current_compiler_problem,
    synthetic_controlled_candidate_provider_profile,
)
from tests._helpers.generic_n4_served_replay import _RECORDING_ID, REPO_ROOT
from tests._helpers.local_nl_fixture import assert_local_nl_fixture_run, install_local_nl_fixture
from tests._helpers.runtime_http import (
    _DeterministicSpanSupportClient,
    build_runtime_api_env,
    close_runtime_api_env,
)
from tests._helpers.source_progress import finite_source_reader
from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract


@pytest.mark.integration
def test_served_snapshot_reopens_collection_without_implying_new_retrieval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep a real collection unclaimed when the served N4 context has no trace."""
    for name, value in {
        "POLISYOS_EXECUTION_PROFILE": "dev",
        "POLISYOS_CONTROL_WORKER_BACKEND": "external",
        "POLISYOS_CONTROL_STATE_STORE_BACKEND": "sqlite",
        "POLISYOS_CONTROL_SQLITE_PATH": str(tmp_path / "control.sqlite3"),
        "POLISYOS_CACHE_HOME": str(tmp_path / "cache"),
        "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "0",
        "POLISYOS_LLM_CACHE_TTL_S": "0",
        "POLISYOS_LLM_PROMPT_SANITIZER": "false",
    }.items():
        monkeypatch.setenv(name, value)

    recording = next(
        row
        for row in n4_contract._load_recordings(REPO_ROOT)
        if row.get("design_problem_id") == _RECORDING_ID
    )
    problem = _current_compiler_problem(recording, literal_constraint=True)
    question = problem.nl_provenance.raw_request
    model_id = str(recording["model_id"])
    controlled_recording = _controlled_procurement_recording(
        recording,
        outcome_variable=problem.outcome_of_interest.target_variable,
        new_scope_review=True,
    )
    provider_profile = synthetic_controlled_candidate_provider_profile(
        recording,
        controlled_recording,
        problem=problem,
        evidence_root=tmp_path / "synthetic-provider",
    )

    env: dict[str, object] | None = None
    with ControlledCandidateGateway() as gateway:
        for name, value in gateway.environment().items():
            monkeypatch.setenv(name, value)
        env = build_runtime_api_env(
            tmp_path,
            include_test_client=True,
            app_kwargs={"catalog_source_selection": build_isolated_candidate_catalog(tmp_path)},
        )
        try:
            client = env["client"]
            app = env["app"]
            cas_root = env["cas_root"]
            tenant_id = str(env["tenant_a"])
            cell_id = str(env["cell_a"])
            assert client is not None and app is not None
            assert isinstance(cas_root, Path)
            service = app.state._control_service
            stop_embedded_control_worker(service)

            runtime_store = FileSystemCAS(cas_root).for_tenant(tenant_id, cell_id)
            source_rows = [
                {"event_id": "meter-1", "source_version": "v1", "value": 38},
                {"event_id": "meter-2", "source_version": "v2", "value": 39},
            ]
            source_reader = finite_source_reader(
                tmp_path / "source-owner",
                connector_id="rest.json",
                dataset_id="events",
                schema_id="fixture.source_collection.events",
                snapshots=[("census-v1", source_rows)],
                event_fields=("event_id",),
                version_fields=("source_version",),
                version_strategy=VersionStrategy.ETAG,
            )
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                ingestion = run_batch_incremental(
                    connector_manifest={
                        "datasets": [{"connector_id": "rest.json", "dataset_id": "events"}]
                    },
                    source="https://municipal-statistics.example/2025-meter-census.csv",
                    license_name="synthetic census",
                    cas_root=cas_root,
                    sidecar_scope=TenantSidecarScope.from_current_context(cas_root),
                    ingestion_dependencies=resolve_ingestion_dependencies(
                        store_factory=lambda _root: runtime_store,
                        source_progress_readers=(source_reader,),
                    ),
                    connection_config={"url": source_reader.fixture_path.as_uri()},
                )
                assert ingestion.status == "completed", ingestion.warnings
                assert ingestion.data_snapshot_ref is not None
                snapshot_ref = ArtifactRef.model_validate(
                    ingestion.data_snapshot_ref.model_dump(mode="python")
                )
                assert snapshot_ref.manifest_profile_sha256 is not None
                from polisyos.core.contracts.fabric import DataSnapshot

                snapshot = DataSnapshot.model_validate(
                    read_core_json_artifact(runtime_store, snapshot_ref).value
                )
                collection_ref = ArtifactRef.model_validate(
                    snapshot.data_ref.model_dump(mode="python")
                )
                assert collection_ref.kind == "fabric.source_collection"
                assert collection_ref.manifest_profile_sha256 is not None
                assert runtime_store.verify(collection_ref).ok is True
                assert runtime_store.get_manifest(snapshot_ref).tenant_context is None
                assert runtime_store.get_manifest(collection_ref).tenant_context is None
                assert runtime_store.has_scoped_read_owner(tenant_id=tenant_id, cell_id=cell_id)
                from polisyos.runtime.quality.data_snapshot_lineage import (
                    selected_snapshot_source_collection,
                )

                assert (
                    selected_snapshot_source_collection(
                        runtime_store, snapshot_ref, tenant_id=tenant_id, cell_id=cell_id
                    )
                    == collection_ref
                )
                assert (
                    selected_snapshot_source_collection(
                        runtime_store, snapshot_ref, tenant_id=tenant_id, cell_id="other-cell"
                    )
                    is None
                )

            gateway.set_fixture(
                controlled_recording,
                problem=problem,
                provider_profile=provider_profile,
            )
            profile_id = install_local_nl_fixture(
                service,
                gateway,
                tmp_path,
                model_id=model_id,
                questions=(question,),
                include_consolidation=True,
            )
            from polisyos.runtime.http.services.control import generation_cycle

            build_problem = generation_cycle.build_design_problem_from_nl_request

            async def compile_with_local_span_support(**kwargs: Any) -> Any:
                kwargs["span_support_client"] = _DeterministicSpanSupportClient()
                compiled = await build_problem(**kwargs)
                gateway.admit_compiled_problem(compiled)
                return compiled

            monkeypatch.setattr(
                generation_cycle,
                "build_design_problem_from_nl_request",
                compile_with_local_span_support,
            )
            accepted = client.post(
                "/api/v1/control/runs/nl",
                headers={"Idempotency-Key": uuid.uuid4().hex},
                json={
                    "request": question,
                    "llm_profile_ids": [profile_id],
                    "llm_model": model_id,
                    "max_iterations": 1,
                    "data_source": {"data_snapshot_ref": snapshot_ref.model_dump(mode="json")},
                },
            )
            assert accepted.status_code == 200, accepted.text
            job_id = str(accepted.json()["job_id"])
            assert (
                dispatch_one_control_job(
                    store=service._control_store,
                    handler=service._process_control_job,
                    expected_job_id=job_id,
                )
                == job_id
            )
            job = service._control_store.get_job(job_id)
            assert job is not None
            if job.state != "completed":
                terminal_errors: object = None
                raw_manifest_ref = job.progress.get("core_manifest_artifact_ref")
                if isinstance(raw_manifest_ref, dict):
                    try:
                        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                            terminal_manifest = read_core_json_artifact(
                                runtime_store,
                                ArtifactRef.model_validate(raw_manifest_ref),
                            ).value
                        terminal_errors = terminal_manifest.get("errors")
                    except (OSError, RuntimeError, TypeError, ValueError) as exc:
                        terminal_errors = (
                            f"terminal manifest read failed: {type(exc).__name__}: {exc}"
                        )
                pytest.fail(
                    "served N4 data_snapshot_ref launch failed: "
                    f"phase={job.progress.get('phase')!r}, "
                    f"terminal_status={job.progress.get('core_terminal_status')!r}, "
                    f"job_error={job.error_message!r}, errors={terminal_errors!r}"
                )
            assert job.run_id is not None
            assert job.progress.get("candidate_proposal_ref") is not None, (
                job.progress.get("n4_status"),
                job.progress.get("limitation_code"),
            )
            assert_local_nl_fixture_run(
                tmp_path, str(job.run_id), job.job_id, include_consolidation=True
            )

            served_job = client.get(f"/api/v1/control/jobs/{job_id}")
            assert served_job.status_code == 200, served_job.text
            assert served_job.json()["job_id"] == job_id
            terminal = load_completed_control_job_core_run_source(
                store=runtime_store,
                core_runs_root=cas_root / "runs",
                job=job,
                expected_control_run_id=job.run_id,
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            served_context = client.get(f"/api/v1/runs/{terminal.run_id}/evidence-context")
            assert served_context.status_code == 200, served_context.text
            context = served_context.json()["context"]
            assert context["data_snapshot_ref"] == snapshot_ref.model_dump(mode="json")
            assert context.get("fabric_retrieval_trace_ref") is None
            assert "source_collection_ref" in context["materialization_refs"], context["warnings"]
            origin = context["materialization_refs"]["source_collection_ref"]
            assert origin == collection_ref.model_dump(mode="json")
            assert origin in context["related_artifacts"]

            from polisyos.runtime.http.services.control.nl_pipeline import (
                _selected_source_collection_ref_from_trace,
            )

            selected_collection_ref = _selected_source_collection_ref_from_trace(
                None,
                store=runtime_store,
                selected_materialization_refs={str(snapshot_ref.artifact_id): [snapshot_ref]},
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            assert selected_collection_ref is None
            source_report = build_source_quality_report(
                sources=[],
                claim_families=[],
                source_collection_ref=selected_collection_ref,
                source_collection_store=runtime_store,
            )
            reconciliation = source_report["source_origin_reconciliation"]
            assert reconciliation["read_status"] == "not_established"
            assert reconciliation["source_collection_ref"] is None
            assert source_report["summary"]["independent_source_count"] == 0
            assert reconciliation["external_source_rights"] == "not_established"
            assert reconciliation["production_currentness"] == "not_established"

            direct_report = build_source_quality_report(
                sources=[],
                claim_families=[],
                source_collection_ref=ArtifactRef.model_validate(origin),
                source_collection_store=runtime_store,
            )
            direct_origin = direct_report["source_origin_reconciliation"]
            assert direct_origin["read_status"] == "recomputed"
            assert direct_origin["source_collection_ref"] == collection_ref.model_dump(mode="json")

            changed_profile_ref = collection_ref.model_copy(
                update={"manifest_profile_sha256": "sha256:" + "f" * 64}
            )
            rejected = build_source_quality_report(
                sources=[],
                claim_families=[],
                source_collection_ref=changed_profile_ref,
                source_collection_store=runtime_store,
            )
            rejected_origin = rejected["source_origin_reconciliation"]
            assert rejected_origin["read_status"] == "not_established"
            assert rejected_origin["reason_code"] == "source_collection_readback_refused"
            assert rejected["summary"]["independent_source_count"] == 0

            # A second HTTP read must not serve cached lineage after loss of the owner.
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                blob, _ = runtime_store._paths(collection_ref.artifact_id)
                assert blob.resolve().is_relative_to(tmp_path.resolve())
                blob.rename(blob.with_name(blob.name + ".unavailable"))
            after_loss = client.get(f"/api/v1/runs/{terminal.run_id}/evidence-context")
            assert after_loss.status_code == 200, after_loss.text
            stale = after_loss.json()["context"]
            assert "source_collection_ref" not in stale["materialization_refs"]
            assert origin not in stale["related_artifacts"]
            assert stale.get("fabric_retrieval_trace_ref") is None
            assert set(stale["warnings"]) & {
                "data_snapshot_collection_origin_not_established",
                "data_snapshot_selected_view_not_established",
            }
        finally:
            close_runtime_api_env(env)
