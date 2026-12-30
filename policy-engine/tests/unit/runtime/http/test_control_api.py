"""Tests for Control Plane API routes."""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.ownership import ArtifactOwnershipError
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec, from_canonical_bytes
from polisyos.core.contracts.capability_discovery import CapabilityDiscoveryResponse
from polisyos.core.contracts.control import NaturalLanguageRunRequest, WorkflowRunRequest
from polisyos.core.contracts.decision_validity import (
    DecisionBasisSection,
    DecisionDependencyKind,
    DecisionDependencyRef,
    DecisionTriggerRecord,
    DecisionTriggerType,
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
)
from polisyos.core.security.identity import PolicyOSRole
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.connectors import SourceProfile
from polisyos.fabric.connectors.registry import ConnectorRegistry
from polisyos.fabric.data_plane.orchestrator import IngestionResult
from polisyos.ir.connectors import ConnectorCapability, ConnectorMetadataSpec
from polisyos.runtime.http.execution_policy import RuntimeExecutionPolicyResolver, RuntimePrincipal
from polisyos.runtime.http.services.control import ControlPlaneService
from polisyos.runtime.http.services.control_registry_providers import ControlRegistryProviders
from polisyos.runtime.quality.capability_discovery import SourceProfileOwnerReceipt
from polisyos.runtime.quality.evaluation_modes import resolve_evaluation_mode
from polisyos.scientist.governance.continuous.monitors import (
    DecisionValidityStatus as ContinuousDecisionValidityStatus,
)
from polisyos.scientist.governance.continuous.reissue import build_reissue_packet
from polisyos.scientist.orchestration.llm.provider_verification import ProviderPreflightReport
from polisyos.scientist.validation.decision_validity import DecisionValidityService
from tests._helpers.control_worker import dispatch_one_control_job
from tests.unit.runtime.http.test_runtime_api_authz import (
    _align_decision_packet_owner,
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
    _install_bound_test_step_up,
)


def _sha(char: str) -> str:
    return "sha256:" + char * 64


def _selected_record_session_ref() -> ArtifactRef:
    return ArtifactRef(
        artifact_id=_sha("a"),
        kind="fabric.record_session",
        media_type="application/json",
        manifest_profile_sha256=_sha("b"),
    )


def test_explicit_non_simulation_attempt_blocks_before_workspace_loop(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.core import components as core_components
    from polisyos.pdc import ArtifactRef as EvalSafetyArtifactRef
    from polisyos.runtime.quality.evaluation_safety import (
        EvaluationAttemptIntake,
        EvaluationInputProvenance,
    )
    from tests.unit.runtime.http.test_control_service_di import _build_control_service

    service = _build_control_service(tmp_path)
    principal = RuntimePrincipal(
        subject="eval-safety-owner",
        authenticated=True,
        tenant_id="tenant-eval",
        cell_id="cell-eval",
        roles=frozenset({"analyst"}),
    )
    with tenant_scope(None, tenant_id=principal.tenant_id, cell_id=principal.cell_id):
        source = service._artifact_store.put_json(
            {"observed": "real-world"},
            ArtifactWriteOptions(kind="test.eval-input", media_type="application/json"),
        )

    def ref(value: str, kind: str) -> EvalSafetyArtifactRef:
        return EvalSafetyArtifactRef(
            artifact_id=value,
            artifact_type=kind,
            content_hash=value,
            schema_ref=f"{kind}.v1",
            uri=f"cas://sha256/{value.removeprefix('sha256:')}",
            version="1.0",
        )

    source_ref = ref(str(source.artifact_id), "test.eval-input")
    intake = EvaluationAttemptIntake(
        attempt_id="attempt-control-api-field-pilot",
        evaluator_owner_id=core_components.ComponentId(
            "polisyos.runtime.quality.foundry_value_port@1.0.0"
        ),
        design_problem_ref=_sha("0"),
        candidate_ref=ref(_sha("1"), "test.candidate"),
        world_model_record_ref=ref(_sha("2"), "test.world-model"),
        requested_mode_token="field_pilot",  # noqa: S106 - evaluation mode.
        mode_resolution=resolve_evaluation_mode("field_pilot"),
        domain_hint="unseen-domain",
        domain_pack_ref=ref(_sha("9"), "test.eval-safety-pack"),
        target_population_scope_ref=ref(_sha("3"), "test.population"),
        evaluation_input_refs=(source_ref,),
        evaluation_input_provenance=(
            EvaluationInputProvenance(
                input_ref=source_ref,
                input_class="real_world",
                predicate_provenance="independently_reconciled",
            ),
        ),
        evidence_refs=(),
        requested_at=datetime(2026, 8, 28, 8, 0, tzinfo=UTC),
        intended_start_at=datetime(2026, 8, 28, 8, 0, tzinfo=UTC),
        requested_rule_version="policyos.runtime.eval-safety.v1",
        external_executor_identity_ref=None,
    )
    workspace_calls = 0

    def workspace_must_not_run(*args, **kwargs):
        nonlocal workspace_calls
        del args, kwargs
        workspace_calls += 1
        raise AssertionError("blocked attempt reached WorkspaceLoop")

    monkeypatch.setattr(service, "_execute_workflow_control_transition", workspace_must_not_run)
    try:
        with tenant_scope(None, tenant_id=principal.tenant_id, cell_id=principal.cell_id):
            launch = service.launch_workflow_run(
                WorkflowRunRequest(
                    data_source={"data_snapshot_ref": str(source.artifact_id)},
                    params={
                        "evaluation_safety_attempt": intake.model_dump(mode="json"),
                    },
                ),
                principal=principal,
            )
        record = service._control_store.get_job(launch.job_id)
        assert record is not None
        dispatch_one_control_job(
            store=service._control_store,  # noqa: SLF001
            handler=service._process_control_job,  # noqa: SLF001
            expected_job_id=launch.job_id,
        )
        terminal = service._control_store.get_job(launch.job_id)

        assert terminal is not None
        assert terminal.state == "failed"
        assert terminal.progress["authority_path"] == "evaluation_safety"
        assert terminal.progress["authority_result"] == "blocked"
        assert terminal.progress["eval_safety_disposition"] == "blocked"
        assert workspace_calls == 0
    finally:
        service.close()


@pytest.fixture
def secure_run_runtime_api_env(tmp_path, monkeypatch, pytestconfig):
    """Build a served run and secure client in one valid, identical cell."""
    from polisyos.core.security import CellSpec, CellTier
    from tests._helpers.runtime_http import (
        build_runtime_api_env_with_fixture_catalog,
        close_runtime_api_env,
    )

    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=50)
    env = build_runtime_api_env_with_fixture_catalog(
        tmp_path,
        app_kwargs={"repo_root": pytestconfig.rootpath.resolve(strict=True)},
        monkeypatch=monkeypatch,
        cell_id=cell.cell_id,
    )
    env["test_registered_cell"] = cell
    try:
        yield env
    finally:
        close_runtime_api_env(env)


def _secure_control_client(
    runtime_api_env,
    *,
    role: PolicyOSRole,
    case_id: str,
):
    bearer = _fixture_bearer(f"control-{case_id}")
    runtime_config = runtime_api_env["app"].state.runtime_container.config
    if runtime_config.repo_root is None or runtime_config.catalog_source_selection is None:
        raise AssertionError("secure_control_client_requires_selected_catalog_source")
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=False,
        repo_root=runtime_config.repo_root,
        catalog_source_selection=runtime_config.catalog_source_selection,
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti=f"jwt-control-{case_id}",
            roles=frozenset({role}),
        ),
    )
    headers = {
        "Authorization": f"Bearer {bearer}",
        "X-Tenant-ID": runtime_api_env["tenant_a"],
    }
    if case_id.startswith("ingest-"):
        headers["Idempotency-Key"] = f"test-ingest-{case_id}"
    return client, cell.cell_id, headers


def _with_fresh_step_up(client, headers: dict[str, str]) -> dict[str, str]:
    return {
        **headers,
        "X-PolicyOS-Step-Up": _install_bound_test_step_up(client),
    }


def _align_secure_artifact_ownership(
    runtime_api_env,
    *,
    client,
    cell_id: str,
    artifact_ids: tuple[str, ...],
) -> None:
    store = FileSystemCAS(runtime_api_env["cas_root"])
    for artifact_id in artifact_ids:
        if artifact_id == runtime_api_env["decision_packet_artifact_id"]:
            _align_decision_packet_owner(runtime_api_env, cell_id=cell_id)
            continue
        store.record_artifact_owner(
            artifact_id,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell_id,
            writer="tests.runtime_http.control_authz",
        )
    client.app.state.runtime_container.runtime_api_context.run_index.refresh(force=True)


def _production_approval_scorecard(
    *,
    run_id: str,
    evidence_bundle_path: str,
    performance_status: str = "pass",
) -> dict[str, object]:
    return {
        "schema_version": "policyos.quality_scorecard.v1",
        "generated_at": "2026-05-13T09:00:00+00:00",
        "canary_kind": "production",
        "job_id": "job_quality_api_fixture",
        "run_id": run_id,
        "execution_status": "completed",
        "quality_status": "pass",
        "performance_status": performance_status,
        "conflict_status": "pass",
        "approval_state": "approval_ready",
        "quality_gates": [
            {
                "name": "conflict_check_present",
                "code": "conflict_check_present",
                "status": "pass",
                "layer": "normative_conflict",
                "phase": "quality_evidence",
                "message": "Policy conflict check is present.",
                "evidence_ref": "quality_evidence/conflict_check.json",
                "blocking": True,
            }
        ],
        "blocking_quality_failures": [],
        "warnings": [],
        "evidence_refs": {
            "quality_scorecard": _sha("a"),
            "conflict_check_ref": _sha("b"),
            "performance_summary": "performance.json",
        },
        "quality_scorecard_ref": _sha("a"),
        "quality_evidence_bundle_path": evidence_bundle_path,
    }


def _persist_scorecard(runtime_api_env, scorecard: dict[str, object]) -> str:
    store = FileSystemCAS(runtime_api_env["cas_root"]).for_tenant(
        runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    ref = store.put_json(
        scorecard,
        ArtifactWriteOptions(
            kind="runtime.quality_scorecard",
            media_type="application/json",
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    return str(ref.artifact_id)


def _artifact_ref(artifact_id: str, *, kind: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=artifact_id,
        kind=kind,
        media_type="application/json",
    )


def _register_lifecycle_decision_packet(
    runtime_api_env,
    *,
    dependency_kind: DecisionDependencyKind,
    dependency_key: str,
    lineage_key: str,
) -> str:
    store = FileSystemCAS(runtime_api_env["cas_root"])
    service = DecisionValidityService(store)
    packet_ref = runtime_api_env["decision_packet_artifact_id"]
    envelope = DecisionValidityEnvelope(
        decision_lineage_key=lineage_key,
        policy_fingerprint=f"policy::{lineage_key}",
        normative_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=dependency_kind,
                    key=dependency_key,
                    label="lifecycle fixture dependency",
                )
            ]
        ),
    )
    baseline = DecisionValidityEvaluation(
        decision_lineage_key=envelope.decision_lineage_key,
        status=DecisionValidityStatus.ACTIVE,
        dependency_keys=envelope.dependency_keys(),
    )
    service.register_decision_packet(
        packet_ref=packet_ref,
        envelope=envelope,
        baseline=baseline,
    )
    return packet_ref


@pytest.fixture(autouse=True)
def _reset_connector_registry():
    """Reset ConnectorRegistry singleton before each test to avoid bootstrap hang."""
    ConnectorRegistry.reset_instance()
    # Register one real local source class without component discovery. Tests
    # mock ingestion dispatch, so preflight exercises a registered source with
    # no network I/O.
    from polisyos.fabric.connectors.sources.world_bank import WorldBankConnector

    registry = ConnectorRegistry.get_instance(bootstrap=False)
    registry.register(WorldBankConnector)
    yield
    ConnectorRegistry.reset_instance()


class TestLaunchRun:
    def test_launch_workflow_run_accepted(self, runtime_api_env):
        client = runtime_api_env["client"]
        # Use an existing artifact from the fixture as data_snapshot_ref
        artifact_id = runtime_api_env["root_artifact_id"]
        resp = client.post(
            "/api/v1/control/runs",
            headers={"Idempotency-Key": "control-api-launch-workflow"},
            json={
                "mode": "workflow",
                "data_source": {"data_snapshot_ref": artifact_id},
                "checkpoint_policy": "strict",
                "params": {"seed": 42},
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "accepted"
        assert body["run_id"].startswith("R_")
        assert body["job_id"]
        assert body["effective_execution_profile"] == "dev"
        assert "meta" in body
        assert body["meta"]["request_id"]

    def test_launch_run_with_trinity_bundle(self, runtime_api_env):
        client = runtime_api_env["client"]
        artifact_id = runtime_api_env["root_artifact_id"]
        resp = client.post(
            "/api/v1/control/runs",
            headers={"Idempotency-Key": "control-api-launch-trinity"},
            json={
                "data_source": {"input_bindings_ref": artifact_id},
                "trinity_bundle_ref": artifact_id,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "accepted"
        assert body["job_id"]

    def test_launch_run_missing_data_source_returns_400(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.post(
            "/api/v1/control/runs",
            headers={"Idempotency-Key": "control-api-missing-data-source"},
            json={
                "data_source": {},
            },
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body["code"] == "missing_data_source"

    def test_launch_run_invalid_body_returns_422(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.post(
            "/api/v1/control/runs",
            headers={"Idempotency-Key": "control-api-invalid-launch-body"},
            json={"invalid_field": "value"},
        )
        assert resp.status_code == 422


class TestCapabilities:
    def test_get_control_capabilities_returns_manifest(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/capabilities")
        assert resp.status_code == 200
        body = resp.json()
        assert body["runtime_api_version"] == "1.3.0"
        openapi = client.get("/openapi.json")
        assert openapi.status_code == 200
        assert openapi.json()["info"]["version"] == body["runtime_api_version"]
        assert body["shell_flavor"] == "atlas"
        assert body["default_locale"] == "en"
        assert body["default_execution_profile"] == "dev"
        assert body["worker_backend"] == "embedded"
        assert body["state_store_backend"] == "sqlite"
        assert "features" in body
        assert isinstance(body["features"], list)
        assert body["features"] == []
        assert body["workspaces"] == []
        assert body["constraints"]["nl_resource_edition"] == "policyos.nl.resource.v1"
        assert body["constraints"]["max_parallel_models"] == 16
        assert body["constraints"]["durable_control_profiles"] == [
            "research",
            "governed",
            "production",
        ]

    def test_get_control_capabilities_projects_current_execution_policy(
        self,
        runtime_api_env,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setenv("POLISYOS_LLM_MULTIMODEL_ENABLED", "true")
        monkeypatch.setenv("POLISYOS_REQUIRED_PREFLIGHT_ENABLED", "true")
        monkeypatch.setenv("POLISYOS_AUTO_MATERIALIZATION_ENABLED", "false")

        response = runtime_api_env["client"].get("/api/v1/control/capabilities")

        assert response.status_code == 200
        policy = response.json()["fallback_rules"]["execution_policy"]
        assert policy == {
            "auto_materialization": False,
            "multimodel_nl": False,
            "producer_ref": "runtime/http/services/_control_contracts.py",
            "required_preflight": True,
        }

    def test_get_control_capabilities_reports_selected_production_data_manifest(
        self,
        runtime_api_env,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path,
    ):
        production_data_root = tmp_path / "production_data"
        datasets_dir = production_data_root / "datasets_full_20990101"
        datasets_dir.mkdir(parents=True)
        manifest = {
            "schema_version": "1.0",
            "bundles": {
                "datasets": {
                    "version_id": "datasets_full_20990101",
                    "readiness": "ready",
                    "path": "datasets_full_20990101",
                }
            },
        }
        (production_data_root / "manifest.json").write_text(
            json.dumps(manifest),
            encoding="utf-8",
        )
        monkeypatch.setenv("POLISYOS_PRODUCTION_DATA_ROOT", str(production_data_root))

        response = runtime_api_env["client"].get("/api/v1/control/capabilities")

        assert response.status_code == 200
        production_data = response.json()["constraints"]["production_data"]
        assert production_data["root"] == str(production_data_root)
        assert production_data["manifest_sha256"].startswith("sha256:")
        assert production_data["bundles"]["datasets"]["version_id"] == "datasets_full_20990101"

    def test_get_control_workers_returns_worker_leases(self, runtime_api_env):
        client = runtime_api_env["client"]
        response = client.get("/api/v1/control/workers")
        assert response.status_code == 200
        body = response.json()
        assert body["active_only"] is True
        assert len(body["workers"]) >= 1
        assert body["workers"][0]["worker_id"]
        assert body["workers"][0]["state"] in {"idle", "running", "stopped"}

    def test_get_control_outbox_returns_events(self, runtime_api_env):
        service = runtime_api_env["app"].state._control_service
        record = service._control_store.enqueue_outbox_event(
            topic="control.fixture",
            event_key="fixture-event",
            payload={"fixture": True},
        )

        client = runtime_api_env["client"]
        response = client.get("/api/v1/control/outbox?state=pending&limit=10")
        assert response.status_code == 200
        body = response.json()
        assert body["state"] == "pending"
        assert body["limit"] == 10
        assert any(item["event_id"] == record.event_id for item in body["events"])

    def test_get_control_job_status_returns_record(self, runtime_api_env):
        client = runtime_api_env["client"]
        launch = client.post(
            "/api/v1/control/runs",
            headers={"Idempotency-Key": "control-api-status-launch"},
            json={
                "mode": "workflow",
                "data_source": {"data_snapshot_ref": runtime_api_env["root_artifact_id"]},
            },
        )
        assert launch.status_code == 200
        job_id = launch.json()["job_id"]
        status = client.get(f"/api/v1/control/jobs/{job_id}")
        assert status.status_code == 200
        body = status.json()
        assert body["job_id"] == job_id
        assert body["kind"] == "workflow_run"
        assert body["effective_execution_profile"] == "dev"

    def test_get_control_job_status_returns_quality_scorecard(self, runtime_api_env):
        service = runtime_api_env["app"].state._control_service
        service._worker.stop()
        store = service._control_store
        store.create_job(
            job_id="job_quality_api_fixture",
            kind="natural_language_run",
            run_id="R_quality_api_fixture",
            pipeline_id=None,
            requested_execution_profile="production",
            effective_execution_profile="production",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=None,
            submitted_by="tester",
        )
        store.complete_job(
            job_id="job_quality_api_fixture",
            progress={
                "quality_scorecard": {
                    "execution_status": "completed",
                    "quality_status": "fail",
                    "quality_gates": [
                        {
                            "name": "policy_grounding_matrix_present",
                            "code": "major_claim_missing_grounding",
                            "status": "fail",
                            "layer": "scientist_policy_artifacts",
                            "phase": "policy_grounding",
                            "message": "Unsupported policy claim.",
                            "evidence_ref": "quality_evidence/policy_grounding_matrix.json",
                            "next_action": "Map final policy claims to evidence refs.",
                            "blocking": True,
                        }
                    ],
                    "blocking_quality_failures": [
                        {
                            "gate": "policy_grounding_matrix_present",
                            "code": "major_claim_missing_grounding",
                            "layer": "scientist_policy_artifacts",
                            "phase": "policy_grounding",
                            "message": "Unsupported policy claim.",
                            "evidence_ref": "quality_evidence/policy_grounding_matrix.json",
                            "next_action": "Map final policy claims to evidence refs.",
                        }
                    ],
                }
            },
        )

        response = runtime_api_env["client"].get("/api/v1/control/jobs/job_quality_api_fixture")

        assert response.status_code == 200
        body = response.json()
        assert body["execution_status"] == "completed"
        assert body["quality_status"] == "fail"
        assert body["quality_gates"][0]["name"] == "policy_grounding_matrix_present"
        assert body["quality_gates"][0]["code"] == "major_claim_missing_grounding"
        assert body["quality_gates"][0]["phase"] == "policy_grounding"
        assert body["blocking_quality_failures"][0]["gate"] == ("policy_grounding_matrix_present")
        assert body["blocking_quality_failures"][0]["code"] == ("major_claim_missing_grounding")
        assert body["blocking_quality_failures"][0]["phase"] == "policy_grounding"

    def test_get_control_job_status_labels_dashboard_projection_authority_gaps(
        self,
        runtime_api_env,
    ):
        service = runtime_api_env["app"].state._control_service
        service._worker.stop()
        store = service._control_store
        next_command = "uv run pytest tests/unit/runtime/http/test_control_api.py -q"
        store.create_job(
            job_id="job_projection_gap_fixture",
            kind="natural_language_run",
            run_id="R_projection_gap_fixture",
            pipeline_id=None,
            requested_execution_profile="production",
            effective_execution_profile="production",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=None,
            submitted_by="tester",
        )
        store.complete_job(
            job_id="job_projection_gap_fixture",
            progress={
                "quality_scorecard": {
                    "execution_status": "completed",
                    "quality_status": "fail",
                    "approval_state": "approval_ready",
                    "approval_eligibility": {
                        "eligible": True,
                        "state": "approval_ready",
                    },
                    "quality_gates": [
                        {
                            "name": "policy_grounding_matrix_present",
                            "code": "major_claim_missing_grounding",
                            "status": "fail",
                            "layer": "scientist_policy_artifacts",
                            "phase": "policy_grounding",
                            "message": "Unsupported policy claim.",
                            "evidence_ref": "quality_evidence/policy_grounding_matrix.json",
                            "next_action": "Map final policy claims to evidence refs.",
                            "next_diagnostic_command": next_command,
                            "blocking": True,
                        }
                    ],
                    "blocking_quality_failures": [
                        {
                            "gate": "policy_grounding_matrix_present",
                            "code": "major_claim_missing_grounding",
                            "layer": "scientist_policy_artifacts",
                            "phase": "policy_grounding",
                            "message": "Unsupported policy claim.",
                            "evidence_ref": "quality_evidence/policy_grounding_matrix.json",
                            "next_action": "Map final policy claims to evidence refs.",
                            "next_diagnostic_command": next_command,
                        }
                    ],
                }
            },
        )

        response = runtime_api_env["client"].get("/api/v1/control/jobs/job_projection_gap_fixture")

        assert response.status_code == 200
        body = response.json()
        assert body["projection_source"] == {
            "source_surface": "runtime.control_job",
            "source_detail": "control_store_progress",
            "authority_level": "projection_only",
            "projection_policy": "projection_only",
        }
        assert body["runtime_state"] == "completed"
        assert body["authoritative_scorecard_ref"] is None
        assert body["approval_projection"]["eligible"] is False
        assert body["approval_projection"]["state"] == "quality_failed"
        assert body["unresolved_authority_gaps"][0]["code"] == ("major_claim_missing_grounding")
        assert body["unresolved_authority_gaps"][0]["next_diagnostic_command"] == (next_command)
        assert next_command in body["next_diagnostic_commands"]

    @pytest.mark.parametrize(
        ("quality_status", "gate_status", "expected_quality_status"),
        [
            ("future_quality_status", "warn", "future_quality_status"),
            ("fail", "warn", "fail"),
            ("pass", "warn", "warn"),
            ("success", None, "pass"),
            (None, None, None),
            ("   ", None, None),
        ],
        ids=[
            "unknown-plus-warning-remains-blocked",
            "fail-plus-warning-remains-failed",
            "pass-plus-warning-remains-warning",
            "success-alias-remains-supported",
            "missing-status-remains-unchanged",
            "blank-status-remains-absent",
        ],
    )
    def test_api_projection_preserves_quality_status_precedence_for_serious_profiles(
        self,
        runtime_api_env,
        quality_status,
        gate_status,
        expected_quality_status,
    ):
        service = runtime_api_env["app"].state._control_service
        service._worker.stop()
        store = service._control_store
        job_id = "job_quality_status_projection_fixture"
        quality_gates = (
            [
                {
                    "name": "projection_warning",
                    "code": "projection_warning",
                    "status": gate_status,
                    "layer": "runtime",
                    "phase": "quality",
                    "message": "A non-blocking quality warning.",
                    "next_action": "Review the warning.",
                    "blocking": False,
                }
            ]
            if gate_status is not None
            else []
        )
        store.create_job(
            job_id=job_id,
            kind="natural_language_run",
            run_id="R_quality_status_projection_fixture",
            pipeline_id=None,
            requested_execution_profile="production",
            effective_execution_profile="production",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=None,
            submitted_by="tester",
            initial_progress={
                "quality_scorecard": {
                    "execution_status": "pending",
                    "quality_status": quality_status,
                    "quality_gates": quality_gates,
                    "approval_state": "approval_ready",
                    "approval_eligibility": {
                        "eligible": True,
                        "state": "approval_ready",
                    },
                }
            },
        )

        response = runtime_api_env["client"].get(f"/api/v1/control/jobs/{job_id}")

        assert response.status_code == 200
        body = response.json()
        assert body["quality_status"] == expected_quality_status
        projection = body["approval_projection"]
        if quality_status == "future_quality_status":
            assert projection["eligible"] is False
            assert projection["state"] == "quality_status_unrecognized"
            assert "quality_status_unrecognized" in projection["reasons"]
            gap_codes = {gap["code"] for gap in body["unresolved_authority_gaps"]}
            assert "authority_surface_signal_missing" in gap_codes

    def test_api_projection_source_truth_conflict_blocks_approval_ready_shape(
        self,
        runtime_api_env,
    ):
        service = runtime_api_env["app"].state._control_service
        service._worker.stop()
        store = service._control_store
        scorecard_ref = "sha256:" + "9" * 64
        store.create_job(
            job_id="job_api_projection_conflict_fixture",
            kind="natural_language_run",
            run_id="R_api_projection_conflict_fixture",
            pipeline_id=None,
            requested_execution_profile="production",
            effective_execution_profile="production",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=None,
            submitted_by="tester",
        )
        store.complete_job(
            job_id="job_api_projection_conflict_fixture",
            progress={
                "quality_scorecard": {
                    "execution_status": "completed",
                    "quality_status": "pass",
                    "approval_state": "approval_ready",
                    "quality_scorecard_ref": scorecard_ref,
                    "quality_gates": [
                        {
                            "name": "policy_grounding_matrix_present",
                            "code": "major_claim_missing_grounding",
                            "status": "fail",
                            "layer": "scientist_policy_artifacts",
                            "phase": "policy_grounding",
                            "message": "Unsupported policy claim.",
                            "evidence_ref": "quality_evidence/policy_grounding_matrix.json",
                            "next_action": "Map final policy claims to evidence refs.",
                            "blocking": True,
                        }
                    ],
                    "blocking_quality_failures": [
                        {
                            "gate": "policy_grounding_matrix_present",
                            "code": "major_claim_missing_grounding",
                            "layer": "scientist_policy_artifacts",
                            "phase": "policy_grounding",
                            "message": "Unsupported policy claim.",
                            "evidence_ref": "quality_evidence/policy_grounding_matrix.json",
                            "next_action": "Map final policy claims to evidence refs.",
                        }
                    ],
                }
            },
        )

        response = runtime_api_env["client"].get(
            "/api/v1/control/jobs/job_api_projection_conflict_fixture"
        )

        assert response.status_code == 200
        body = response.json()
        gap_codes = {gap["code"] for gap in body["unresolved_authority_gaps"]}
        assert body["authoritative_scorecard_ref"] == scorecard_ref
        assert "hds_source_truth_conflict" in gap_codes
        assert body["approval_projection"]["eligible"] is False
        assert body["approval_projection"]["state"] == "quality_failed"
        assert body["operator_diagnostic"]["first_blocking_cause"] == ("hds_source_truth_conflict")
        assert body["operator_diagnostic"]["projection_source"] == ("runtime_api_projection")

    @pytest.mark.parametrize(
        "label_override",
        [
            None,
            [],
            [
                {"state": "blocked", "label": "blocked", "authority": "runtime_authority"},
                {"state": "publishable", "label": "publishable", "authority": "projection_only"},
            ],
        ],
        ids=["use-defaults", "explicit-empty", "mixed-authority"],
    )
    def test_failed_serious_run_exposes_operator_diagnostic_on_api_projections(
        self,
        runtime_api_env,
        label_override,
    ):
        label_fields = {} if label_override is None else {"projection_labels": label_override}
        run_id = runtime_api_env["core_run_id"]
        service = runtime_api_env["app"].state._control_service
        service._worker.stop()
        store = service._control_store
        next_command = "uv run pytest tests/unit/runtime/quality/test_scorecard.py -q"
        store.create_job(
            job_id="job_operator_projection_fixture",
            kind="natural_language_run",
            run_id=run_id,
            pipeline_id=None,
            requested_execution_profile="production",
            effective_execution_profile="production",
            policy_flags={},
            capability_manifest_ref=None,
            payload_ref=None,
            submitted_by="tester",
        )
        store.complete_job(
            job_id="job_operator_projection_fixture",
            progress={
                "quality_scorecard": {
                    "execution_status": "completed",
                    "quality_status": "fail",
                    "quality_scorecard_ref": "quality_evidence/quality_scorecard.json",
                    "evidence_refs": {
                        "quality_scorecard": "quality_evidence/quality_scorecard.json",
                        "policy_grounding_matrix": (
                            "quality_evidence/policy_grounding_matrix.json"
                        ),
                    },
                    "quality_gates": [
                        {
                            "name": "policy_grounding_matrix_present",
                            "code": "policy_grounding_matrix_ref_missing",
                            "status": "fail",
                            "layer": "scientist_policy_artifacts",
                            "phase": "policy_grounding",
                            "message": "Policy grounding matrix is missing.",
                            "evidence_ref": ("quality_evidence/policy_grounding_matrix.json"),
                            "next_action": "Attach the policy grounding matrix ref.",
                            "next_diagnostic_command": next_command,
                            "owner": "team-policy-semantics",
                            "upstream_missing_input": "policy_grounding_matrix_ref",
                            "downstream_impact": (
                                "Readiness and approval projections remain closed."
                            ),
                            "blocker_overridable": False,
                            **label_fields,
                            "blocking": True,
                        }
                    ],
                    "blocking_quality_failures": [
                        {
                            "gate": "policy_grounding_matrix_present",
                            "code": "policy_grounding_matrix_ref_missing",
                            "layer": "scientist_policy_artifacts",
                            "phase": "policy_grounding",
                            "message": "Policy grounding matrix is missing.",
                            "evidence_ref": ("quality_evidence/policy_grounding_matrix.json"),
                            "next_action": "Attach the policy grounding matrix ref.",
                            "next_diagnostic_command": next_command,
                            "owner": "team-policy-semantics",
                            "upstream_missing_input": "policy_grounding_matrix_ref",
                            "downstream_impact": (
                                "Readiness and approval projections remain closed."
                            ),
                            "blocker_overridable": False,
                            **label_fields,
                        }
                    ],
                }
            },
        )

        control_response = runtime_api_env["client"].get(
            "/api/v1/control/jobs/job_operator_projection_fixture"
        )
        run_response = runtime_api_env["client"].get(f"/api/v1/runs/{run_id}")

        assert control_response.status_code == 200
        assert run_response.status_code == 200
        control_diagnostic = control_response.json()["operator_diagnostic"]
        run_diagnostic = run_response.json()["run"]["operator_diagnostic"]
        assert control_response.json()["approval_projection"]["eligible"] is False
        assert control_diagnostic == run_diagnostic
        labels = control_diagnostic["projection_labels"]
        if label_override is None:
            assert len(labels) == 12
            assert {item["state"]: item["authority"] for item in labels}[
                "publishable"
            ] == "projection_only"
        else:
            assert labels == label_override
        for diagnostic in (control_diagnostic, run_diagnostic):
            assert diagnostic["owner"] == "team-policy-semantics"
            assert diagnostic["phase"] == "policy_grounding"
            assert diagnostic["first_blocking_cause"] == "policy_grounding_matrix_ref_missing"
            assert diagnostic["upstream_missing_input"] == "policy_grounding_matrix_ref"
            assert (
                diagnostic["downstream_impact"]
                == "Readiness and approval projections remain closed."
            )
            assert diagnostic["projection_source"] == "runtime_quality_scorecard"
            assert diagnostic["blocker_overridable"] is False
            assert diagnostic["authority_refs"]["quality_scorecard"] == (
                "quality_evidence/quality_scorecard.json"
            )
            assert "quality_evidence/policy_grounding_matrix.json" in diagnostic["evidence_refs"]
            assert diagnostic["next_diagnostic_command"] == next_command


class TestProductionApproval:
    def test_runtime_context_store_enforces_tenant_ownership_index(
        self,
        runtime_api_env,
    ):
        tenant_b_store = FileSystemCAS(runtime_api_env["cas_root"])
        tenant_b_ref = tenant_b_store.put_json(
            {"tenant": "b-only"},
            ArtifactWriteOptions(
                kind="test.tenant_b_only",
                media_type="application/json",
            ),
            canon_spec=CanonSpec(forbid_floats=False),
        )
        tenant_b_store.record_artifact_owner(
            tenant_b_ref.artifact_id,
            tenant_id=runtime_api_env["tenant_b"],
            cell_id=runtime_api_env["cell_a"],
            writer="test",
        )
        runtime_store = runtime_api_env["app"].state.runtime_api_ctx.store

        with (
            tenant_scope(
                None,
                tenant_id=runtime_api_env["tenant_a"],
                cell_id=runtime_api_env["cell_a"],
            ),
            pytest.raises(ArtifactOwnershipError),
        ):
            runtime_store.get_bytes(tenant_b_ref.artifact_id)

        with tenant_scope(
            None,
            tenant_id=runtime_api_env["tenant_b"],
            cell_id=runtime_api_env["cell_a"],
        ):
            assert json.loads(runtime_store.get_bytes(tenant_b_ref.artifact_id)) == {
                "tenant": "b-only"
            }

    def test_production_approval_blocks_missing_decision_producer(
        self,
        secure_run_runtime_api_env,
        tmp_path,
    ):
        client, cell_id, headers = _secure_control_client(
            secure_run_runtime_api_env,
            role=PolicyOSRole.ADMIN,
            case_id="production-approval-persisted-scorecard",
        )
        run_id = secure_run_runtime_api_env["core_run_id"]
        indexed_run = client.app.state.runtime_api_ctx.run_index.get_run(run_id)
        assert indexed_run.details.cell_id == cell_id
        evidence_bundle = tmp_path / "quality-evidence"
        scorecard_store = FileSystemCAS(secure_run_runtime_api_env["cas_root"]).for_tenant(
            secure_run_runtime_api_env["tenant_a"], cell_id=cell_id
        )
        scorecard_ref = scorecard_store.put_json(
            _production_approval_scorecard(
                run_id=run_id,
                evidence_bundle_path=str(evidence_bundle),
            ),
            ArtifactWriteOptions(
                kind="runtime.quality_scorecard",
                media_type="application/json",
            ),
            canon_spec=CanonSpec(forbid_floats=False),
        )
        client.app.state.runtime_container.runtime_api_context.run_index.refresh(force=True)
        with client:
            response = client.post(
                f"/api/v1/runs/{run_id}/production-approval",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "quality_scorecard_ref": str(scorecard_ref.artifact_id),
                    "production_basis_ref": _sha("b"),
                    "production_basis_digest": _sha("b"),
                    "human_decision_record_ref": _sha("c"),
                    "human_decision_record_digest": _sha("c"),
                },
            )

        assert response.status_code == 503, response.text
        body = response.json()
        assert body["code"] == "DS9-DECISION-PRODUCER-MISSING"
        assert not (evidence_bundle / "production_approval_packet.json").exists()

        store = FileSystemCAS(secure_run_runtime_api_env["cas_root"])
        assert all(
            store.get_manifest(artifact_id).kind != "runtime.production_approval_packet"
            for artifact_id in store.iter_artifact_ids()
        )

    def test_served_v2_approval_refuses_pointer_owner_without_packet_artifact(
        self,
        secure_run_runtime_api_env,
        tmp_path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        from polisyos.runtime.quality.approval import build_production_approval_packet

        client, cell_id, headers = _secure_control_client(
            secure_run_runtime_api_env,
            role=PolicyOSRole.ADMIN,
            case_id="production-approval-pointer-v2-refusal",
        )
        run_id = secure_run_runtime_api_env["core_run_id"]
        evidence_bundle = tmp_path / "quality-evidence-pointer-refusal"
        scorecard = _production_approval_scorecard(
            run_id=run_id,
            evidence_bundle_path=str(evidence_bundle),
        )
        scorecard_ref = _persist_scorecard(secure_run_runtime_api_env, scorecard)
        _align_secure_artifact_ownership(
            secure_run_runtime_api_env,
            client=client,
            cell_id=cell_id,
            artifact_ids=(scorecard_ref,),
        )
        store = FileSystemCAS(secure_run_runtime_api_env["cas_root"])
        packet_ids_before = {
            str(artifact_id)
            for artifact_id in store.iter_artifact_ids()
            if store.get_manifest(artifact_id).kind == "runtime.production_approval_packet"
        }

        base_packet = build_production_approval_packet(scorecard=scorecard)
        packet = base_packet.model_copy(
            update={
                "schema_version": "policyos.production_approval_packet.v2",
                "tenant_id": secure_run_runtime_api_env["tenant_a"],
                "run_id": run_id,
                "production_basis_ref": _sha("b"),
                "production_basis_digest": _sha("b"),
                "human_decision_record_ref": _sha("c"),
                "human_decision_record_digest": _sha("c"),
                "decision_request_ref": "operations://approval/request",
                "decision_request_digest": _sha("d"),
                "governed_action_key": _sha("e"),
                "valid_from": datetime(2026, 9, 1, tzinfo=UTC),
                "valid_until": datetime(2027, 9, 1, tzinfo=UTC),
                "verifier_epoch": "test-pointer-v2-blocked",
                "expected_consumer": "polisyos.runtime.production_approval",
                "expected_audience": "polisyos-runtime",
                "scorecard_producer_identity": "institution://quality/test",
                "production_basis_producer_identity": "institution://operations/test",
                "rule_version_ref": "policyos.test.approval.v1",
                "limitations": (),
            }
        )

        routes = importlib.import_module("polisyos.runtime.http.routes.runs")

        class _RouteResolverProbe:
            def authorize_issuance(self, _value):
                return object()

            def persist_authorized_packet(self, _authority, candidate_packet, *, write_context):
                service = client.app.state.runtime_container.human_decision_service
                return service._persist_production_decision_packet(
                    candidate_packet,
                    write_context=write_context,
                )

        monkeypatch.setattr(
            routes,
            "resolve_production_approval_resolver",
            lambda _request: _RouteResolverProbe(),
        )
        monkeypatch.setattr(
            routes,
            "build_resolved_production_approval_packet",
            lambda *_args, **_kwargs: packet,
        )

        with client:
            owner_evidence = (
                client.app.state.runtime_container.runtime_api_context.store.ownership_evidence(
                    tenant_id=secure_run_runtime_api_env["tenant_a"],
                    cell_id=cell_id,
                )
            )
            assert owner_evidence["ownership_index_format"] == "pointer_generation_v1"
            response = client.post(
                f"/api/v1/runs/{run_id}/production-approval",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "quality_scorecard_ref": scorecard_ref,
                    "production_basis_ref": _sha("b"),
                    "production_basis_digest": _sha("b"),
                    "human_decision_record_ref": _sha("c"),
                    "human_decision_record_digest": _sha("c"),
                },
            )

        assert response.status_code == 503, response.text
        assert response.json()["code"] == "DS9-APPROVAL-OWNER-BINDING-REQUIRES-V3"
        packet_ids_after = {
            str(artifact_id)
            for artifact_id in store.iter_artifact_ids()
            if store.get_manifest(artifact_id).kind == "runtime.production_approval_packet"
        }
        assert packet_ids_after == packet_ids_before
        assert not (evidence_bundle / "production_approval_packet.json").exists()

    def test_persisted_control_progress_does_not_bypass_producer_trust(
        self,
        secure_run_runtime_api_env,
        tmp_path,
    ):
        client, cell_id, headers = _secure_control_client(
            secure_run_runtime_api_env,
            role=PolicyOSRole.ADMIN,
            case_id="production-approval-control-progress",
        )
        run_id = secure_run_runtime_api_env["core_run_id"]
        evidence_bundle = tmp_path / "quality-evidence-from-progress"
        scorecard = _production_approval_scorecard(
            run_id=run_id,
            evidence_bundle_path=str(evidence_bundle),
        )
        scorecard_ref = _persist_scorecard(secure_run_runtime_api_env, scorecard)
        scorecard_with_ref = {
            **scorecard,
            "quality_scorecard_ref": scorecard_ref,
            "evidence_refs": {
                **dict(scorecard["evidence_refs"]),
                "quality_scorecard": scorecard_ref,
            },
        }
        _align_secure_artifact_ownership(
            secure_run_runtime_api_env,
            client=client,
            cell_id=cell_id,
            artifact_ids=(scorecard_ref,),
        )
        with client:
            service = client.app.state._control_service
            assert service is not None
            if service._worker is not None:
                service._worker.stop()
            service._control_store.create_job(
                job_id="job_production_approval_progress",
                kind="natural_language_run",
                run_id=run_id,
                pipeline_id=None,
                requested_execution_profile="production",
                effective_execution_profile="production",
                policy_flags={},
                capability_manifest_ref=None,
                payload_ref=None,
                submitted_by="tester",
            )
            service._control_store.complete_job(
                job_id="job_production_approval_progress",
                progress={"quality_scorecard": scorecard_with_ref},
            )
            response = client.post(
                f"/api/v1/runs/{run_id}/production-approval",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "production_basis_ref": _sha("b"),
                    "production_basis_digest": _sha("b"),
                    "human_decision_record_ref": _sha("c"),
                    "human_decision_record_digest": _sha("c"),
                },
            )
            assert response.status_code == 503
            body = response.json()
            assert body["code"] == "DS9-DECISION-PRODUCER-MISSING"
            record = service._control_store.get_job("job_production_approval_progress")
            assert record is not None
            progress_scorecard = record.progress["quality_scorecard"]
            assert progress_scorecard["quality_scorecard_ref"] == scorecard_ref
            assert "approval_packet_ref" not in progress_scorecard
            assert "approval_packet_ref" not in progress_scorecard["evidence_refs"]
            assert "approval_decision" not in progress_scorecard

    def test_run_production_approval_rejects_unpersisted_inline_scorecard(
        self,
        runtime_api_env,
        tmp_path,
    ):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ADMIN,
            case_id="production-approval-inline-scorecard",
        )
        run_id = runtime_api_env["core_run_id"]
        with client:
            response = client.post(
                f"/api/v1/runs/{run_id}/production-approval",
                headers=headers,
                json={
                    "quality_scorecard": _production_approval_scorecard(
                        run_id=run_id,
                        evidence_bundle_path=str(tmp_path / "quality-evidence"),
                    )
                },
            )

        assert response.status_code == 403, response.text
        assert response.json()["code"] == "authorization_binding_scorecard_tenant_mismatch"

    def test_run_production_approval_rejects_incomplete_override(
        self, secure_run_runtime_api_env, tmp_path
    ):
        client, cell_id, headers = _secure_control_client(
            secure_run_runtime_api_env,
            role=PolicyOSRole.ADMIN,
            case_id="production-approval-incomplete-override",
        )
        run_id = secure_run_runtime_api_env["core_run_id"]
        scorecard_ref = _persist_scorecard(
            secure_run_runtime_api_env,
            _production_approval_scorecard(
                run_id=run_id,
                evidence_bundle_path=str(tmp_path / "quality-evidence"),
                performance_status="over_budget",
            ),
        )
        _align_secure_artifact_ownership(
            secure_run_runtime_api_env,
            client=client,
            cell_id=cell_id,
            artifact_ids=(scorecard_ref,),
        )
        with client:
            response = client.post(
                f"/api/v1/runs/{run_id}/production-approval",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "quality_scorecard_ref": scorecard_ref,
                    "production_basis_ref": _sha("b"),
                    "production_basis_digest": _sha("b"),
                    "human_decision_record_ref": _sha("c"),
                    "human_decision_record_digest": _sha("c"),
                    "override": {
                        "reviewer_identity": "user-1",
                    },
                },
            )

        assert response.status_code == 422, response.text


class TestDecisionValidity:
    def test_get_run_decision_validity_returns_lifecycle_summary(self, runtime_api_env):
        client = runtime_api_env["client"]
        response = client.get(
            f"/api/v1/control/runs/{runtime_api_env['core_run_id']}/decision-validity"
        )
        assert response.status_code == 200
        body = response.json()
        assert body["run_id"] == runtime_api_env["core_run_id"]
        assert (
            body["decision_packet_ref"]["artifact_id"]
            == runtime_api_env["decision_packet_artifact_id"]
        )
        assert body["status"] == "warning"
        assert body["decision_lineage_key"] == runtime_api_env["decision_packet_artifact_id"]
        assert body["evaluation_ref"]["kind"] == "scientist.decision_validity_evaluation"
        assert body["lifecycle"]["events"] == []
        assert body["lifecycle"]["transitions"] == []
        assert body["lifecycle"]["scheduled_jobs"] == []
        assert body["lifecycle"]["reissue_candidates"] == []

    def test_get_packet_decision_validity_exposes_pending_reviews(self, runtime_api_env):
        service = DecisionValidityService(FileSystemCAS(runtime_api_env["cas_root"]))
        service.mark_packet_trigger(
            packet_ref=runtime_api_env["decision_packet_artifact_id"],
            trigger=DecisionTriggerRecord(
                trigger_type=DecisionTriggerType.CONTEXT_PROFILE_DRIFT,
                status=DecisionValidityStatus.REQUIRES_HUMAN_REVIEW,
                reason="target_applicability_changed",
            ),
        )

        client = runtime_api_env["client"]
        response = client.get(
            "/api/v1/control/decision-packets/"
            f"{runtime_api_env['decision_packet_artifact_id']}/decision-validity"
        )
        assert response.status_code == 200
        body = response.json()
        assert (
            body["decision_packet_ref"]["artifact_id"]
            == runtime_api_env["decision_packet_artifact_id"]
        )
        assert body["status"] == "requires_human_review"
        assert body["review_required"] is True
        assert body["lifecycle"]["events"][0]["trigger_type"] == "context_profile_drift"
        assert body["lifecycle"]["pending_reviews"][0]["reason"] == "target_applicability_changed"
        assert body["lifecycle"]["transitions"][-1]["current_status"] == "requires_human_review"

    def test_decision_validity_exports_bind_shared_replay_contract(
        self,
        runtime_api_env,
    ):
        client = runtime_api_env["client"]
        run_id = runtime_api_env["core_run_id"]
        path = f"/api/v1/control/runs/{run_id}/decision-validity"

        first = client.get(path)

        assert first.status_code == 200
        projection_hash = first.headers["x-policyos-export-projection-hash"]
        assert projection_hash.startswith("sha256:")
        assert first.headers["x-policyos-export-stable-address"] == path
        assert first.headers["x-policyos-export-as-of"]

        replay = client.get(path, params={"export_projection_hash": projection_hash})
        mismatch = client.get(
            path,
            params={"export_projection_hash": "sha256:" + "0" * 64},
        )

        assert replay.status_code == 200
        assert replay.headers["x-policyos-export-projection-hash"] == projection_hash
        assert mismatch.status_code == 409
        assert mismatch.json()["code"] == "export_replay_pin_mismatch"

    def test_source_invalidation_marks_published_decision_stale_and_exposes_lifecycle_status(
        self,
        runtime_api_env,
    ):
        client, cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ADMIN,
            case_id="decision-validity-source-invalidation",
        )
        packet_ref = _register_lifecycle_decision_packet(
            runtime_api_env,
            dependency_kind=DecisionDependencyKind.SOURCE,
            dependency_key="source::gazette::2026",
            lineage_key="lineage::source-invalidation",
        )
        _align_secure_artifact_ownership(
            runtime_api_env,
            client=client,
            cell_id=cell_id,
            artifact_ids=(packet_ref,),
        )

        with client:
            response = client.post(
                "/api/v1/control/decision-validity/events",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "trigger_type": "source_invalidation",
                    "status": "stale",
                    "reason": "gazette_source_superseded",
                    "dependency_keys": ["source::gazette::2026"],
                    "source_ref": "source://gazette/2026",
                    "payload": {
                        "invalidation_domain": "source",
                        "new_evidence_refs": [_sha("c")],
                        "change_reason": "official gazette issued a corrected publication",
                    },
                },
            )

            assert response.status_code == 200
            assert response.json()["affected_statuses"] == {"stale": 1}

            summary = client.get(
                f"/api/v1/control/decision-packets/{packet_ref}/decision-validity",
                headers=headers,
            )

        assert summary.status_code == 200
        body = summary.json()
        assert body["status"] == "stale"
        assert body["lifecycle_status"] == "stale"
        assert body["recommended_action"] == "refresh_decision"
        assert body["lifecycle"]["events"][0]["trigger_type"] == "source_invalidation"
        assert body["lifecycle"]["transitions"][-1]["current_status"] == "stale"

    def test_verified_institutional_intake_route_applies_signed_harm(
        self, tmp_path, pytestconfig, monkeypatch
    ):
        from datetime import timedelta
        from pathlib import Path

        from polisyos.core.artifacts.manifest import (
            ArtifactTenantContextInfo,
            SchemaInfo,
        )
        from polisyos.core.artifacts.store import PutOptions
        from polisyos.core.run.context import RunContext
        from polisyos.core.security.tenant_context import tenant_scope
        from polisyos.runtime.http.container import RuntimeContainerOverrides
        from polisyos.runtime.quality.institutional_event_intake import (
            InstitutionalEventScope,
            InstitutionalHarmSignal,
            read_institutional_event_intake,
        )
        from tests._helpers.institutional_event_intake import (
            EVENT_FIXTURE_START,
            InstitutionalIntakeFixture,
        )
        from tests._helpers.runtime_http import (
            _finalize_fixture_run,
            build_runtime_api_env_with_fixture_catalog,
            close_runtime_api_env,
        )

        class _TestTrustedReader:
            def __init__(self):
                self.store = None
                self.bound_ref = None
                self.trust = None

            def read_verified_intake(self, result_ref):
                if self.store is None or self.bound_ref != result_ref or self.trust is None:
                    raise ValueError("fixture_intake_trust_not_bound")
                return read_institutional_event_intake(self.store, result_ref, trust=self.trust)

        reader = _TestTrustedReader()
        env = build_runtime_api_env_with_fixture_catalog(
            tmp_path / "signed-institutional-intake",
            app_kwargs={"repo_root": Path(pytestconfig.rootpath).resolve(strict=True)},
            monkeypatch=monkeypatch,
            include_test_client=True,
        )
        try:
            tenant_id = env["tenant_a"]
            runtime_config = env["app"].state.runtime_container.config
            client, cell, provider = _build_secure_client(
                env,
                opa_client=_AllowOPA(),
                claims_by_token={},
                raise_server_exceptions=False,
                repo_root=runtime_config.repo_root,
                catalog_source_selection=runtime_config.catalog_source_selection,
                container_overrides=RuntimeContainerOverrides(
                    institutional_event_intake_reader=reader
                ),
            )
            cell_id = cell.cell_id
            bearer = _fixture_bearer("control-institutional-intake-http")
            provider.put_claim(
                bearer,
                _claims(
                    tenant_id=env["tenant_a"],
                    cell_id=cell_id,
                    jti="jwt-control-institutional-intake-http",
                    roles=frozenset({PolicyOSRole.ADMIN}),
                ),
            )
            headers = {
                "Authorization": f"Bearer {bearer}",
                "X-Tenant-ID": env["tenant_a"],
            }
            container = client.app.state.runtime_container
            store = container.runtime_api_context.store
            tenant_store = store.for_tenant(tenant_id, cell_id)
            policy_ref = tenant_store.put_json(
                {"policy_id": "institutional-intake-policy"},
                PutOptions(
                    kind="ir.policy_spec",
                    media_type="application/json",
                    schema=SchemaInfo(name="polisyos.ir.PolicySpec", version="1.0"),
                    tenant_context=ArtifactTenantContextInfo(
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                    ),
                ),
                return_selected_profile=True,
            )
            dependency_key = f"policy_spec:{policy_ref.artifact_id}"
            envelope = DecisionValidityEnvelope(
                schema_version="1.2",
                decision_lineage_key="lineage::institutional-intake-http",
                policy_fingerprint="institutional-intake-http-fingerprint",
                policy_ref=policy_ref,
                normative_basis=DecisionBasisSection(
                    dependencies=[
                        DecisionDependencyRef(
                            kind=DecisionDependencyKind.POLICY_SPEC,
                            key=dependency_key,
                            artifact_id=str(policy_ref.artifact_id),
                        )
                    ]
                ),
            )
            packet_ref = tenant_store.put_json(
                {
                    "run_id": "run_institutional_intake_http",
                    "policy_id": "institutional-intake-policy",
                    "decision_validity_envelope": envelope.model_dump(mode="json"),
                },
                PutOptions(
                    kind="scientist.decision_packet",
                    media_type="application/json",
                    schema=SchemaInfo(name="polisyos.scientist.DecisionPacket", version="3.4"),
                    tenant_context=ArtifactTenantContextInfo(
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                    ),
                ),
                return_selected_profile=True,
            )
            scope = InstitutionalEventScope(
                tenant_id=tenant_id,
                cell_id=cell_id,
                case_id="district-access",
                policy_ref=policy_ref,
                action_id="serve-residents",
                jurisdiction="test-jurisdiction",
                territory="north",
                population="residents",
                purpose="institutional-evidence",
                recipient="district-reviewer",
            )
            fixture = InstitutionalIntakeFixture(tenant_store, scope)
            source = fixture.add_source(
                "health-authority-http",
                permissions=("harm_signal",),
                harm_review_owner_id="district-safety-reviewer",
            )
            source.record(
                InstitutionalHarmSignal(
                    signal_id="signal-http",
                    severity="serious",
                    concern_code="adverse-event-cluster",
                    response_owner_id="district-safety-reviewer",
                    review_by=EVENT_FIXTURE_START + timedelta(days=1),
                ),
                received_at=EVENT_FIXTURE_START + timedelta(hours=1),
            )
            known_at = EVENT_FIXTURE_START + timedelta(hours=8)
            source.seal(known_at)
            intake_ref, reader.trust = fixture.publish(known_at)
            reader.store = tenant_store
            reader.bound_ref = intake_ref

            run_id = "run_institutional_intake_http"
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                run = RunContext.start(
                    store=store,
                    registry_bundle=env["registry_bundle_ref"],
                    run_id=run_id,
                    run_dir=Path(env["cas_root"]) / "runs" / run_id,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                )
                run.add_output(packet_ref)
                _finalize_fixture_run(
                    run,
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                    status="completed",
                )
                container.runtime_api_context.run_index.refresh(force=True)
                container.decision_validity_service.register_decision_packet(
                    packet_ref=str(packet_ref.artifact_id),
                    envelope=envelope,
                    baseline=DecisionValidityEvaluation(
                        decision_lineage_key=envelope.decision_lineage_key,
                        status=DecisionValidityStatus.ACTIVE,
                        dependency_keys=envelope.dependency_keys(),
                    ),
                    selected_packet_ref=packet_ref,
                )
            assert container.runtime_api_context.run_index.get_artifact_tenants(
                str(packet_ref.artifact_id)
            ) == frozenset({tenant_id})

            path = (
                "/api/v1/control/decision-validity/packets/"
                f"{packet_ref.artifact_id}/institutional-intakes"
            )
            payload = {
                "packet_ref": str(packet_ref.artifact_id),
                "intake_result_ref": intake_ref.model_dump(mode="json"),
            }
            with client:
                assert (
                    container.decision_validity_service._institutional_event_intake_reader is reader
                )
                first = client.post(
                    path,
                    headers=_with_fresh_step_up(client, headers),
                    json=payload,
                )
                second = client.post(
                    path,
                    headers=_with_fresh_step_up(client, headers),
                    json=payload,
                )
                with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                    summary = container.decision_validity_service.get_summary(
                        str(packet_ref.artifact_id), force=True
                    )
            assert first.status_code == 200, first.text
            assert second.status_code == 200, second.text
            assert first.json()[0]["status"] == "requires_human_review"
            events = summary["lifecycle"]["events"]
            assert summary["status"] == "requires_human_review"
            assert len(events) == 1
            assert len({event["event_id"] for event in events}) == len(events)
        finally:
            close_runtime_api_env(env)

    def test_institutional_intake_route_refuses_unindexed_packet(self, runtime_api_env):
        client, _, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ADMIN,
            case_id="institutional-intake-unindexed",
        )
        packet_ref = "sha256:" + "a" * 64
        intake_ref = {
            "artifact_id": "sha256:" + "b" * 64,
            "kind": "runtime.quality.institutional_event_intake",
            "media_type": "application/json",
            "manifest_profile_sha256": "sha256:" + "c" * 64,
        }

        with client:
            response = client.post(
                f"/api/v1/control/decision-validity/packets/{packet_ref}/institutional-intakes",
                headers=_with_fresh_step_up(client, headers),
                json={"packet_ref": packet_ref, "intake_result_ref": intake_ref},
            )

        assert response.status_code == 403
        assert response.json()["code"] == "artifact_tenant_unscoped"

    def test_norm_invalidation_can_withdraw_published_decision(self, runtime_api_env):
        client, cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ADMIN,
            case_id="decision-validity-norm-invalidation",
        )
        packet_ref = _register_lifecycle_decision_packet(
            runtime_api_env,
            dependency_kind=DecisionDependencyKind.NORM_PACK,
            dependency_key="norm::msme-tax::2026",
            lineage_key="lineage::norm-withdrawal",
        )
        _align_secure_artifact_ownership(
            runtime_api_env,
            client=client,
            cell_id=cell_id,
            artifact_ids=(packet_ref,),
        )

        with client:
            response = client.post(
                "/api/v1/control/decision-validity/events",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "trigger_type": "norm_invalidation",
                    "status": "withdrawn",
                    "reason": "enabling_norm_withdrawn",
                    "dependency_keys": ["norm::msme-tax::2026"],
                    "source_ref": "law://ua/msme-tax/2026/withdrawal",
                    "payload": {
                        "invalidation_domain": "norm",
                        "withdrawal_record_ref": _sha("d"),
                    },
                },
            )

            assert response.status_code == 200
            assert response.json()["affected_statuses"] == {"withdrawn": 1}

            summary = client.get(
                f"/api/v1/control/decision-packets/{packet_ref}/decision-validity",
                headers=headers,
            )

        assert summary.status_code == 200
        body = summary.json()
        assert body["status"] == "withdrawn"
        assert body["lifecycle_status"] == "withdrawn"
        assert body["recommended_action"] == "record_withdrawal"
        assert body["review_required"] is True
        assert body["lifecycle"]["transitions"][-1]["current_status"] == "withdrawn"

    @pytest.mark.parametrize(
        (
            "dependency_kind",
            "dependency_key",
            "trigger_type",
            "status",
            "expected_action",
        ),
        [
            (
                DecisionDependencyKind.DATA_SNAPSHOT,
                "data::msme-panel::2026",
                "data_invalidation",
                "stale",
                "refresh_decision",
            ),
            (
                DecisionDependencyKind.QUALITY_REPORT,
                "metric::msme_survival_rate",
                "metric_invalidation",
                "review_required",
                "human_review",
            ),
            (
                DecisionDependencyKind.ECONOMETRIC_EVIDENCE,
                "model::survival-effect-v2",
                "model_invalidation",
                "superseded",
                "review_superseded",
            ),
            (
                DecisionDependencyKind.NORMATIVE_ARBITRATION,
                "conflict::eligibility-budget-2026",
                "conflict_invalidation",
                "review_required",
                "human_review",
            ),
        ],
    )
    def test_invalidation_domains_update_lifecycle_status(
        self,
        runtime_api_env,
        dependency_kind,
        dependency_key,
        trigger_type,
        status,
        expected_action,
    ):
        client, cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ADMIN,
            case_id=f"decision-validity-{trigger_type}",
        )
        packet_ref = _register_lifecycle_decision_packet(
            runtime_api_env,
            dependency_kind=dependency_kind,
            dependency_key=dependency_key,
            lineage_key=f"lineage::{trigger_type}",
        )
        _align_secure_artifact_ownership(
            runtime_api_env,
            client=client,
            cell_id=cell_id,
            artifact_ids=(packet_ref,),
        )

        with client:
            response = client.post(
                "/api/v1/control/decision-validity/events",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "trigger_type": trigger_type,
                    "status": status,
                    "reason": f"{trigger_type}_fixture",
                    "dependency_keys": [dependency_key],
                    "source_ref": f"decision-validity://{trigger_type}",
                    "payload": {
                        "invalidation_domain": trigger_type.removesuffix("_invalidation"),
                        "new_evidence_refs": [_sha("6")],
                        "change_reason": f"{trigger_type} changed the decision basis",
                    },
                },
            )

            assert response.status_code == 200
            assert response.json()["affected_statuses"] == {status: 1}

            summary = client.get(
                f"/api/v1/control/decision-packets/{packet_ref}/decision-validity",
                headers=headers,
            )

        assert summary.status_code == 200
        body = summary.json()
        assert body["status"] == status
        assert body["lifecycle_status"] == status
        assert body["recommended_action"] == expected_action
        assert body["lifecycle"]["events"][0]["trigger_type"] == trigger_type
        assert body["lifecycle"]["transitions"][-1]["current_status"] == status

    def test_reissue_packet_includes_scorecard_new_evidence_and_change_reason(
        self,
        runtime_api_env,
        tmp_path,
    ):
        original_scorecard_ref = _persist_scorecard(
            runtime_api_env,
            _production_approval_scorecard(
                run_id=runtime_api_env["core_run_id"],
                evidence_bundle_path=str(tmp_path / "quality-evidence"),
            ),
        )
        packet_ref = _artifact_ref(
            runtime_api_env["decision_packet_artifact_id"],
            kind="scientist.decision_packet",
        )
        ledger_ref = _artifact_ref(_sha("e"), kind="scientist.claim_ledger")
        monitor_event_ref = _artifact_ref(_sha("f"), kind="scientist.governance_monitor_event")
        new_packet_ref = _artifact_ref(_sha("1"), kind="scientist.decision_packet")
        new_ledger_ref = _artifact_ref(_sha("2"), kind="scientist.claim_ledger")
        evidence_refs = [
            _artifact_ref(_sha("3"), kind="fabric.evidence_bundle"),
            _artifact_ref(_sha("4"), kind="lex.normpack"),
        ]

        packet = build_reissue_packet(
            original_decision_packet_ref=packet_ref,
            original_claim_ledger_ref=ledger_ref,
            status=ContinuousDecisionValidityStatus.REISSUED,
            reason="published decision reissued after source correction",
            monitor_event_refs=[monitor_event_ref],
            new_decision_packet_ref=new_packet_ref,
            new_claim_ledger_ref=new_ledger_ref,
            original_scorecard_ref=_artifact_ref(
                original_scorecard_ref,
                kind="runtime.quality_scorecard",
            ),
            new_evidence_refs=evidence_refs,
            change_reason="official gazette correction changed the governing evidence",
        )

        assert str(packet.original_scorecard_ref.artifact_id) == original_scorecard_ref
        assert packet.new_evidence_refs == evidence_refs
        assert packet.change_reason == (
            "official gazette correction changed the governing evidence"
        )


class TestLaunchNlRun:
    def test_explicit_null_memory_temporal_request_keeps_v3_and_exact_raw_body_proof(
        self, runtime_api_env
    ):
        import hashlib

        from polisyos.core.security import reset_current_access_scope, set_current_access_scope
        from polisyos.core.security.access_scope import AccessScope

        client = runtime_api_env["client"]
        service = runtime_api_env["app"].state._control_service
        request_body = (
            b'{"request":"Record this requested cursor only.",'
            b'"llm_model":"simulated-qwen",'
            b'"temporal_scope":{"valid_at":"2026-01-01T00:00:00Z",'
            b'"tx_at":null,"scenario_id":"requested-scenario"},'
            b'"memory_use_intent":null}'
        )

        response = client.post(
            "/api/v1/control/runs/nl",
            headers={
                "Idempotency-Key": "nl-explicit-null-memory-temporal-v3-20261201",
                "Content-Type": "application/json",
            },
            content=request_body,
        )

        assert response.status_code == 200
        response_body = response.json()
        job = service._control_store.get_job(response_body["job_id"])
        assert job is not None
        tenant_id = str(runtime_api_env["tenant_a"])
        cell_id = str(runtime_api_env["cell_a"])
        reader_claims = _claims(
            tenant_id=tenant_id,
            cell_id=cell_id,
            jti="nl-explicit-null-memory-reader",
            roles=frozenset({PolicyOSRole.ADMIN}),
        )
        scope_token = set_current_access_scope(AccessScope.from_user_claims(reader_claims))
        try:
            with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
                payload = service._load_control_nl_job_payload(job)
        finally:
            reset_current_access_scope(scope_token)
        snapshot = payload["nl_request_snapshot"]
        receipt = payload["nl_authorization_receipt"]

        assert snapshot["schema_version"] == "polisyos.runtime.control_nl_request_snapshot.v3"
        assert snapshot["request"]["temporal_scope"] == {
            "valid_at": "2026-01-01T00:00:00Z",
            "tx_at": None,
            "scenario_id": "requested-scenario",
        }
        assert "memory_use_intent" not in snapshot["request"]
        assert "memory_use_intent" not in payload
        assert receipt["resource"]["body_sha256"] == (
            "sha256:" + hashlib.sha256(request_body).hexdigest()
        )

    def test_memory_use_intent_requires_the_exact_user_scoped_launch_proof(self) -> None:
        from polisyos.core.security.access_scope import AccessScope
        from polisyos.runtime.http.errors import RuntimeHTTPError
        from polisyos.runtime.http.routes.control import _require_memory_use_user
        from tests.unit.runtime.http.control_service_test_support import (
            bound_nl_authorization_proof,
        )

        claims = _claims(
            tenant_id="tenant-memory-user",
            cell_id="cell-memory-user",
            jti="jwt-memory-user",
            roles=frozenset({PolicyOSRole.ADMIN}),
        )
        body = NaturalLanguageRunRequest(
            request="Use applicable history as advisory guidance for this run.",
            llm_models=["gpt-4o"],
            memory_use_intent="advisory_run_memory.v1",
        )
        proof = bound_nl_authorization_proof(claims, body)
        principal = RuntimePrincipal.from_user_claims(claims)
        request = SimpleNamespace(
            state=SimpleNamespace(
                authz_effective_scope=AccessScope.from_user_claims(claims),
                action_permission_verification=proof,
            )
        )

        _require_memory_use_user(
            request,
            principal=principal,
            bound_permission=proof,
        )

        service_scope = AccessScope.for_service(
            tenant_id=claims.tenant_id,
            cell_id=claims.cell_id,
            spiffe_id="spiffe://policyos/memory-worker",
        )
        service_principal = RuntimePrincipal.from_access_scope(service_scope)
        service_identity = SimpleNamespace(
            sub=service_principal.subject,
            tenant_id=service_scope.tenant_id,
            cell_id=service_scope.cell_id,
            jti="jwt-memory-service",
            roles=service_scope.roles,
        )
        service_proof = bound_nl_authorization_proof(service_identity, body)
        request.state.authz_effective_scope = service_scope
        request.state.action_permission_verification = service_proof

        with pytest.raises(RuntimeHTTPError) as exc_info:
            _require_memory_use_user(
                request,
                principal=service_principal,
                bound_permission=service_proof,
            )

        assert exc_info.value.code == "action_permission_denied"

    def test_launch_nl_run_without_model_is_typed_refusal(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-7b1f5dd274c646eb8399c8a3e4c6ea10"},
            json={
                "request": "Analyze minimum wage impact on small businesses",
                "domain_hint": "fiscal",
                "max_iterations": 2,
            },
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["code"] == "llm_model_unconfigured"

    def test_launch_nl_run_accepts_real_core_data_snapshot_and_refuses_wrong_schema(
        self, runtime_api_env
    ) -> None:
        """Ordinary NL admission consumes the selected schema emitted by Fabric."""
        from datetime import UTC, datetime

        from polisyos.core.artifacts.manifest import SchemaInfo
        from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
        from polisyos.core.canon import CanonSpec, from_canonical_bytes
        from polisyos.core.contracts.fabric import (
            DataSnapshot,
            DataViewRequestRef,
        )
        from polisyos.core.security.tenant_context import tenant_scope
        from polisyos.ir.connectors import (
            DataVersion,
            FetchResult,
            QualityTier,
            VersionStrategy,
        )
        from polisyos.ir.model_layer.queries import DataViewRequest
        from polisyos.scientist.adapters.fabric_bridge import DefaultFabricPort

        client = runtime_api_env["client"]
        service = runtime_api_env["app"].state._control_service
        store = service._artifact_store
        now = datetime.now(UTC)

        def fetch_data(*, dataset_id, connector_id=None, constraints=None, registry=None):
            del connector_id, constraints, registry
            assert dataset_id == "policy_inputs"
            return FetchResult(
                data=[{"value": 1.0}],
                row_count=1,
                schema_id="policy_inputs",
                schema_version="1.0",
                version=DataVersion(
                    strategy=VersionStrategy.TIMESTAMP,
                    value=now.isoformat(),
                    timestamp=now,
                ),
                fetched_at=now,
                source_updated_at=now,
                completeness=1.0,
                quality_tier=QualityTier.SILVER,
                quality_flags=frozenset(),
                bytes_transferred=16,
            )

        with tenant_scope(
            None,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=runtime_api_env["cell_a"],
        ):
            request_ref = store.put_json(
                DataViewRequest(
                    schema_version="1.0",
                    request_id="nl-core-data-snapshot-actual",
                    view_type="table",
                    metrics=["policy_inputs"],
                ),
                ArtifactWriteOptions(
                    kind="ir.data_view_request",
                    media_type="application/json",
                    schema=SchemaInfo(name="polisyos.ir.DataViewRequest", version="1.0"),
                ),
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )
            snapshot_ref = DefaultFabricPort(fetch_data=fetch_data).snapshot(
                store,
                DataViewRequestRef.model_validate(request_ref.model_dump(mode="python")),
            )
            snapshot = DataSnapshot.model_validate(
                from_canonical_bytes(store.get_bytes(snapshot_ref))
            )
            snapshot_manifest = store.get_manifest(snapshot_ref)
            assert snapshot_manifest.artifact_schema == SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version="0.3.0",
            )

            wrong_schema_ref = store.put_json(
                snapshot,
                ArtifactWriteOptions(
                    kind="fabric.data_snapshot",
                    media_type="application/json",
                    schema=SchemaInfo(name="fabric.data_snapshot.v1", version="1.0"),
                    inputs=list(snapshot_manifest.inputs),
                ),
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )

        service._worker.stop()
        response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "nl-core-data-snapshot-actual"},
            json={
                "request": "Review the supplied policy evidence.",
                "llm_model": "simulated-qwen",
                "data_source": {"data_snapshot_ref": snapshot_ref.model_dump(mode="json")},
            },
        )
        assert response.status_code == 200, response.text
        job_id = response.json()["job_id"]
        assert client.get(f"/api/v1/control/jobs/{job_id}").status_code == 200

        refused = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "nl-core-data-snapshot-wrong-schema"},
            json={
                "request": "Review the supplied policy evidence.",
                "llm_model": "simulated-qwen",
                "data_source": {"data_snapshot_ref": wrong_schema_ref.model_dump(mode="json")},
            },
        )
        assert refused.status_code == 422
        assert refused.json()["code"] == "nl_data_snapshot_not_admitted"

        malformed_profile_ref = snapshot_ref.model_copy(
            update={"manifest_profile_sha256": "sha256:" + "0" * 64}
        )
        malformed_profile = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "nl-core-data-snapshot-malformed-profile"},
            json={
                "request": "Review the supplied policy evidence.",
                "llm_model": "simulated-qwen",
                "data_source": {"data_snapshot_ref": malformed_profile_ref.model_dump(mode="json")},
            },
        )
        assert malformed_profile.status_code == 422
        assert malformed_profile.json()["code"] == "nl_data_snapshot_not_admitted", (
            malformed_profile.text
        )

    def test_launch_nl_run_with_llm_model(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-699bbbda47674e4da9b7986d59b6c7ed"},
            json={
                "request": "Study healthcare policy effects",
                "llm_model": "claude-sonnet-4-5-20250929",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "accepted"
        assert body["job_id"]
        assert "claude-sonnet" in body["message"]

    def test_launch_nl_run_refuses_unorchestrated_model_comparison(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-e1ebfd9a50d6462fb2d6d25a126d805f"},
            json={
                "request": "Compare multiple model variants on the same task",
                "llm_models": ["gpt-5-mini", "claude-sonnet-4-5-20250929"],
                "max_parallel_models": 2,
                "run_budget_usd": 2.0,
                "per_model_budget_usd": 1.0,
            },
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["code"] == "llm_multi_profile_comparison_not_orchestrated"
        assert "job_id" not in resp.json()

    def test_launch_nl_run_accepts_execution_plan_payload(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-0a2c7df77cc64143b51e1a4fecaf27aa"},
            json={
                "request": "Plan-first NL cycle",
                "llm_model": "simulated-qwen",
                "execution_plan": {
                    "plan_id": "plan_contract_test",
                    "schema_version": "1.0",
                    "data_needs": [{"metric": "macro.gdp"}],
                    "method_dag": [],
                    "method_edges": [],
                    "params": {},
                    "budgets": {"max_iterations": 2},
                    "stop_criteria": {
                        "min_delta_improvement": 0.01,
                        "max_no_delta_iterations": 1,
                    },
                    "governance_constraints": [],
                    "expected_outputs": [],
                },
                "stop_criteria": {"max_no_delta_iterations": 1},
                "governance_constraints": [{"constraint_id": "g1", "kind": "policy"}],
                "expected_outputs": [{"output_id": "o1", "metric_id": "macro.gdp"}],
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "accepted"
        assert body["job_id"]

    def test_launch_nl_run_invalid_parallel_models_returns_422(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-20e864dbd3cc407e97353994cab351ef"},
            json={
                "request": "Invalid max_parallel_models value",
                "llm_models": ["gpt-5-mini", "claude-sonnet-4-5-20250929"],
                "max_parallel_models": 0,
            },
        )
        assert resp.status_code == 422

    def test_launch_nl_run_empty_request_returns_422(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": "test-r216-c20360dbce0b4389a786a947e0c61a31"},
            json={"request": ""},
        )
        assert resp.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.parametrize("preflight_status", ["failed", "unknown", "complete_without_event"])
    async def test_launch_nl_run_research_preflight_preserves_refusal_or_unresolved_owner(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path,
        preflight_status: str,
    ):
        from polisyos.runtime.http.execution_policy import RuntimePrincipal
        from polisyos.scientist.orchestration.engine.budget import BudgetState
        from polisyos.scientist.orchestration.engine.budget_ledger import (
            BudgetLedgerProducerRunBinding,
            FileBudgetLedger,
        )
        from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware
        from tests.unit.runtime.http.control_service_test_support import (
            bound_nl_authorization_proof,
        )
        from tests.unit.runtime.http.test_control_service_di import _fixture_claims

        monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
        # Admit the in-process fixture without authorizing a live provider operation.
        # The fake below supplies only negative or unresolved producer observations.
        monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
        execute_called = False
        preflight_inputs: dict[str, object] = {}
        preflight_calls: list[dict[str, object]] = []
        attempt_ids: list[str] = []
        settlement_store = BudgetMiddleware(
            BudgetState(),
            ledger=FileBudgetLedger(tmp_path / "preflight-ledger.json"),
        )

        async def _red_preflight(**kwargs):
            preflight_calls.append(dict(kwargs))
            preflight_inputs.update(kwargs)
            assert kwargs["producer_settlement_store"] is settlement_store
            assert kwargs["require_producer_settlement"] is True
            assert (
                kwargs["producer_budget_key"] == f"nl-run:{kwargs['producer_run_binding'].run_id}"
            )
            assert type(kwargs["producer_run_binding"]) is BudgetLedgerProducerRunBinding
            reported_status = "failed" if preflight_status != "unknown" else "unknown"
            completion_observation = {
                "failed": "not_started",
                "unknown": "unavailable",
                "complete_without_event": "complete",
            }[preflight_status]
            return ProviderPreflightReport(
                status=reported_status,
                producer_completion_observation=completion_observation,
                provider="gonka_proxy",
                base_url="https://proxy.gonka.gg/v1",
                models=["missing-model"],
                checks=[],
                retryable=False,
                failure={
                    "code": (
                        "llm_provider_preflight_settlement_unknown"
                        if preflight_status == "unknown"
                        else "llm_provider_preflight_failed"
                    ),
                    "layer": "llm_gateway",
                    "phase": "provider_preflight",
                    "message": (
                        "Producer settlement is unknown."
                        if preflight_status == "unknown"
                        else "missing-model not returned by /v1/models"
                    ),
                    "retryable": False,
                    "model": "missing-model",
                    "provider": "gonka_proxy",
                    "next_action": (
                        "Reconcile the producer event before retrying."
                        if preflight_status == "unknown"
                        else "Check provider credentials and model configuration."
                    ),
                },
            )

        def _execute(*_args, **_kwargs):
            nonlocal execute_called
            execute_called = True

        monkeypatch.setattr(
            "polisyos.runtime.http.services.control.run_lifecycle.run_provider_preflight",
            _red_preflight,
        )
        monkeypatch.setattr(ControlPlaneService, "_execute_nl_pipeline", _execute)

        registry = type(
            "_Registry",
            (),
            {
                "query_entries": lambda self, *args, **kwargs: [],
                "get": lambda self, profile_id: None,
                "list_all": lambda self: [],
                "list_by_family": lambda self, connector_family: [],
            },
        )()
        service = ControlPlaneService(
            cas_root=tmp_path / "cas",
            core_runs_root=tmp_path / "runs",
            policy_resolver=RuntimeExecutionPolicyResolver(
                default_profile="dev",
                worker_backend="external",
                state_store_backend="sqlite",
                sqlite_path=str(tmp_path / "control.sqlite3"),
                postgres_dsn=None,
            ),
            registry_providers=ControlRegistryProviders(
                connectors=registry,
                source_profiles=registry,
                binding_profiles=registry,
                model_profiles=registry,
            ),
            llm_producer_settlement_store=settlement_store,
        )
        try:
            request = NaturalLanguageRunRequest(
                request="Evaluate Ukraine MSME support.",
                execution_profile="research",
                llm_models=["missing-model"],
                policy_flags={"allow_mock_fallback": False},
            )
            claims = _fixture_claims()
            principal = RuntimePrincipal.from_user_claims(claims)
            authorization_proof = bound_nl_authorization_proof(claims, request)
            from polisyos.runtime.http.errors import RuntimeHTTPError

            with pytest.raises(RuntimeHTTPError) as missing_key_error:
                await service.launch_nl_run(
                    request,
                    request_id="req-preflight-no-idempotency-key",
                    principal=principal,
                    authorization_proof=authorization_proof,
                    on_pre_admission_attempt=attempt_ids.append,
                )
            assert missing_key_error.value.code == (
                "control_pre_admission_idempotency_key_required"
            )
            assert preflight_calls == []
            if preflight_status == "failed":
                response = await service.launch_nl_run(
                    request,
                    request_id="req-red-preflight",
                    principal=principal,
                    authorization_proof=authorization_proof,
                    idempotency_key="stable-preflight-retry",
                    on_pre_admission_attempt=attempt_ids.append,
                )
                replay_response = await service.launch_nl_run(
                    request,
                    request_id="req-red-preflight-retry",
                    principal=principal,
                    authorization_proof=authorization_proof,
                    idempotency_key="stable-preflight-retry",
                    on_pre_admission_attempt=attempt_ids.append,
                )
            else:
                with pytest.raises(RuntimeHTTPError) as unresolved_first:
                    await service.launch_nl_run(
                        request,
                        request_id="req-red-preflight",
                        principal=principal,
                        authorization_proof=authorization_proof,
                        idempotency_key="stable-preflight-retry",
                        on_pre_admission_attempt=attempt_ids.append,
                    )
                with pytest.raises(RuntimeHTTPError) as unresolved_retry:
                    await service.launch_nl_run(
                        request,
                        request_id="req-red-preflight-retry",
                        principal=principal,
                        authorization_proof=authorization_proof,
                        idempotency_key="stable-preflight-retry",
                        on_pre_admission_attempt=attempt_ids.append,
                    )
                assert unresolved_first.value.code == "control_pre_admission_attempt_unresolved"
                assert unresolved_retry.value.code == "control_pre_admission_attempt_unresolved"
                response = None
                replay_response = None
            attempt_status = service.get_pre_admission_attempt_status(
                attempt_ids[0], request_id="req-attempt-history", principal=principal
            )
            attempt_record = service._control_store.get_pre_admission_attempt(attempt_ids[0])
            from polisyos.runtime.http.errors import RuntimeHTTPError

            other_principal = RuntimePrincipal(
                subject="other-actor",
                authenticated=True,
                tenant_id=principal.tenant_id,
                cell_id=principal.cell_id,
                roles=principal.roles,
            )
            with pytest.raises(RuntimeHTTPError):
                service.get_pre_admission_attempt_status(
                    attempt_ids[0],
                    request_id="req-other-actor",
                    principal=other_principal,
                )
            record = (
                service._control_store.get_job(attempt_status.job_id)
                if attempt_status.job_id is not None
                else None
            )
        finally:
            service.close()

        assert attempt_ids == [attempt_ids[0], attempt_ids[0]]
        assert len(preflight_calls) == 1
        if preflight_status == "failed":
            assert response is not None and replay_response is not None
            assert response.status == "rejected"
            assert replay_response.status == "rejected"
            assert replay_response.job_id == response.job_id
            assert attempt_status.status == "refused"
            assert [event.event_type for event in attempt_status.history] == ["started", "refused"]
            assert attempt_status.producer_event_ids == []
            assert attempt_status.producer_event_observation == "no_call"
            assert attempt_status.producer_no_call_reason == "provider_preflight_not_started"
            assert (
                attempt_status.history[-1].producer_no_call_reason
                == "provider_preflight_not_started"
            )
            assert attempt_status.failure_code == "provider_preflight_not_started"
        else:
            assert response is None and replay_response is None
            assert attempt_status.status == "failed"
            assert [event.event_type for event in attempt_status.history] == ["started", "failed"]
            assert attempt_status.producer_event_ids == []
            assert attempt_status.producer_event_observation == "unavailable"
            assert attempt_status.failure_code == "provider_preflight_settlement_unavailable"
            if preflight_status == "complete_without_event":
                # A producer self-label without the exact durable event is unresolved.
                producer_rows = preflight_calls[0][
                    "producer_settlement_store"
                ].list_producer_events_for_run_safe(preflight_calls[0]["producer_run_binding"])
                assert producer_rows == ()
        assert execute_called is False
        binding = preflight_inputs["producer_run_binding"]
        # candidate_job_id belongs to the internal durable launch intent; the public
        # response exposes only an admitted job_id. Compare the binding to the
        # durable intent and the DTO's job_id to its persisted projection separately.
        assert attempt_record is not None
        assert binding.run_id == attempt_status.run_id == attempt_record.run_id
        assert binding.control_job_id == attempt_record.candidate_job_id
        assert attempt_record.producer_run_binding == binding.model_dump(mode="json")
        assert attempt_status.job_id == attempt_record.job_id
        assert binding.tenant_id == "tenant-fixture"
        assert binding.cell_id == "cell-fixture"
        assert binding.profile_id == "research"
        if preflight_status == "failed":
            assert record is not None
            assert record.state == "failed"
            assert record.progress["phase"] == "provider_preflight"
            assert record.progress["failure"]["code"] == "llm_provider_preflight_failed"
            assert record.to_response().failure is not None
        else:
            assert record is None

    def test_launch_nl_run_simulation_preflight_skipped_is_durable_refusal(
        self,
        runtime_api_env,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        provider = importlib.import_module(
            "polisyos.scientist.orchestration.llm.provider_verification"
        )
        real_preflight = provider.run_provider_preflight
        observed_reports: list[ProviderPreflightReport] = []
        execute_called = False
        provider_io_calls: list[str] = []

        async def _no_provider_fetch(*_args: object, **_kwargs: object) -> object:
            provider_io_calls.append("fetch_json")
            raise AssertionError("simulation preflight attempted provider I/O")

        def _no_provider_client(*_args: object, **_kwargs: object) -> object:
            provider_io_calls.append("client_factory")
            raise AssertionError("simulation preflight attempted provider I/O")

        async def _observe_real_preflight(**kwargs: object) -> ProviderPreflightReport:
            report = await real_preflight(
                **kwargs,
                fetch_json=_no_provider_fetch,
                client_factory=_no_provider_client,
            )
            observed_reports.append(report)
            return report

        def _execute(*_args: object, **_kwargs: object) -> None:
            nonlocal execute_called
            execute_called = True

        monkeypatch.setenv("POLISYOS_RESEARCH_ALLOW_LOCAL_CONTROL_PLANE", "1")
        monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "true")
        monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "sk-provider-preflight-test-key")
        monkeypatch.setattr(
            "polisyos.runtime.http.services.control.run_lifecycle.run_provider_preflight",
            _observe_real_preflight,
        )
        monkeypatch.setattr(ControlPlaneService, "_execute_nl_pipeline", _execute)

        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ADMIN,
            case_id="nl-simulation-preflight-skip",
        )
        request_body = NaturalLanguageRunRequest(
            request="Evaluate Ukraine MSME support.",
            execution_profile="research",
            llm_models=["gpt-4o"],
            policy_flags={"allow_mock_fallback": False},
        ).model_dump(mode="json", exclude_unset=True)
        assert (
            NaturalLanguageRunRequest.model_validate(request_body).model_dump(
                mode="json", exclude_unset=True
            )
            == request_body
        )
        headers["Idempotency-Key"] = "simulation-preflight-key"
        with client:
            response = client.post(
                "/api/v1/control/runs/nl",
                headers=headers,
                json=request_body,
            )
            assert response.status_code == 200, response.text
            launch = response.json()
            attempt_id = response.headers.get("X-Control-Admission-Attempt-ID")
            assert attempt_id is not None
            attempt_response = client.get(
                f"/api/v1/control/admission-attempts/{attempt_id}",
                headers=headers,
            )
            job_response = client.get(
                f"/api/v1/control/jobs/{launch['job_id']}",
                headers=headers,
            )
            replay_response = client.post(
                "/api/v1/control/runs/nl",
                headers=headers,
                json=request_body,
            )
        assert launch["status"] == "rejected"
        assert launch["job_id"]
        assert len(attempt_id) == 32
        assert attempt_response.status_code == 200, attempt_response.text
        attempt_history = attempt_response.json()
        assert attempt_history["attempt_id"] == attempt_id
        assert attempt_history["status"] == "refused"
        assert [item["event_type"] for item in attempt_history["history"]] == ["started", "refused"]
        assert attempt_history["producer_event_observation"] == "no_call"
        assert attempt_history["producer_no_call_reason"] == "provider_preflight_not_started"
        assert attempt_history["history"][-1]["producer_event_observation"] == "no_call"
        assert (
            attempt_history["history"][-1]["producer_no_call_reason"]
            == "provider_preflight_not_started"
        )
        assert attempt_history["history"][-1]["failure_code"] == "provider_preflight_not_started"
        assert replay_response.status_code == 200
        assert replay_response.json()["job_id"] == launch["job_id"]
        assert len(observed_reports) == 1
        produced = observed_reports[0]
        assert produced.status == "skipped"
        assert produced.producer_completion_observation == "not_started"
        assert produced.checks[0].status == "skipped"
        assert produced.checks[0].details["reason"] == ("POLISYOS_LLM_SIMULATION_MODE is enabled")
        assert provider_io_calls == []
        assert execute_called is False

        assert job_response.status_code == 200, job_response.text
        job = job_response.json()
        assert job["state"] == "failed"
        assert job["failure"]["code"] == "llm_provider_preflight_failed"
        assert job["progress"]["phase"] == "provider_preflight"
        assert job["progress"]["provider_preflight_ref"]
        assert job["progress"]["provider_preflight"] == produced.model_dump(mode="json")
        assert job["progress"]["provider_preflight"]["status"] == "skipped"


class TestDataIngestion:
    def test_ingest_data_accepted(self, runtime_api_env):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="ingest-accepted",
        )
        IngestionResult(datasets_fetched=1)
        with (
            client,
            patch(
                "polisyos.fabric.ingestion.run_connectors_ingestion",
                return_value=None,
            ),
        ):
            resp = client.post(
                "/api/v1/control/data/ingest",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "datasets": [
                        {
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "NY.GDP.MKTP.CD",
                            "filters": {"country": ["USA"]},
                        }
                    ],
                    "source": "test",
                    "license_name": "open",
                },
            )
        assert resp.status_code == 200, resp.text


class TestLexTriggerIntent:
    def test_replay_requires_current_knowledge_trigger_permission(
        self, runtime_api_env, monkeypatch
    ):
        bearer = _fixture_bearer("lex-trigger-intent-current-authorization")
        client, cell, provider = _build_secure_client(
            runtime_api_env,
            opa_client=_AllowOPA(),
            claims_by_token={},
            raise_server_exceptions=False,
        )
        analyst_claims = _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="jwt-lex-trigger-intent-analyst",
            roles=frozenset({PolicyOSRole.ANALYST}),
        )
        provider.put_claim(bearer, analyst_claims)
        headers = {
            "Authorization": f"Bearer {bearer}",
            "X-Tenant-ID": runtime_api_env["tenant_a"],
            "Idempotency-Key": "lex-trigger-http-intent-01",
        }
        enqueue_calls: list[str] = []
        payload = {
            "cards_path": str(runtime_api_env["cas_root"] / "lex-cards.json"),
            "texts_path": str(runtime_api_env["cas_root"] / "lex-texts"),
            "output_dir": str(runtime_api_env["cas_root"] / "lex-output"),
            "stages": {
                "parse": True,
                "structure": False,
                "spo": False,
                "graph": False,
                "embed": False,
            },
        }
        with client:
            service = client.app.state._control_service
            assert service is not None
            original_enqueue = service._enqueue_job

            def track_enqueue(**kwargs):
                enqueue_calls.append(kwargs["job_id"])
                return original_enqueue(**kwargs)

            monkeypatch.setattr(service, "_enqueue_job", track_enqueue)
            missing_key = client.post(
                "/api/v1/control/lex/trigger",
                json=payload,
                headers={
                    "Authorization": headers["Authorization"],
                    "X-Tenant-ID": headers["X-Tenant-ID"],
                },
            )
            first = client.post("/api/v1/control/lex/trigger", json=payload, headers=headers)
            provider.put_claim(
                bearer,
                analyst_claims.model_copy(
                    update={
                        "roles": frozenset({PolicyOSRole.VIEWER}),
                        "jti": "jwt-lex-trigger-intent-viewer",
                    }
                ),
            )
            denied_replay = client.post(
                "/api/v1/control/lex/trigger", json=payload, headers=headers
            )
            provider.put_claim(
                bearer,
                analyst_claims.model_copy(update={"jti": "jwt-lex-trigger-intent-reauthorized"}),
            )
            authorized_replay = client.post(
                "/api/v1/control/lex/trigger", json=payload, headers=headers
            )

        assert missing_key.status_code == 422
        assert first.status_code == authorized_replay.status_code == 200
        assert denied_replay.status_code == 403
        assert authorized_replay.json()["job_id"] == first.json()["job_id"]
        assert authorized_replay.json()["pipeline_id"] == first.json()["pipeline_id"]
        assert authorized_replay.headers.get("X-Idempotent-Replay") is None
        assert authorized_replay.json()["meta"]["request_id"] != first.json()["meta"]["request_id"]
        assert enqueue_calls == [first.json()["job_id"]]

    def test_ingest_data_empty_datasets_returns_422(self, runtime_api_env):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="ingest-empty-datasets",
        )
        with client:
            resp = client.post(
                "/api/v1/control/data/ingest",
                headers=headers,
                json={"datasets": []},
            )
        assert resp.status_code == 400
        assert resp.json()["code"] == "authorization_binding_selector_alternative_required"


class TestConnectorsList:
    def test_list_connectors_returns_list(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/data/connectors")
        assert resp.status_code == 200
        body = resp.json()
        assert "connectors" in body
        assert isinstance(body["connectors"], list)
        assert "meta" in body


class TestConnectorsAvailableProfiles:
    def test_connectors_include_available_profiles(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/data/connectors")
        assert resp.status_code == 200
        body = resp.json()
        for c in body["connectors"]:
            assert "available_profiles" in c
            assert isinstance(c["available_profiles"], list)


def test_list_connectors_and_profiles_are_producer_backed(
    runtime_api_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """List DTOs stay non-evidence; canonical search consumes persisted owner snapshots."""

    control = runtime_api_env["app"].state._control_service
    store = control._artifact_store
    secret = "must-not-enter-source-discovery-cas"  # noqa: S105 - leak sentinel.
    metadata = ConnectorMetadataSpec(
        connector_id="secret_fixture",
        version="1.0.0",
        namespace="worldbank",
        source_name="Secret-bearing fixture connector",
        source_organization="Fixture",
        capabilities=ConnectorCapability.CATALOG_BROWSE.value,
        resilience_config={"api_token": secret},
    )
    connector_entry = SimpleNamespace(
        metadata=metadata,
        capabilities=ConnectorCapability.CATALOG_BROWSE,
        known_datasets=frozenset({"fixture.dataset"}),
        loaded=False,
        last_health_check=None,
    )
    monkeypatch.setattr(
        control._registry_providers.connectors,
        "query_entries",
        lambda *args, **kwargs: (connector_entry,),
    )
    source_profile = SourceProfile(
        profile_id="fixture_source_profile",
        display_name="Fixture source profile",
        description="typed source profile fixture",
        connector_family="worldbank",
        base_url="https://example.test/api",
        source_organization="Fixture",
        estimated_datasets=1,
    )
    profile_registry = control._registry_providers.source_profiles
    monkeypatch.setattr(profile_registry, "list_all", lambda: [source_profile])
    monkeypatch.setattr(
        profile_registry,
        "get",
        lambda profile_id: source_profile if profile_id == source_profile.profile_id else None,
    )
    monkeypatch.setattr(
        profile_registry,
        "list_by_family",
        lambda connector_family: [source_profile]
        if connector_family == source_profile.connector_family
        else [],
    )

    tenant_id = runtime_api_env["tenant_a"]
    cell_id = runtime_api_env["cell_a"]

    def artifacts_of_kind(kind: str) -> tuple[object, ...]:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            return tuple(
                artifact_id
                for artifact_id in store.iter_artifact_ids()
                if store.get_manifest(artifact_id).kind == kind
            )

    with runtime_api_env["client"] as client:
        connectors = client.get("/api/v1/control/data/connectors")
        profiles = client.get("/api/v1/control/data/profiles")

        assert connectors.status_code == profiles.status_code == 200
        assert isinstance(connectors.json()["connectors"], list)
        assert profiles.json()["profiles"]
        assert artifacts_of_kind("fabric.connector_registry_snapshot") == ()
        assert artifacts_of_kind("fabric.source_profile_registry_snapshot") == ()
        assert artifacts_of_kind("runtime.source_profile_owner_receipt") == ()

        response = client.post(
            "/api/v1/control/capabilities/search",
            json={
                "search": {
                    "request_id": "search:source-profile-owner",
                    "query_text": "source profile",
                    "construct_refs": ["source-profile"],
                    "intent": "capability_discovery",
                    "required_layers": ["runtime_registry"],
                    "authority_purpose": "review_capability_candidates",
                    "allowed_modes": ["exact"],
                    "budget": {"match_all": True, "top_k": 1000},
                    "rule_version": "policyos.ds10.discovery.v1",
                },
                "resource_kinds": ["source"],
                "audience": "REVIEWER",
            },
        )
        packet = CapabilityDiscoveryResponse.model_validate(response.json())
        connector_ids = artifacts_of_kind("fabric.connector_registry_snapshot")
        profile_ids = artifacts_of_kind("fabric.source_profile_registry_snapshot")
        receipt_ids = artifacts_of_kind("runtime.source_profile_owner_receipt")
        assert len(connector_ids) == len(profile_ids) == len(receipt_ids) == 1, response.text
        connector_id, profile_id, receipt_id = (
            connector_ids[0],
            profile_ids[0],
            receipt_ids[0],
        )
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            receipt = SourceProfileOwnerReceipt.model_validate_json(store.get_bytes(receipt_id))
            receipt_manifest_inputs = tuple(
                (row.role, str(row.artifact_id)) for row in store.get_manifest(receipt_id).inputs
            )
            connector_snapshot_bytes = store.get_bytes(connector_id)
            connector_snapshot = from_canonical_bytes(connector_snapshot_bytes)
            profile_snapshot = from_canonical_bytes(store.get_bytes(profile_id))
        assert [row["profile_id"] for row in profile_snapshot["profiles"]] == [
            "fixture_source_profile"
        ]

        owner_evidence_ids = frozenset(
            str(artifact_id) for artifact_id in (*connector_ids, *profile_ids, *receipt_ids)
        )
        # An ownerless inventory omits these known records; it cannot prove absence.
        assert owner_evidence_ids.isdisjoint(
            str(artifact_id) for artifact_id in store.iter_artifact_ids()
        )
        with (
            tenant_scope(
                None,
                tenant_id=runtime_api_env["tenant_b"],
                cell_id=cell_id,
            ),
            pytest.raises(ArtifactOwnershipError),
        ):
            store.get_manifest(connector_id)

    assert response.status_code == 200
    assert packet.results
    assert all(item.resource_kind == "source" for item in packet.results)
    assert all(item.discovery_result.state == "discoverable" for item in packet.results)
    assert all(item.execution_result.state == "not_established" for item in packet.results)
    assert all(item.authority_result.state == "bridge_missing" for item in packet.results)
    assert all(item.authoritative_for == () for item in packet.results)
    # Keep assertion output to typed reason codes, not the full candidate frontier.
    frontier_reason_codes = tuple(packet.frontier.incompleteness_reasons)
    assert "source:producer_missing" not in frontier_reason_codes

    assert receipt.connector_snapshot_ref == str(connector_id)
    assert receipt.connector_snapshot_digest == str(connector_id)
    assert receipt.profile_registry_snapshot_ref == str(profile_id)
    assert receipt.profile_registry_snapshot_digest == str(profile_id)
    assert receipt_manifest_inputs == (
        ("connector_registry_snapshot", str(connector_id)),
        ("source_profile_registry_snapshot", str(profile_id)),
    )

    assert secret.encode("utf-8") not in connector_snapshot_bytes
    assert set(connector_snapshot["entries"][0]) == {
        "connector_ref",
        "declared_capabilities",
        "known_datasets",
        "namespace",
        "version",
    }
    assert connector_snapshot["observed_at"] == profile_snapshot["observed_at"]
    connector_namespaces = {row["namespace"] for row in connector_snapshot["entries"]}
    assert {
        row["profile_id"]: row["connector_available"] for row in profile_snapshot["profiles"]
    } == {
        row["profile_id"]: row["connector_family"] in connector_namespaces
        for row in profile_snapshot["profiles"]
    }


class TestSourceProfiles:
    def test_list_profiles_returns_list(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/data/profiles")
        assert resp.status_code == 200
        body = resp.json()
        assert "profiles" in body
        assert isinstance(body["profiles"], list)
        assert "meta" in body

    def test_list_profiles_projects_the_configured_registry(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/data/profiles")
        body = resp.json()
        profile_ids = [p["profile_id"] for p in body["profiles"]]
        source_registry = runtime_api_env[
            "app"
        ].state.runtime_container.control_registry_providers.source_profiles
        configured_ids = [profile.profile_id for profile in source_registry.list_all()]
        assert profile_ids == configured_ids
        assert "worldbank_wdi" in profile_ids

    def test_profile_has_expected_fields(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/data/profiles")
        body = resp.json()
        for p in body["profiles"]:
            assert "profile_id" in p
            assert "display_name" in p
            assert "connector_family" in p
            assert "base_url" in p
            assert "connector_available" in p

    def test_ingest_with_connection_profile(self, runtime_api_env):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="ingest-connection-profile",
        )
        with (
            client,
            patch(
                "polisyos.fabric.ingestion.run_connectors_ingestion",
                return_value=None,
            ),
        ):
            resp = client.post(
                "/api/v1/control/data/ingest",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "datasets": [
                        {
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "NY.GDP.MKTP.CD",
                        }
                    ],
                    "connection_profile": "worldbank_wdi",
                    "produce_data_snapshot": True,
                },
            )
        assert resp.status_code == 200

    def test_ingest_response_has_new_fields(self, runtime_api_env):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="ingest-response-fields",
        )
        with (
            client,
            patch(
                "polisyos.fabric.ingestion.run_connectors_ingestion",
                return_value=None,
            ),
        ):
            resp = client.post(
                "/api/v1/control/data/ingest",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "datasets": [
                        {
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "NY.GDP.MKTP.CD",
                        }
                    ],
                },
            )
        assert resp.status_code == 200
        body = resp.json()
        # New fields should be present regardless of success/failure
        assert "data_snapshot_ref" in body
        assert "warnings" in body


class TestLlmProfiles:
    def test_list_llm_profiles_returns_list(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/llm/profiles")
        assert resp.status_code == 200
        body = resp.json()
        assert "profiles" in body
        assert isinstance(body["profiles"], list)
        assert "meta" in body

    def test_list_llm_profiles_has_builtin(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/llm/profiles")
        body = resp.json()
        profile_ids = [p["profile_id"] for p in body["profiles"]]
        assert "gpt5_mini_gateway" in profile_ids


class TestCacheStatus:
    def test_cache_status_returns_empty(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/data/cache")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_entries"] == 0
        assert "entries" in body
        assert "meta" in body


class TestBindingProfiles:
    def test_list_binding_profiles_returns_list(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/data/binding-profiles")
        assert resp.status_code == 200
        body = resp.json()
        assert "profiles" in body
        assert isinstance(body["profiles"], list)
        assert "meta" in body

    def test_list_binding_profiles_has_builtins(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/data/binding-profiles")
        body = resp.json()
        profile_ids = [p["profile_id"] for p in body["profiles"]]
        assert "ts_single_indicator" in profile_ids
        assert "ts_multi_indicator" in profile_ids
        assert "ts_exchange_rate" in profile_ids

    def test_binding_profile_has_expected_fields(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/data/binding-profiles")
        body = resp.json()
        for p in body["profiles"]:
            assert "profile_id" in p
            assert "display_name" in p
            assert "schema_family" in p
            assert "rule_count" in p
            assert isinstance(p["rule_count"], int)
            assert p["rule_count"] >= 0


class TestDataRetrievalControl:
    def test_data_resolve_returns_payload(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.post(
            "/api/v1/control/data/resolve",
            json={
                "data_needs": [
                    {
                        "metric": "us.macro.gdp_nominal",
                        "geography": "USA",
                        "granularity": "annual",
                        "quality_min": 0.6,
                        "purpose": "test",
                    }
                ],
                "mode": "hybrid",
                "allow_explore_fallback": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["mode"] == "hybrid"
        assert isinstance(body["fetch_plans"], list)
        assert isinstance(body["candidates"], list)
        assert "meta" in body

    def test_data_discover_returns_payload(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.post(
            "/api/v1/control/data/discover",
            json={
                "data_needs": [
                    {
                        "metric": "us.macro.gdp_nominal",
                        "granularity": "annual",
                        "quality_min": 0.6,
                        "purpose": "test",
                    }
                ],
                "max_sources_per_query": 2,
                "max_discovery_calls_per_source": 3,
                "max_candidates_total": 5,
                "time_budget_ms": 1000,
                "cost_budget_usd": 0,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body["candidates"], list)
        assert isinstance(body["docs_fetched_total"], int)
        assert "index_stats" in body
        assert "meta" in body

    def test_data_preview_returns_preview(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.post(
            "/api/v1/control/data/preview",
            json={
                "fetch_plan": {
                    "plan_id": "plan_test_preview",
                    "metric_id": "us.macro.gdp_nominal",
                    "connector_id": "missing.connector",
                    "dataset_id": "missing.dataset",
                    "profile_id": None,
                    "filters": {},
                    "date_start": None,
                    "date_end": None,
                    "granularity": "annual",
                    "quality_min": 0.6,
                    "source_lane": "fastlane",
                    "persist_payload": False,
                    "max_preview_rows": 10,
                    "fallbacks": [],
                    "metadata": {},
                },
                "allow_fallback": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert "preview" in body
        assert body["preview"]["connector_id"] == "missing.connector"
        assert body["preview"]["dataset_id"] == "missing.dataset"
        assert "meta" in body

    def test_data_catalog_search_returns_capability_frontier(self, runtime_api_env):
        with runtime_api_env["client"] as client:
            resp = client.get("/api/v1/control/data/catalog/search?metric=us.macro&limit=5")
        assert resp.status_code == 200
        body = resp.json()
        assert body["request"]["resource_kinds"] == ["dataset"]
        assert body["request"]["search"]["query_text"] == "us.macro"
        assert body["frontier"]["completeness_status"] == "producer_missing"
        assert body["results"] == []

    def test_data_index_stats_returns_stats(self, runtime_api_env):
        client = runtime_api_env["client"]
        resp = client.get("/api/v1/control/data/index/stats")
        assert resp.status_code == 200
        body = resp.json()
        assert "stats" in body
        assert "index_docs_total" in body["stats"]
        assert "index_size_bytes" in body["stats"]
        assert "meta" in body

    def test_data_promotion_endpoints(self, runtime_api_env):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="promotion-unresolved-selector",
        )
        with client:
            list_resp = client.get(
                "/api/v1/control/data/promotion/candidates",
                headers=headers,
            )
            assert list_resp.status_code == 200
            assert isinstance(list_resp.json()["candidates"], list)

            approve_resp = client.post(
                "/api/v1/control/data/promotion/nonexistent/approve",
                headers=headers,
                json={"reason": "test"},
            )
            reject_resp = client.post(
                "/api/v1/control/data/promotion/nonexistent/reject",
                headers=headers,
                json={"reason": "test"},
            )

        assert approve_resp.status_code == 403
        assert approve_resp.json()["code"] == "authorization_binding_selector_unresolved"
        assert reject_resp.status_code == 403
        assert reject_resp.json()["code"] == "authorization_binding_selector_unresolved"


class TestIngestStreamingWindowed:
    def test_ingest_streaming_windowed(self, runtime_api_env):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="ingest-streaming-windowed",
        )
        with (
            client,
            patch(
                "polisyos.fabric.data_plane.modes._fetch_stream_for_dataset_async",
                return_value=[
                    {
                        "chunk_index": 0,
                        "row_count": 1,
                        "is_first": True,
                        "is_last": True,
                        "data": [{"x": 1}],
                    }
                ],
            ),
        ):
            resp = client.post(
                "/api/v1/control/data/ingest",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "datasets": [
                        {
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "ds1",
                        }
                    ],
                    "execution_mode": "streaming_windowed",
                },
            )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["mode_effective"] == "streaming_windowed"


class TestIngestRecordReplay:
    @pytest.mark.parametrize("legacy_ref", ["", _sha("a")])
    def test_id_only_replay_ref_is_rejected_before_ingress(self, runtime_api_env, legacy_ref):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="ingest-empty-replay-ref-refused",
        )
        with (
            client,
            patch(
                "polisyos.fabric.data_plane.orchestrator.run_orchestrated_ingestion",
                return_value=IngestionResult(datasets_fetched=1, mode_effective="batch_full"),
            ) as live_ingestion,
        ):
            resp = client.post(
                "/api/v1/control/data/ingest",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "datasets": [
                        {
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "ds1",
                        }
                    ],
                    "replay_ref": legacy_ref,
                },
            )
        live_ingestion.assert_not_called()
        assert resp.status_code == 422

    def test_ingest_replay_reports_effective_mode_on_served_success(self, runtime_api_env):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="ingest-replay-effective-mode-success",
        )
        selected_ref = _selected_record_session_ref()
        with (
            client,
            patch(
                "polisyos.fabric.data_plane.modes.run_replay_mode",
                return_value=IngestionResult(datasets_fetched=1, mode_effective="replay"),
            ) as run_replay,
        ):
            resp = client.post(
                "/api/v1/control/data/ingest",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "datasets": [
                        {
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "ds1",
                        }
                    ],
                    "replay_selected_ref": selected_ref.model_dump(mode="json"),
                },
            )
        run_replay.assert_called_once()
        assert run_replay.call_args.kwargs["replay_ref"] == selected_ref
        assert resp.status_code == 200
        assert resp.json()["status"] == "completed"
        assert resp.json()["mode_effective"] == "replay"

    def test_ingest_replay_reports_effective_mode_on_served_failure(self, runtime_api_env):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="ingest-replay-effective-mode-failure",
        )
        selected_ref = _selected_record_session_ref()
        with (
            client,
            patch(
                "polisyos.fabric.data_plane.modes.run_replay_mode",
                side_effect=RuntimeError("replay artifact unavailable"),
            ) as run_replay,
        ):
            resp = client.post(
                "/api/v1/control/data/ingest",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "datasets": [
                        {
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "ds1",
                        }
                    ],
                    "replay_selected_ref": selected_ref.model_dump(mode="json"),
                },
            )
        run_replay.assert_called_once()
        assert run_replay.call_args.kwargs["replay_ref"] == selected_ref
        assert resp.status_code == 200
        assert resp.json()["status"] == "failed"
        assert resp.json()["mode_effective"] == "replay"

    def test_ingest_batch_full_reports_effective_mode_control(self, runtime_api_env):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="ingest-batch-full-effective-mode-control",
        )
        with (
            client,
            patch(
                "polisyos.fabric.data_plane.orchestrator.run_orchestrated_ingestion",
                return_value=IngestionResult(datasets_fetched=1, mode_effective="batch_full"),
            ) as run_batch_full,
        ):
            resp = client.post(
                "/api/v1/control/data/ingest",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "datasets": [
                        {
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "ds1",
                        }
                    ],
                },
            )
        run_batch_full.assert_called_once()
        assert resp.status_code == 200
        assert resp.json()["status"] == "completed"
        assert resp.json()["mode_effective"] == "batch_full"

    def test_ingest_record_mode(self, runtime_api_env):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="ingest-record-mode",
        )
        with (
            client,
            patch(
                "polisyos.fabric.ingestion.run_connectors_ingestion",
                return_value=None,
            ),
        ):
            resp = client.post(
                "/api/v1/control/data/ingest",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "datasets": [
                        {
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "ds1",
                        }
                    ],
                    "record_mode": True,
                },
            )
        assert resp.status_code == 200

    def test_ingest_response_has_record_and_binding_fields(self, runtime_api_env):
        client, _cell_id, headers = _secure_control_client(
            runtime_api_env,
            role=PolicyOSRole.ANALYST,
            case_id="ingest-record-binding-fields",
        )
        with (
            client,
            patch(
                "polisyos.fabric.ingestion.run_connectors_ingestion",
                return_value=None,
            ),
        ):
            resp = client.post(
                "/api/v1/control/data/ingest",
                headers=_with_fresh_step_up(client, headers),
                json={
                    "datasets": [
                        {
                            "connector_id": "worldbank.wdi",
                            "dataset_id": "ds1",
                        }
                    ],
                },
            )
        assert resp.status_code == 200
        body = resp.json()
        assert "record_ref" not in body
        assert "input_bindings_ref" in body


def test_lex_search_preserves_truth_fields_through_api(
    runtime_api_env,
    tmp_path,
) -> None:
    import duckdb

    from polisyos.data_forge.domains.legal.batch.embedder import (
        build_local_embeddings_and_indexes,
    )
    from polisyos.runtime.http.container import LegalQueryEncoderProvider
    from tests._helpers.runtime_api.legal_search_profile_fixture import FixtureLegalQueryEncoder

    output_dir = tmp_path / "lex-truth-projection"
    output_dir.mkdir()
    database = output_dir / "lex_knowledge_graph.duckdb"
    connection = duckdb.connect(str(database))
    try:
        connection.execute(
            """
            CREATE TABLE lex_facts (
                fact_id VARCHAR,
                subject_en VARCHAR,
                predicate VARCHAR,
                object_en VARCHAR,
                fact_text VARCHAR,
                confidence DOUBLE,
                norm_type VARCHAR,
                source_quote_uk VARCHAR,
                trust_tier VARCHAR,
                grounding_status VARCHAR,
                canonical_status VARCHAR,
                reference_resolution_status VARCHAR,
                structure_quality VARCHAR,
                constraint_type_canon VARCHAR,
                route_class VARCHAR,
                fused_confidence DOUBLE,
                consistency_score DOUBLE,
                hallucination_flags_json VARCHAR,
                quality_band VARCHAR,
                doc_id VARCHAR,
                doc_family_id VARCHAR,
                version_id VARCHAR,
                jurisdiction VARCHAR,
                top_domain VARCHAR,
                effective_from VARCHAR,
                effective_to VARCHAR,
                temporal_state VARCHAR,
                temporal_resolution_status VARCHAR,
                temporal_source_scope VARCHAR,
                temporal_source_kind VARCHAR,
                temporal_confidence DOUBLE,
                temporal_provenance_json VARCHAR,
                doc_name VARCHAR,
                doc_reestr_code VARCHAR,
                provision_anchor VARCHAR,
                provision_citation VARCHAR
            )
            """
        )
        connection.execute(
            """
            INSERT INTO lex_facts VALUES (
                'fact-1', 'Worker', 'is entitled to', 'Leave',
                'Worker is entitled to annual leave', 0.91, 'right',
                'Працівник має право на щорічну відпустку',
                'search_candidate', 'exact_quote', 'canonicalized', 'resolved',
                'complete', 'entitlement', 'direct_norm', 0.88, 0.97,
                '[]', 'high', 'doc-1', 'family-1', 'version-2026', 'UA',
                'labor', '2026-01-01', '', 'effective', 'resolved',
                'provision', 'official_registry', 0.99,
                '{"source":"official_registry"}', 'Labor Code', '322-VIII',
                'article-74', 'Article 74'
            )
            """
        )
        connection.execute("ALTER TABLE lex_facts ADD COLUMN subject_uk VARCHAR")
        connection.execute("ALTER TABLE lex_facts ADD COLUMN object_uk VARCHAR")
        connection.execute("ALTER TABLE lex_facts ADD COLUMN action_canon VARCHAR")
        connection.execute("ALTER TABLE lex_facts ADD COLUMN norm_type_canon VARCHAR")
        connection.execute("ALTER TABLE lex_facts ADD COLUMN condition_text_uk VARCHAR")
        connection.execute("ALTER TABLE lex_facts ADD COLUMN exception_text_uk VARCHAR")
        connection.execute("ALTER TABLE lex_facts ADD COLUMN procedure_text_uk VARCHAR")
        connection.execute("ALTER TABLE lex_facts ADD COLUMN thresholds_json VARCHAR")
        connection.execute(
            "UPDATE lex_facts SET subject_uk = 'Працівник', object_uk = 'Відпустка', "
            "action_canon = 'entitlement', norm_type_canon = 'entitlement', "
            "condition_text_uk = '', exception_text_uk = '', "
            "procedure_text_uk = '', thresholds_json = '{}'"
        )
        connection.execute(
            "CREATE TABLE lex_entities (entity_id VARCHAR, name_en VARCHAR, name_uk VARCHAR, "
            "entity_type VARCHAR, aliases_en VARCHAR, aliases_uk VARCHAR)"
        )
        connection.execute(
            "INSERT INTO lex_entities VALUES ('entity-1', 'Worker', 'Працівник', 'concept', '', '')"
        )
        connection.execute(
            "CREATE TABLE lex_provisions (provision_id VARCHAR, provision_text VARCHAR)"
        )
        connection.execute(
            "INSERT INTO lex_provisions VALUES ('provision-1', 'Annual leave provision')"
        )
    finally:
        connection.close()

    encoder = FixtureLegalQueryEncoder()
    build_local_embeddings_and_indexes(
        db_path=database,
        output_dir=output_dir,
        embedding_model="controlled-legal-search-fixture",
        embedding_device="cpu",
        embedding_batch_size=2,
        embedding_chunk_size=8,
        encoder=encoder,
    )
    provider = LegalQueryEncoderProvider(encoder)
    container = runtime_api_env["app"].state.runtime_container
    container.legal_query_encoder_provider = provider
    container.control_service.bind_legal_query_encoder_provider(provider)

    profile_response = runtime_api_env["client"].get(
        "/api/v1/control/lex/search-profile",
        params={"output_dir": str(output_dir)},
    )
    assert profile_response.status_code == 200, profile_response.text
    intent = profile_response.json()["query_generation_intent"]

    response = runtime_api_env["client"].post(
        "/api/v1/control/lex/search",
        json={
            "query": "annual leave",
            "top_k": 5,
            "output_dir": str(output_dir),
            "query_generation_intent": intent,
        },
    )

    assert response.status_code == 200
    assert response.json()["results"], response.text
    item = response.json()["results"][0]
    assert item["trust_tier"] == "search_candidate"
    assert item["grounding_status"] == "exact_quote"
    assert item["canonical_status"] == "canonicalized"
    assert item["reference_resolution_status"] == "resolved"
    assert item["fused_confidence"] == pytest.approx(0.88)
    assert item["consistency_score"] == pytest.approx(0.97)
    assert item["hallucination_flags_json"] == "[]"
    assert item["temporal_state"] == "effective"
    assert item["temporal_provenance_json"] == '{"source":"official_registry"}'
    assert item["provision_anchor"] == "article-74"


def test_lex_selected_profile_api_binds_search_and_refuses_same_bytes_with_wrong_generation(
    runtime_api_env,
    tmp_path,
) -> None:
    from pydantic import ValidationError

    from polisyos.runtime.http.container import LegalQueryEncoderProvider
    from polisyos.runtime.http.services.control.lex_search_projection import (
        LexSearchResponse,
    )
    from tests._helpers.runtime_api.legal_search_profile_fixture import (
        build_legal_search_profile_fixture,
    )

    fixture = build_legal_search_profile_fixture(tmp_path / "legal-profile-api")
    container = runtime_api_env["app"].state.runtime_container
    provider = LegalQueryEncoderProvider(fixture.encoder)
    container.legal_query_encoder_provider = provider
    container.control_service.bind_legal_query_encoder_provider(provider)

    profile_response = runtime_api_env["client"].get(
        "/api/v1/control/lex/search-profile",
        params={"output_dir": str(fixture.output_dir)},
    )
    assert profile_response.status_code == 200
    profile = profile_response.json()
    assert profile["status"] == "available"
    assert profile["output_dir"] == str(fixture.output_dir)
    intent = profile["query_generation_intent"]
    assert len(intent) == 1
    assert intent[0]["basis_kind"] == "legal_lex_facts_embedding"

    base_request = {
        "query": "annual leave",
        "top_k": 5,
        "output_dir": str(fixture.output_dir),
        "query_generation_intent": intent,
    }
    matched_response = runtime_api_env["client"].post(
        "/api/v1/control/lex/search",
        json=base_request,
    )
    assert matched_response.status_code == 200
    matched = matched_response.json()
    assert matched["search_status"] == "executed"
    assert matched["search_mode"] == "text"
    assert matched["vector_refusal_code"] == "query_encoder_runtime_material_not_established"
    assert matched["results"][0]["fact_id"] == "fact-annual-leave"
    assert matched["results"][0]["trust_tier"] == "search_candidate"
    assert matched["legal_relation_refusal"]["status"] == "verification_missing"
    deciding_fields = ("search_status", "search_mode", "results", "total", "vector_refusal_code")
    assert set(deciding_fields) <= set(LexSearchResponse.model_json_schema()["required"])
    LexSearchResponse.model_validate(matched)
    for omitted_field in deciding_fields:
        incomplete_response = dict(matched)
        incomplete_response.pop(omitted_field)
        with pytest.raises(ValidationError):
            LexSearchResponse.model_validate(incomplete_response)

    wrong_intent = [dict(item) for item in intent]
    original_inventory = wrong_intent[0]["inventory_json"]
    wrong_intent[0]["generation_id"] = "f" * 32
    assert wrong_intent[0]["inventory_json"] == original_inventory
    refused_response = runtime_api_env["client"].post(
        "/api/v1/control/lex/search",
        json={**base_request, "query_generation_intent": wrong_intent},
    )
    assert refused_response.status_code == 200
    refused = refused_response.json()
    assert refused["search_status"] == "executed"
    assert refused["search_mode"] == "text"
    assert refused["vector_refusal_code"] == "query_profile_stale_or_mismatched"
    assert refused["results"][0]["fact_id"] == "fact-annual-leave"
    LexSearchResponse.model_validate(refused)

    no_matches = {
        **base_request,
        "query": "policyos-fg08-no-exact-keyword-match",
        "query_generation_intent": [],
    }
    empty_response = runtime_api_env["client"].post("/api/v1/control/lex/search", json=no_matches)
    assert empty_response.status_code == 200
    empty = empty_response.json()
    assert (empty["search_status"], empty["search_mode"], empty["total"]) == ("executed", "text", 0)
    assert empty["results"] == []

    missing_response = runtime_api_env["client"].post(
        "/api/v1/control/lex/search",
        json={**no_matches, "output_dir": str(tmp_path / "absent")},
    )
    assert missing_response.status_code == 200
    missing = missing_response.json()
    assert (missing["search_status"], missing["search_mode"], missing["total"]) == (
        "graph_missing",
        None,
        None,
    )
    assert (
        missing["vector_refusal_code"] == empty["vector_refusal_code"] == "query_profile_malformed"
    )
    assert missing["legal_relation_refusal"] == empty["legal_relation_refusal"]
    with pytest.raises(ValidationError, match="lex_unexecuted_search_cannot_report_results"):
        LexSearchResponse.model_validate({**missing, "total": 0})

    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "lex_knowledge_graph.duckdb").write_bytes(b"not a DuckDB database")
    failure_response = runtime_api_env["client"].post(
        "/api/v1/control/lex/search",
        json={**no_matches, "output_dir": str(corrupt_dir)},
    )
    assert failure_response.status_code == 200
    failed = failure_response.json()
    assert (failed["search_status"], failed["search_mode"], failed["total"]) == (
        "search_failed",
        None,
        None,
    )

    container.control_service.bind_legal_query_encoder_provider(None)
    recorded_fallback = runtime_api_env["client"].post(
        "/api/v1/control/lex/search",
        json={**base_request, "query": "governance", "top_k": 20},
    )
    assert recorded_fallback.status_code == 200
    fallback = recorded_fallback.json()
    assert (fallback["search_status"], fallback["search_mode"], fallback["total"]) == (
        "executed",
        "text",
        0,
    )
    assert fallback["vector_refusal_code"] == "query_encoder_assets_unavailable"
