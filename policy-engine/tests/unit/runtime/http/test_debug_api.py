from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from _helpers.runtime_http import build_runtime_api_env, close_runtime_api_env
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    CanonInfo,
    ProducerInfo,
    SchemaInfo,
)
from polisyos.core.artifacts.ownership import ArtifactOwnershipError
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts.foundry import ExecPlanRef, MetricsRef, SimulationResult
from polisyos.core.contracts.lex import LegalReportRef
from polisyos.core.contracts.runtime import AgentPipelineCostEvent
from polisyos.core.contracts.skip_blockers import SkippedNodeBlocker
from polisyos.core.run.context import RunContext
from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    PolicyOSRole,
    SPIFFEIdentityProvider,
    TenantSpec,
)
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.cell_router_middleware import CellRouterMiddleware
from polisyos.runtime.http.dependencies import get_runtime_api_context
from polisyos.runtime.http.jwt_auth_middleware import JWTAuthMiddleware
from polisyos.runtime.http.routes.auth import router as auth_router
from polisyos.runtime.http.routes.debug import router as debug_router
from polisyos.runtime.http.services.debug import (
    DebugService,
    SimulationResultProjectionError,
)
from polisyos.runtime.http.services.organization_authority import (
    MembershipGroupBinding,
    OrganizationAuthorityLedger,
    OrganizationMembershipEvent,
    OrganizationMembershipSource,
    OrganizationPrincipal,
    SignedOrganizationMembership,
)
from polisyos.runtime.http.temporary_artifact_egress import TemporaryArtifactEgressMiddleware
from polisyos.scientist.orchestration.engine.executor import NodeRunRecord, WorkflowReport


def _redacted_marker() -> str:
    return "[" + "REDACTED" + "]"


def test_debug_artifact_reads_preserve_selected_manifest_profile(tmp_path) -> None:
    class _RecordingCAS(FileSystemCAS):
        def __init__(self, root):
            super().__init__(root)
            self.verify_refs: list[object] = []
            self.get_bytes_refs: list[object] = []

        def verify(self, artifact_ref):
            self.verify_refs.append(artifact_ref)
            return super().verify(artifact_ref)

        def get_bytes(self, artifact_ref):
            self.get_bytes_refs.append(artifact_ref)
            return super().get_bytes(artifact_ref)

    store = _RecordingCAS(tmp_path / "cas")
    payload = {"run_id": "run-selected", "schema_version": "1.0", "result": "selected"}
    options = {
        "kind": "scientist.workflow_binding",
        "media_type": "application/json",
        "schema": SchemaInfo(name="test.WorkflowBinding", version="1.0"),
    }
    default_ref = store.put_json(
        payload,
        PutOptions(
            **options,
            tenant_context=ArtifactTenantContextInfo(
                tenant_id="tenant-default",
                cell_id="cell-default",
            ),
        ),
    )
    selected_ref = store.put_json(
        payload,
        PutOptions(
            **options,
            tenant_context=ArtifactTenantContextInfo(
                tenant_id="tenant-selected",
                cell_id="cell-selected",
            ),
        ),
    )
    assert default_ref.artifact_id == selected_ref.artifact_id
    assert selected_ref.manifest_profile_sha256 is not None
    assert store.get_manifest(default_ref).tenant_context.tenant_id == "tenant-default"
    assert store.get_manifest(selected_ref).tenant_context.tenant_id == "tenant-selected"

    debug = DebugService(store=store, timeline_service=object())
    store.verify_refs.clear()
    store.get_bytes_refs.clear()
    loaded = debug._load_verified_binding_json(
        selected_ref,
        expected_kind="scientist.workflow_binding",
        expected_media_type="application/json",
        expected_schema_name="test.WorkflowBinding",
        expected_schema_versions=frozenset({"1.0"}),
        expected_run_id="run-selected",
        expected_tenant_id="tenant-selected",
        expected_cell_id="cell-selected",
    )
    assert loaded == payload
    assert store.verify_refs == [selected_ref]
    assert store.get_bytes_refs == [selected_ref]

    store.get_bytes_refs.clear()
    assert debug._load_json_artifact(selected_ref) == payload
    assert store.get_bytes_refs == [selected_ref]

    foreign_profile = ArtifactRef.model_validate(
        selected_ref.model_dump(mode="json") | {"manifest_profile_sha256": "sha256:" + "f" * 64}
    )
    with pytest.raises(SimulationResultProjectionError):
        debug._load_verified_binding_json(
            foreign_profile,
            expected_kind="scientist.workflow_binding",
            expected_media_type="application/json",
            expected_schema_name="test.WorkflowBinding",
            expected_schema_versions=frozenset({"1.0"}),
            expected_run_id="run-selected",
            expected_tenant_id="tenant-selected",
            expected_cell_id="cell-selected",
        )


@pytest.mark.parametrize(
    ("reader_name", "kind", "schema_name"),
    [
        (
            "_agent_steps_from_compiled_cycle",
            "runtime.compiled_recursive_generation_cycle",
            "polisyos.runtime.CompiledRecursiveGenerationCycleRun",
        ),
        (
            "_agent_steps_from_n4_candidate_proposal",
            "runtime.quality.n4_candidate_proposal",
            "policyos.runtime.quality.n4_candidate_proposal_record.v3",
        ),
    ],
)
def test_debug_cost_readers_preserve_exact_selected_profile(
    tmp_path, monkeypatch: pytest.MonkeyPatch, reader_name: str, kind: str, schema_name: str
) -> None:
    class _RecordingCAS(FileSystemCAS):
        def __init__(self, root):
            super().__init__(root, ownership_enforced=True, ownership_requires_scope=False)
            self.verify_refs: list[object] = []
            self.get_bytes_refs: list[object] = []

        def verify(self, artifact_ref):
            self.verify_refs.append(artifact_ref)
            return super().verify(artifact_ref)

        def get_bytes(self, artifact_ref):
            self.get_bytes_refs.append(artifact_ref)
            return super().get_bytes(artifact_ref)

    store = _RecordingCAS(tmp_path / reader_name)
    canon_spec = CanonSpec(forbid_floats=False)
    event = AgentPipelineCostEvent(
        event_id="event-selected-profile",
        cost_origin="reported",
        amount=Decimal("0.25"),
        cost_usd=0.25,
        settlement_status="committed",
        durability="ledger",
        model="configured-model",
        provider="configured-provider",
    )
    selected_proposal_record = None
    if reader_name == "_agent_steps_from_n4_candidate_proposal":
        from polisyos.runtime.quality import generation_source
        from tests._helpers.lane01_candidate_problem import labor_candidate_problem

        problem = labor_candidate_problem()
        payload = to_canonical_bytes({"candidate": "same-bytes"}, generation_source._SOURCE_CANON)

        def proposal_record(tenant_id: str, cell_id: str) -> SimpleNamespace:
            return SimpleNamespace(
                run_id="run-selected",
                problem=problem,
                core_run_id="run-selected",
                job_id="job-selected",
                tenant_id=tenant_id,
                cell_id=cell_id,
                control_job_attempt=1,
                nl_preflight_cost_events=(),
                n4_generation_cost_events=(event,),
            )

        selected_proposal_record = proposal_record("tenant-selected", "cell-selected")
        sibling_options = generation_source._n4_candidate_proposal_v3_write_options(
            proposal_record("tenant-sibling", "cell-sibling")
        )
        selected_options = generation_source._n4_candidate_proposal_v3_write_options(
            selected_proposal_record
        )
    else:
        payload = to_canonical_bytes({"candidate": "same-bytes"}, canon_spec)

        def compiled_options(tenant_id: str, cell_id: str) -> PutOptions:
            return PutOptions(
                kind=kind,
                media_type="application/json",
                schema=SchemaInfo(name=schema_name, version="1.0"),
                canon=CanonInfo.from_spec(canon_spec),
                tenant_context=ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id),
            )

        sibling_options = compiled_options("tenant-sibling", "cell-sibling")
        selected_options = compiled_options("tenant-selected", "cell-selected")

    with tenant_scope(None, tenant_id="tenant-sibling", cell_id="cell-sibling"):
        sibling_ref = store.put_bytes(payload, sibling_options, return_selected_profile=True)
    with tenant_scope(None, tenant_id="tenant-selected", cell_id="cell-selected"):
        selected_ref = store.put_bytes(payload, selected_options, return_selected_profile=True)
    assert selected_ref.artifact_id == sibling_ref.artifact_id
    assert selected_ref.manifest_profile_sha256 is not None
    assert sibling_ref.manifest_profile_sha256 is not None
    assert selected_ref.manifest_profile_sha256 != sibling_ref.manifest_profile_sha256
    with tenant_scope(None, tenant_id="tenant-sibling", cell_id="cell-sibling"):
        assert store.get_manifest(sibling_ref).tenant_context.tenant_id == "tenant-sibling"
    with tenant_scope(None, tenant_id="tenant-selected", cell_id="cell-selected"):
        assert store.get_manifest(selected_ref).tenant_context.tenant_id == "tenant-selected"
        with pytest.raises(ArtifactOwnershipError):
            store.get_manifest(sibling_ref)

    if reader_name == "_agent_steps_from_compiled_cycle":
        from polisyos.runtime.http.services.control.generation_cycle import (
            CompiledRecursiveGenerationCycleRun,
        )

        monkeypatch.setattr(
            CompiledRecursiveGenerationCycleRun,
            "model_validate",
            classmethod(
                lambda _cls, _payload: SimpleNamespace(
                    nl_preflight_cost_events=(event,),
                    n4_generation_cost_events=(),
                )
            ),
        )
    else:
        from polisyos.runtime.quality import generation_source

        assert selected_proposal_record is not None
        monkeypatch.setattr(
            generation_source.N4CandidateProposalRecordV3,
            "model_validate",
            classmethod(lambda _cls, _payload: selected_proposal_record),
        )

    run = SimpleNamespace(
        run_id="run-selected",
        details=SimpleNamespace(
            root_artifacts=(selected_ref,),
            tenant_id="tenant-selected",
            cell_id="cell-selected",
            control_job_id="job-selected",
        ),
    )
    debug = DebugService(store=store, timeline_service=object())
    store.verify_refs.clear()
    store.get_bytes_refs.clear()

    with tenant_scope(None, tenant_id="tenant-selected", cell_id="cell-selected"):
        steps, note = getattr(debug, reader_name)(run, sensitive_keys=())

    assert note is None
    assert steps and steps[0].cost_events == [event]
    assert store.verify_refs == [selected_ref]
    assert store.get_bytes_refs == [selected_ref]


def test_node_debug_endpoint_returns_node_context(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    response = client.get(
        f"/api/v1/debug/runs/{runtime_api_env['core_run_id']}/nodes/run_governance"
    )
    assert response.status_code == 200

    payload = response.json()["debug"]
    assert payload["alias"] == "run_governance"
    assert payload["record"]["status"] == "fail"
    assert payload["record"]["error_code"] == "governance.blocked"
    assert payload["record"]["error_details"]["api_token"] == _redacted_marker()
    assert payload["cache_bypasses"] >= 1


def test_governance_debug_prefers_governance_report(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    response = client.get(f"/api/v1/debug/runs/{runtime_api_env['core_run_id']}/governance")
    assert response.status_code == 200

    payload = response.json()["debug"]
    assert payload["verdict"] == "reject"
    assert payload["issue_summary"] == {
        "blocker_count": 1,
        "warning_count": 0,
        "info_count": 0,
        "unknown_count": 0,
    }
    assert payload["legal_executed"] is None
    assert payload["links"]["legal_report_ref"]["kind"] == "lex.legal_report"
    assert payload["transport_summary"]["status"] == "blocked"
    assert payload["normative_summary"]["selected_policy"] == "weighted_welfare"
    assert payload["normative_summary"]["selected_option"] == "baseline"
    assert payload["normative_arbitration_result_ref"] is not None
    assert payload["fallback_from_decision_packet"] is False
    assert payload["report_ref"] is not None
    assert response.headers["Cache-Control"] == "no-store"
    assert "X-PolicyOS-Reader-Revision" not in response.headers
    assert "X-PolicyOS-Reader-Cell" not in response.headers


def test_governance_debug_binds_current_verified_reader_and_routed_cell(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the private reader revision current and reject a revoked membership."""
    signing_key = Ed25519PrivateKey.generate()
    membership_key = Ed25519PrivateKey.generate()
    public_jwk = jwt.algorithms.OKPAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    public_jwk["kid"] = "debug-reader-continuity"

    def read_key_set(_client: jwt.PyJWKClient) -> dict:
        return {"keys": [public_jwk]}

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", read_key_set)
    monkeypatch.delenv("POLISYOS_CELL_ID", raising=False)
    issuer = "https://identity.debug-reader.test"
    audience = "polisyos-debug-reader"
    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    subject = "current-reader"
    region = "us-gov-west-1"
    cell = CellSpec(tier=CellTier.SHARED, region=region)
    registry = CellRegistry()
    registry.register_cell(cell)
    registry.register_tenant(
        TenantSpec(tenant_id=tenant_id, name="Reader tenant", region=region),
        cell_id=cell.cell_id,
    )
    signer = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience=audience,
    )
    principal = OrganizationPrincipal(
        issuer=issuer,
        audience=audience,
        subject=subject,
        tenant_id=tenant_id,
        cell_id=cell.cell_id,
    )
    membership_time = datetime.now(UTC) - timedelta(seconds=5)
    ledger = OrganizationAuthorityLedger(
        tmp_path / "organizations.sqlite3",
        membership_sources=(
            OrganizationMembershipSource(
                tenant_id=tenant_id,
                cell_id=cell.cell_id,
                issuer=issuer,
                audience=audience,
                verification_key=membership_key.public_key().public_bytes_raw().hex(),
                group_bindings=(
                    MembershipGroupBinding(group_id="readers", role=PolicyOSRole.VIEWER),
                ),
            ),
        ),
    )

    def change_membership(revision: int, state: str, groups: frozenset[str]) -> None:
        event = OrganizationMembershipEvent(
            principal=principal,
            revision=revision,
            state=state,
            group_ids=groups,
            event_at=membership_time + timedelta(seconds=revision),
        )
        ledger.apply_membership(
            SignedOrganizationMembership(
                event=event,
                signature=membership_key.sign(event.signature_payload()).hex(),
            )
        )

    token_time = datetime.now(UTC)

    def issue_bearer() -> str:
        payload = {
            "iss": issuer,
            "aud": audience,
            "sub": subject,
            "tenant_id": tenant_id,
            "cell_id": cell.cell_id,
            "iat": token_time - timedelta(seconds=2),
            "exp": token_time + timedelta(minutes=30),
            "amr": ["mfa"],
            "jti": "debug-reader-session",
        }
        return jwt.encode(
            payload,
            signing_key,
            algorithm="EdDSA",
            headers={"kid": "debug-reader-continuity"},
        )

    runtime_env = build_runtime_api_env(
        tmp_path,
        include_test_client=False,
        cell_id=cell.cell_id,
    )
    try:
        runtime_app = runtime_env["app"]
        runtime_context = runtime_app.state.runtime_container.runtime_api_context
        app = FastAPI()
        app.include_router(auth_router)
        app.include_router(debug_router)
        app.dependency_overrides[get_runtime_api_context] = lambda: runtime_context
        app.state.runtime_organization_authority = ledger
        app.add_middleware(CellRouterMiddleware, registry=registry)
        app.add_middleware(
            JWTAuthMiddleware,
            identity_provider=signer,
            organization_authority=ledger,
        )
        app.state.runtime_container = runtime_app.state.runtime_container
        withdraw_after_assembly = False
        prepared_revisions: list[str] = []

        @app.middleware("http")
        async def withdraw_before_delivery(request, call_next):
            response = await call_next(request)
            if withdraw_after_assembly and response.status_code == 200:
                prepared_revisions.append(response.headers["X-PolicyOS-Reader-Revision"])
                change_membership(3, "removed", frozenset())
            return response

        app.add_middleware(TemporaryArtifactEgressMiddleware)
        run_id = runtime_env["core_run_id"]
        bearer = issue_bearer()
        request_headers = {"Authorization": f"Bearer {bearer}"}
        change_membership(1, "active", frozenset({"readers"}))

        with TestClient(app) as client:
            first_identity = client.get("/api/v1/auth/me", headers=request_headers)
            assert first_identity.status_code == 200
            first_revision = first_identity.json()["auth_session_revision"]
            first_debug = client.get(
                f"/api/v1/debug/runs/{run_id}/governance",
                headers=request_headers,
            )
            assert first_debug.status_code == 200
            assert first_debug.headers["Cache-Control"] == "no-store"
            assert first_debug.headers["X-PolicyOS-Reader-Revision"] == first_revision
            assert first_debug.headers["X-PolicyOS-Reader-Cell"] == cell.cell_id
            assert first_debug.headers["X-Cell-ID"] == cell.cell_id[:8]

            change_membership(2, "active", frozenset({"readers"}))
            current_identity = client.get("/api/v1/auth/me", headers=request_headers)
            assert current_identity.status_code == 200
            current_revision = current_identity.json()["auth_session_revision"]
            assert current_revision != first_revision
            current_debug = client.get(
                f"/api/v1/debug/runs/{run_id}/governance",
                headers=request_headers,
            )
            assert current_debug.status_code == 200
            assert current_debug.headers["X-PolicyOS-Reader-Revision"] == current_revision
            assert current_debug.headers["X-PolicyOS-Reader-Cell"] == cell.cell_id

            withdraw_after_assembly = True
            withheld = client.get(
                f"/api/v1/debug/runs/{run_id}/governance", headers=request_headers
            )
            assert prepared_revisions == [current_revision]
            assert withheld.status_code == 403
            assert withheld.json()["code"] == "source_delivery_right_not_current"
            assert "debug" not in withheld.json()
            assert "X-PolicyOS-Reader-Revision" not in withheld.headers
            assert "X-PolicyOS-Reader-Cell" not in withheld.headers
            assert withheld.headers["Cache-Control"] == "no-store"
            withdraw_after_assembly = False
            revoked = client.get(
                f"/api/v1/debug/runs/{run_id}/governance",
                headers=request_headers,
            )
            assert revoked.status_code == 403
            assert "X-PolicyOS-Reader-Revision" not in revoked.headers
            assert "X-PolicyOS-Reader-Cell" not in revoked.headers
    finally:
        close_runtime_api_env(runtime_env)


@pytest.mark.parametrize(
    (
        "source",
        "report",
        "profile_case",
        "expected_blocker",
        "expected_unknown",
        "expected_verdict",
    ),
    [
        ("absent", None, "canonical", None, None, None),
        ("packet", {"issues": []}, "canonical", None, None, "needs_revision"),
        (
            "packet",
            {"issues": [None, {"severity": "blocker"}]},
            "canonical",
            1,
            None,
            "needs_revision",
        ),
        ("other", {"issues": []}, "canonical", None, None, None),
        ("report", {"issues": []}, "canonical", 0, 0, "needs_revision"),
        (
            "report",
            {"issues": [{"severity": "blocker"}]},
            "canonical",
            1,
            0,
            "needs_revision",
        ),
        ("report", {}, "canonical", None, None, "needs_revision"),
        ("report", {"issues": [None]}, "canonical", None, None, None),
        (
            "report",
            {"issues": [{"severity": "unknown"}]},
            "canonical",
            None,
            1,
            "needs_revision",
        ),
        (
            "report",
            {"issues": [{}]},
            "canonical",
            None,
            1,
            "needs_revision",
        ),
        (
            "report",
            {"issues": [{"severity": "unknown"}, {"severity": "blocker"}]},
            "canonical",
            1,
            1,
            "needs_revision",
        ),
        (
            "report",
            {"issues": [{"severity": "warning"}]},
            "canonical",
            0,
            0,
            "needs_revision",
        ),
        (
            "report",
            {"issues": [{"severity": "blocker"}, None]},
            "canonical",
            1,
            None,
            None,
        ),
        ("report", {"issues": []}, "foreign_schema", None, None, None),
        ("report", {"issues": []}, "unsupported_schema", None, None, None),
        (
            "report",
            {"schema_version": "2.0", "issues": []},
            "canonical",
            None,
            None,
            None,
        ),
        ("report", {"issues": []}, "selected_profile_conflict", None, None, None),
    ],
)
def test_governance_summary_requires_an_observed_count(
    simulation_result_api_env,
    source: str,
    report: dict[str, object] | None,
    profile_case: str,
    expected_blocker: int | None,
    expected_unknown: int | None,
    expected_verdict: str | None,
) -> None:
    """Only owner-validated, explicitly reported issue rows can attest to zeroes."""
    from pydantic import ValidationError

    from polisyos.scientist.governance.report import GovernanceReport
    from tests._helpers.runtime_http import (
        _finalize_fixture_run,
        _record_fixture_owner,
        _with_fixture_authority_surface_packet,
    )

    env = simulation_result_api_env
    app = env["app"]
    context = getattr(getattr(app.state, "runtime_container", None), "runtime_api_context", None)
    if context is None:
        context = app.state.runtime_api_ctx
    store = context.store
    tenant_id, cell_id = env["tenant_a"], env["cell_a"]
    tenant = ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
    run_id = "R_debug_governance_presence"
    reports = {}
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        if source in {"report", "other"}:
            assert report is not None
            report_payload = {"schema_version": "1.0", "verdict": "needs_revision", **report}
            schema_name = "polisyos.scientist.GovernanceReport"
            schema_version = "1.0"
            if profile_case == "foreign_schema":
                schema_name = "polisyos.scientist.UnrelatedReport"
                schema_version = "9.9"
            elif profile_case == "unsupported_schema":
                schema_version = "9.9"
            try:
                typed_report = GovernanceReport.model_validate(report_payload)
            except ValidationError:
                persisted_report: object = report_payload
            else:
                # Serializing model defaults would turn an omitted issues field into [].
                persisted_report = (
                    typed_report
                    if profile_case == "canonical" and "issues" in report_payload
                    else report_payload
                )
            report_ref = store.put_json(
                persisted_report,
                PutOptions(
                    kind="scientist.governance_report"
                    if source == "report"
                    else "scientist.other_report",
                    media_type="application/json",
                    schema=SchemaInfo(name=schema_name, version=schema_version),
                    tenant_context=tenant,
                ),
                return_selected_profile=True,
            )
            _record_fixture_owner(store, report_ref, tenant_id=tenant_id, cell_id=cell_id)
            if "issues" not in report_payload:
                assert "issues" not in json.loads(store.get_bytes(report_ref))
            if profile_case == "selected_profile_conflict":
                report_ref = report_ref.model_copy(
                    update={"manifest_profile_sha256": "sha256:" + "0" * 64}
                )
            reports["governance_report_ref"] = report_ref.model_dump(mode="json")
        state = store.put_json(
            {"schema_version": "1.3", "run_id": run_id, "reports_index": reports},
            PutOptions(
                kind="scientist.experiment_state",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scientist.orchestration.engine.ExperimentState", version="1.3"
                ),
                tenant_context=tenant,
            ),
            return_selected_profile=True,
        )
        _record_fixture_owner(store, state, tenant_id=tenant_id, cell_id=cell_id)
        run = RunContext.start(
            store=store,
            registry_bundle=env["registry_bundle_ref"],
            run_dir=env["cas_root"] / "runs" / run_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if source == "packet":
            assert report is not None
            packet = store.put_json(
                _with_fixture_authority_surface_packet(
                    {
                        "schema_version": "3.4",
                        "run_id": run_id,
                        "governance": {"verdict": "needs_revision", **report},
                    },
                    run_id=run_id,
                ),
                PutOptions(
                    kind="scientist.decision_packet",
                    media_type="application/json",
                    schema=SchemaInfo(name="polisyos.scientist.DecisionPacket", version="3.4"),
                    tenant_context=tenant,
                ),
                return_selected_profile=True,
            )
            _record_fixture_owner(store, packet, tenant_id=tenant_id, cell_id=cell_id)
            run.add_output(packet)
        run.add_output(state)
        _finalize_fixture_run(run, tenant_id=tenant_id, cell_id=cell_id, status="ok")
    context.run_index.refresh(force=True)
    response = env["client"].get(f"/api/v1/debug/runs/{run_id}/governance")
    assert response.status_code == 200
    payload = response.json()["debug"]
    assert payload["run_id"] == run_id
    expected_report_ref = (
        source == "report"
        and profile_case == "canonical"
        and report is not None
        and report.get("schema_version", "1.0") == "1.0"
    )
    assert (payload.get("report_ref") is not None) == expected_report_ref
    assert payload["fallback_from_decision_packet"] == (source == "packet")
    assert payload.get("verdict") == expected_verdict
    summary = payload.get("issue_summary") or {}
    assert summary.get("blocker_count") == expected_blocker
    assert summary.get("unknown_count") == expected_unknown
    if (
        source == "report"
        and profile_case == "canonical"
        and expected_verdict is not None
        and report is not None
        and isinstance(report.get("issues"), list)
    ):
        if expected_unknown == 0:
            assert set(payload["issue_summary"]) == {
                "blocker_count",
                "warning_count",
                "info_count",
                "unknown_count",
            }
        else:
            assert payload["issue_summary"]["unknown_count"] == expected_unknown
            assert all(count > 0 for count in payload["issue_summary"].values())
    if expected_verdict is None and expected_blocker is None:
        assert payload.get("issue_summary") is None


def test_governance_fallback_keeps_known_packet_blockers(simulation_result_api_env) -> None:
    response = simulation_result_api_env["client"].get(
        f"/api/v1/debug/runs/{simulation_result_api_env['core_run_id_secondary']}/governance"
    )
    assert response.status_code == 200
    payload = response.json()["debug"]
    assert payload.get("report_ref") is None
    assert payload["fallback_from_decision_packet"] is True
    assert payload["issue_summary"]["blocker_count"] == 1


@pytest.mark.parametrize(
    ("node_status", "selected_state", "projected_ref", "same_run", "expected"),
    [
        ("ok", "output", "output", True, True),
        ("ok", "output", None, True, True),
        ("skip", None, None, True, False),
        ("fail", None, None, True, None),
        ("ok", "other", "output", True, None),
        ("ok", "output", "other", True, None),
        ("ok", None, "output", True, None),
        ("ok", "output", "output", False, None),
    ],
)
def test_legal_execution_uses_selected_workflow_output_only(
    tmp_path: Path,
    node_status: str,
    selected_state: str | None,
    projected_ref: str | None,
    same_run: bool,
    expected: bool | None,
) -> None:
    tenant_id = "tenant-legal-status"
    cell_id = "cell-legal-status"
    run_id = "run-legal-status"
    store = FileSystemCAS(tmp_path / "cas")

    def put_ref(kind: str, schema_name: str, payload: dict[str, object]) -> ArtifactRef:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            return store.put_json(
                payload,
                PutOptions(
                    kind=kind,
                    media_type="application/json",
                    schema=SchemaInfo(name=schema_name, version="1.0"),
                    tenant_context=ArtifactTenantContextInfo(
                        tenant_id=tenant_id,
                        cell_id=cell_id,
                    ),
                ),
                return_selected_profile=True,
            )

    output_ref = LegalReportRef.model_validate(
        put_ref("lex.legal_report", "polisyos.lex.LegalReport", {"report": "legal"}).model_dump(
            mode="json"
        )
    )
    other_ref = LegalReportRef.model_validate(
        put_ref("lex.legal_report", "polisyos.lex.LegalReport", {"report": "other"}).model_dump(
            mode="json"
        )
    )
    node_artifacts = [output_ref] if node_status == "ok" else []
    skip_blocker = None
    if node_status == "skip":
        skip_blocker = SkippedNodeBlocker(
            node_id="scientist.node_legal_check@1.0.1",
            alias="legal_check",
            node_kind="governance",
            reason="The legal check was skipped.",
            missing_input="legal_input",
            owner="legal-check",
            phase="execute",
            downstream_impact="legal status remains unknown",
            allowed_profile="research",
            closeout_blocking_policy="block",
            scorecard_blocking_policy="block",
            approval_blocking_policy="block",
            public_export_blocking_policy="block",
        )
    report = WorkflowReport(
        workflow_id="legal-status-test",
        run_id=run_id if same_run else "run-legal-status-foreign",
        error_policy="fail_fast",
        status=node_status,
        nodes=[
            NodeRunRecord(
                alias="legal_check",
                node_id="scientist.node_legal_check@1.0.1",
                status=node_status,
                duration_ms=1,
                artifacts=node_artifacts,
                skip_blocker=skip_blocker,
            )
        ],
    )
    workflow_ref = put_ref(
        "scientist.workflow_report",
        "polisyos.scientist.orchestration.engine.WorkflowReport",
        report.model_dump(mode="json"),
    )
    run = SimpleNamespace(
        run_id=run_id,
        workflow_report_ref=workflow_ref,
        details=SimpleNamespace(
            tenant_id=tenant_id,
            cell_id=cell_id,
            root_artifacts=(workflow_ref, output_ref, other_ref),
            root_input_artifacts=(),
        ),
    )
    state_ref = {"output": output_ref, "other": other_ref}.get(selected_state)
    projected = {"output": output_ref, "other": other_ref}.get(projected_ref)
    state_payload = {
        "reports_index": (
            {"legal_report_ref": state_ref.model_dump(mode="json")} if state_ref is not None else {}
        )
    }
    projection_payload = {
        "links": (
            {"legal_report_ref": projected.model_dump(mode="json")} if projected is not None else {}
        )
    }

    debug = DebugService(store=store, timeline_service=object())
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        status = debug._legal_execution_status_from_selected_workflow(
            run,
            state_payload,
            projection_payload,
        )
    assert status is expected


def test_normative_applicability_ref_requires_unique_current_run_profile(tmp_path: Path) -> None:
    tenant_id = "tenant-normative-ref"
    cell_id = "cell-normative-ref"
    store = FileSystemCAS(tmp_path / "cas")

    def put_report(label: str) -> ArtifactRef:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            return store.put_json(
                {
                    "schema_version": "policyos.lex.normative_applicability_report.v1",
                    "label": label,
                },
                PutOptions(
                    kind="lex.normative_applicability_report",
                    media_type="application/json",
                    schema=SchemaInfo(
                        name="polisyos.lex.NormativeApplicabilityReport", version="1.0"
                    ),
                    tenant_context=ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id),
                ),
                return_selected_profile=True,
            )

    selected = put_report("selected")
    unrelated = put_report("unrelated")
    debug = DebugService(store=store, timeline_service=object())
    run = SimpleNamespace(
        details=SimpleNamespace(
            tenant_id=tenant_id,
            cell_id=cell_id,
            root_artifacts=(selected,),
            root_input_artifacts=(),
            manifest_ref=None,
        ),
        root_manifest_ref=None,
    )
    state = {
        "reports_index": {"normative_applicability_report_ref": selected.model_dump(mode="json")}
    }

    assert debug._normative_applicability_report_ref_from_state(run, state) == selected
    stale_state = {
        "reports_index": {"normative_applicability_report_ref": unrelated.model_dump(mode="json")}
    }
    assert debug._normative_applicability_report_ref_from_state(run, stale_state) is None
    malformed_state = {
        "reports_index": {
            "normative_applicability_report_ref": {
                **selected.model_dump(mode="json"),
                "kind": "lex.legal_report",
            }
        }
    }
    assert debug._normative_applicability_report_ref_from_state(run, malformed_state) is None


def test_governance_debug_denies_cross_tenant_before_returning_legal_refs(runtime_api_env) -> None:
    response = runtime_api_env["client"].get(
        f"/api/v1/debug/runs/{runtime_api_env['cross_tenant_run_id']}/governance"
    )
    assert response.status_code == 403
    assert "legal_report_ref" not in response.text
    assert '"legal_executed"' not in response.text


def test_run_errors_endpoint_aggregates_manifest_and_workflow_errors(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    response = client.get(f"/api/v1/debug/runs/{runtime_api_env['core_run_id']}/errors")
    assert response.status_code == 200

    errors = response.json()["errors"]
    codes = {item["code"] for item in errors}
    assert "run.failed" in codes
    assert "governance.blocked" in codes
    workflow_error = next(item for item in errors if item["code"] == "governance.blocked")
    assert workflow_error["details"]["api_token"] == _redacted_marker()


def test_feedback_endpoint_returns_feedback_loop(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    response = client.get(f"/api/v1/debug/runs/{runtime_api_env['core_run_id']}/feedback")
    assert response.status_code == 200

    payload = response.json()["feedback"]
    assert payload["feedback_loop"]["monitoring_contract_ref"] is not None
    assert payload["monitoring_contract"]["metrics"][0]["metric_id"] == "policy_cost"


def test_equilibria_endpoint_returns_multiplicity_report(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    response = client.get(f"/api/v1/debug/runs/{runtime_api_env['core_run_id']}/equilibria")
    assert response.status_code == 200

    payload = response.json()["equilibria"]
    assert payload["report_ref"]["artifact_id"] == runtime_api_env["equilibrium_report_artifact_id"]
    assert payload["report"]["model_id"] == "ks_lite_fixture"
    assert payload["report"]["global_diagnostics"]["num_equilibria"] == 1


def test_compare_endpoint_surfaces_law_delta(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    response = client.get(
        f"/api/v1/debug/runs/{runtime_api_env['core_run_id']}/compare/"
        f"{runtime_api_env['core_run_id_secondary']}"
    )
    assert response.status_code == 200

    payload = response.json()["compare"]
    assert payload["report"]["deltas"]["law"]["changed"] is True
    assert "law" in payload["report"]["root_cause"]


@pytest.mark.parametrize(
    ("quality_kind", "quality_schema", "quality_payload"),
    [
        (
            "fabric.retrieval_summary",
            SchemaInfo(name="polisyos.fabric.RetrievalSummary", version="1.0"),
            {
                "assessment_status": "not_assessed",
                "source": "debug_fixture",
                "source_refs": [],
                "observed_counts": {},
                "notes": [],
            },
        ),
        (
            "fabric.quality_report",
            SchemaInfo(name="polisyos.fabric.DataQualityReport", version="1.0"),
            {"status": "assessed_by_owner"},
        ),
    ],
)
def test_evidence_context_preserves_quality_ref_selected_by_snapshot(
    tmp_path,
    quality_kind,
    quality_schema,
    quality_payload,
) -> None:
    from polisyos.core.artifacts import input_ref_from_artifact_ref
    from polisyos.core.contracts.fabric import DataSnapshot
    from polisyos.runtime.quality.data_snapshot_lineage import (
        DataSnapshotLineageError,
        validate_data_snapshot_owner_lineage,
    )

    store = FileSystemCAS(tmp_path / "cas")
    payload_ref = store.put_json(
        {"metrics": [{"metric_id": "gdp"}]},
        PutOptions(
            kind="fabric.retrieval_payload",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.fabric.RetrievalPayload", version="1.0"),
        ),
        return_selected_profile=True,
    )
    if quality_kind == "fabric.retrieval_summary":
        quality_payload = {
            **quality_payload,
            "source_refs": [payload_ref.model_dump(mode="json")],
        }
    quality_ref = store.put_json(
        quality_payload,
        PutOptions(
            kind=quality_kind,
            media_type="application/json",
            schema=quality_schema,
        ),
        return_selected_profile=True,
    )
    snapshot = DataSnapshot(data_ref=payload_ref, quality_report_ref=quality_ref)
    snapshot_inputs = [
        input_ref_from_artifact_ref(payload_ref, role="data_ref"),
        input_ref_from_artifact_ref(quality_ref, role="quality_report_ref"),
    ]
    snapshot_ref = store.put_json(
        snapshot,
        PutOptions(
            kind=DataSnapshot.ARTIFACT_KIND,
            media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=snapshot_inputs,
        ),
        return_selected_profile=True,
    )
    validate_data_snapshot_owner_lineage(store, snapshot_ref, snapshot)
    state_payload = {
        "inputs": {"data_snapshot_ref": snapshot_ref.model_dump(mode="json")},
        "params": {
            "retrieval_context": {
                "auto_data_source_refs": {
                    "data_snapshot_ref": str(snapshot_ref.artifact_id),
                    "quality_report_ref": str(quality_ref.artifact_id),
                }
            }
        },
    }
    state_options = PutOptions(
        kind="scientist.experiment_state",
        media_type="application/json",
        schema=SchemaInfo(name="polisyos.scientist.ExperimentState", version="1.0"),
    )
    state_ref = store.put_json(state_payload, state_options)
    run = SimpleNamespace(
        run_id="run-summary-debug",
        source_kind="core_run",
        details=SimpleNamespace(
            control_job_id=None,
            tenant_id=None,
            cell_id=None,
            manifest_ref=None,
            root_artifacts=(),
            root_input_artifacts=(snapshot_ref,),
        ),
        experiment_state_ref=state_ref,
        decision_packet_ref=None,
    )

    context = DebugService(store=store, timeline_service=object()).get_run_evidence_context(run)

    assert context.data_snapshot_ref == snapshot_ref
    assert "data_snapshot_selected_view_not_established" not in context.warnings
    selected_quality_ref = context.materialization_refs["quality_report_ref"]
    assert selected_quality_ref == quality_ref
    assert selected_quality_ref.kind == quality_kind
    assert selected_quality_ref.manifest_profile_sha256 == quality_ref.manifest_profile_sha256

    # The same snapshot bytes with either owner edge removed are not an admitted
    # parent view, even though the child refs and the context's ID hints remain.
    for omitted_input in snapshot_inputs:
        malformed_ref = store.put_json(
            snapshot,
            PutOptions(
                kind=DataSnapshot.ARTIFACT_KIND,
                media_type=DataSnapshot.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=DataSnapshot.ARTIFACT_SCHEMA_NAME,
                    version=DataSnapshot.ARTIFACT_SCHEMA_VERSION,
                ),
                inputs=[edge for edge in snapshot_inputs if edge != omitted_input],
            ),
            return_selected_profile=True,
        )
        assert malformed_ref.artifact_id == snapshot_ref.artifact_id
        assert malformed_ref.manifest_profile_sha256 != snapshot_ref.manifest_profile_sha256
        with pytest.raises(
            DataSnapshotLineageError, match="data_snapshot_manifest_inputs_mismatch"
        ):
            validate_data_snapshot_owner_lineage(store, malformed_ref, snapshot)
        malformed_state_ref = store.put_json(
            {
                **state_payload,
                "inputs": {"data_snapshot_ref": malformed_ref.model_dump(mode="json")},
            },
            state_options,
        )
        malformed_run = SimpleNamespace(
            **{
                **vars(run),
                "experiment_state_ref": malformed_state_ref,
                "details": SimpleNamespace(
                    **{**vars(run.details), "root_input_artifacts": (malformed_ref,)}
                ),
            }
        )
        refused = DebugService(store=store, timeline_service=object()).get_run_evidence_context(
            malformed_run
        )
        assert refused.data_snapshot_ref is None
        assert "quality_report_ref" not in refused.materialization_refs
        assert "data_snapshot_selected_view_not_established" in refused.warnings


def test_evidence_context_does_not_infer_quality_owner_from_ids_alone(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    payload_ref = store.put_json(
        {"metrics": [{"metric_id": "gdp"}]},
        PutOptions(
            kind="fabric.retrieval_payload",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.fabric.RetrievalPayload", version="1.0"),
        ),
    )
    quality_ref = store.put_json(
        {"status": "assessed_by_owner"},
        PutOptions(
            kind="fabric.quality_report",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.fabric.DataQualityReport", version="1.0"),
        ),
    )
    from polisyos.core.contracts.fabric import DataSnapshot

    snapshot_ref = store.put_json(
        DataSnapshot(data_ref=payload_ref, quality_report_ref=quality_ref),
        PutOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.DataSnapshot", version="0.2.0"),
        ),
    )
    state_ref = store.put_json(
        {
            "params": {
                "retrieval_context": {
                    "auto_data_source_refs": {
                        "data_snapshot_ref": str(snapshot_ref.artifact_id),
                        "quality_report_ref": str(quality_ref.artifact_id),
                    }
                }
            }
        },
        PutOptions(
            kind="scientist.experiment_state",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.ExperimentState", version="1.0"),
        ),
    )
    run = SimpleNamespace(
        run_id="run-unselected-debug",
        source_kind="core_run",
        details=SimpleNamespace(
            control_job_id=None,
            tenant_id=None,
            cell_id=None,
            manifest_ref=None,
            root_artifacts=(),
            root_input_artifacts=(),
        ),
        experiment_state_ref=state_ref,
        decision_packet_ref=None,
    )

    context = DebugService(store=store, timeline_service=object()).get_run_evidence_context(run)

    assert context.data_snapshot_ref is None
    assert "quality_report_ref" not in context.materialization_refs
    assert "data_snapshot_selected_view_not_established" in context.warnings


@pytest.fixture
def simulation_result_api_env(tmp_path: Path, pytestconfig: pytest.Config):
    """Use a declared candidate catalog, with the real DebugService/CAS HTTP graph."""
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_catalog_serving_source,
    )
    from tests._helpers.runtime_http import (
        _build_registry_providers,
        build_runtime_api_env,
        close_runtime_api_env,
    )

    selection, _ = build_candidate_cycle_catalog_serving_source(tmp_path)
    env = build_runtime_api_env(
        tmp_path / "api",
        include_test_client=True,
        app_kwargs={
            "repo_root": Path(pytestconfig.rootpath).resolve(strict=True),
            "catalog_source_selection": selection,
            "container_overrides": RuntimeContainerOverrides(
                control_registry_providers=_build_registry_providers(
                    catalog_run_profile=selection.catalog_run_profile,
                ),
            ),
        },
    )
    try:
        yield env
    finally:
        close_runtime_api_env(env)


def _persist_debug_simulation_candidate_run(
    store,
    registry_bundle_ref: ArtifactRef,
    *,
    run_id: str,
    tenant_id: str,
    cell_id: str,
    simulation_result_ref: ArtifactRef,
    node_ref_payload_groups: list[list[dict[str, object]]],
    run_dir: Path,
) -> tuple[ArtifactRef, ArtifactRef, ArtifactRef]:
    """Persist selected state/report refs through the runtime store for the served route."""
    tenant_context = ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        state_ref = store.put_json(
            {
                "schema_version": "1.3",
                "run_id": run_id,
                "artifacts_index": {
                    "simulation_result_ref": simulation_result_ref.model_dump(mode="json")
                },
            },
            PutOptions(
                kind="scientist.experiment_state",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scientist.orchestration.engine.ExperimentState",
                    version="1.3",
                ),
                tenant_context=tenant_context,
            ),
            return_selected_profile=True,
        )
        workflow_report_ref = store.put_json(
            {
                "schema_version": "1.0",
                "workflow_id": "debug_simulation_profile_binding",
                "run_id": run_id,
                "status": "ok",
                "nodes": [
                    {
                        "alias": "simulate",
                        "node_id": f"test.simulate.row{index}@1.0.0",
                        "status": "ok",
                        "artifacts": node_ref_payloads,
                    }
                    for index, node_ref_payloads in enumerate(node_ref_payload_groups)
                ],
            },
            PutOptions(
                kind="scientist.workflow_report",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.scientist.orchestration.engine.WorkflowReport",
                    version="1.0",
                ),
                tenant_context=tenant_context,
            ),
            return_selected_profile=True,
        )
        run = RunContext.start(
            store=store,
            registry_bundle=registry_bundle_ref,
            run_dir=run_dir,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        run.add_output(state_ref)
        run.add_output(workflow_report_ref)
        run_manifest_ref = run.finalize(status="ok")

    from tests._helpers.runtime_http import _record_fixture_owner

    _record_fixture_owner(
        store,
        state_ref,
        workflow_report_ref,
        run_manifest_ref,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    return state_ref, workflow_report_ref, run_manifest_ref


def test_simulation_result_http_requires_exact_identity_for_every_same_id_node_ref(
    simulation_result_api_env,
) -> None:
    """Both selectors refuse conflicting refs or ambiguous rows before exposing a result."""
    cas_root = simulation_result_api_env["cas_root"]
    tenant_id = simulation_result_api_env["tenant_a"]
    cell_id = simulation_result_api_env["cell_a"]
    registry_bundle_ref = simulation_result_api_env["registry_bundle_ref"]
    client = simulation_result_api_env["client"]
    app = simulation_result_api_env["app"]
    assert isinstance(cas_root, Path)
    assert isinstance(tenant_id, str)
    assert isinstance(cell_id, str)
    assert isinstance(registry_bundle_ref, ArtifactRef)
    assert client is not None
    assert app is not None

    runtime_container = getattr(app.state, "runtime_container", None)
    runtime_context = getattr(runtime_container, "runtime_api_context", None)
    if runtime_context is None:
        runtime_context = app.state.runtime_api_ctx
    store = runtime_context.store

    tenant_context = ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        exec_plan_artifact = store.put_json(
            {"plan_id": "debug-simulation-profile-binding"},
            PutOptions(
                kind="foundry.exec_plan",
                media_type="application/json",
                tenant_context=tenant_context,
            ),
            return_selected_profile=True,
        )
        metrics_artifact = store.put_json(
            {"metrics": {"outcome": 1}},
            PutOptions(
                kind="foundry.metrics",
                media_type="application/json",
                tenant_context=tenant_context,
            ),
            return_selected_profile=True,
        )
        result = SimulationResult(
            schema_version="1.3",
            exec_plan_ref=ExecPlanRef(artifact_id=exec_plan_artifact.artifact_id),
            metrics_ref=MetricsRef(artifact_id=metrics_artifact.artifact_id),
        )
        result_payload = result.to_artifact_payload()

        def _result_profile(version: str) -> ArtifactRef:
            return store.put_json(
                result_payload,
                PutOptions(
                    kind=SimulationResult.ARTIFACT_KIND,
                    media_type=SimulationResult.ARTIFACT_MEDIA_TYPE,
                    schema=SchemaInfo(
                        name=SimulationResult.ARTIFACT_SCHEMA_NAME,
                        version="1.3",
                    ),
                    producer=ProducerInfo(
                        component="polisyos.tests.runtime.http.debug",
                        version=version,
                    ),
                    tenant_context=tenant_context,
                ),
                return_selected_profile=True,
            )

        profile_a = _result_profile("profile-a")
        profile_b = _result_profile("profile-b")

    assert profile_a.artifact_id == profile_b.artifact_id
    assert profile_a.manifest_profile_sha256 is not None
    assert profile_b.manifest_profile_sha256 is not None
    assert profile_a.manifest_profile_sha256 != profile_b.manifest_profile_sha256

    from tests._helpers.runtime_http import _record_fixture_owner

    _record_fixture_owner(
        store,
        exec_plan_artifact,
        metrics_artifact,
        profile_a,
        profile_b,
        tenant_id=tenant_id,
        cell_id=cell_id,
    )

    profileless_a = ArtifactRef(
        artifact_id=profile_a.artifact_id,
        kind=profile_a.kind,
        media_type=profile_a.media_type,
    )
    unavailable_b = ArtifactRef.model_validate(
        profile_a.model_dump(mode="json") | {"manifest_profile_sha256": "sha256:" + "f" * 64}
    )
    malformed_b = profile_a.model_dump(mode="json") | {
        "manifest_profile_sha256": "sha256:not-a-digest"
    }

    selection_forms = (("default", False), ("explicit", True))
    binding_cases = [
        ("same_ref", profile_a, [[profile_a]], 200, None),
        (
            "node_only_valid_b",
            profile_a,
            [[profile_b]],
            409,
            "simulation_result_node_binding_mismatch",
        ),
        (
            "node_only_unavailable_b",
            profile_a,
            [[unavailable_b]],
            409,
            "simulation_result_node_binding_mismatch",
        ),
        (
            "state_a_node_profile_absent",
            profile_a,
            [[profileless_a]],
            409,
            "simulation_result_node_binding_mismatch",
        ),
        (
            "mixed_a_and_valid_b",
            profile_a,
            [[profile_a, profile_b]],
            409,
            "simulation_result_node_binding_mismatch",
        ),
        (
            "mixed_a_and_malformed_b",
            profile_a,
            [[profile_a, malformed_b]],
            409,
            "simulation_result_node_binding_mismatch",
        ),
        ("state_and_node_unavailable_b", unavailable_b, [[unavailable_b]], 409, None),
        (
            "duplicate_alias_same_ref",
            profile_a,
            [[profile_a], [profile_a]],
            409,
            "simulation_result_node_binding_mismatch",
        ),
        (
            "duplicate_alias_a_then_b",
            profile_a,
            [[profile_a], [profile_b]],
            409,
            "simulation_result_node_binding_mismatch",
        ),
        (
            "duplicate_alias_b_then_a",
            profile_a,
            [[profile_b], [profile_a]],
            409,
            "simulation_result_node_binding_mismatch",
        ),
        (
            "duplicate_alias_a_then_malformed",
            profile_a,
            [[profile_a], [malformed_b]],
            409,
            "simulation_result_node_binding_mismatch",
        ),
        (
            "duplicate_alias_malformed_then_a",
            profile_a,
            [[malformed_b], [profile_a]],
            409,
            "simulation_result_node_binding_mismatch",
        ),
        (
            "duplicate_alias_a_then_absent_profile",
            profile_a,
            [[profile_a], [profileless_a]],
            409,
            "simulation_result_node_binding_mismatch",
        ),
        (
            "duplicate_alias_a_then_empty_artifacts",
            profile_a,
            [[profile_a], []],
            409,
            "simulation_result_node_binding_mismatch",
        ),
    ]
    cases = [
        (
            f"{case_name}_{selector_name}",
            state_ref,
            node_ref_groups,
            explicit,
            expected_status,
            expected_code,
        )
        for case_name, state_ref, node_ref_groups, expected_status, expected_code in binding_cases
        for selector_name, explicit in selection_forms
    ]

    for index, (
        case_name,
        state_ref,
        node_ref_groups,
        explicit,
        expected_status,
        expected_code,
    ) in enumerate(cases):
        run_id = f"R_debug_simulation_profile_binding_{index}"
        _persist_debug_simulation_candidate_run(
            store,
            registry_bundle_ref,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            simulation_result_ref=state_ref,
            node_ref_payload_groups=[
                [
                    value.model_dump(mode="json") if isinstance(value, ArtifactRef) else value
                    for value in node_refs
                ]
                for node_refs in node_ref_groups
            ],
            run_dir=cas_root / "runs" / run_id,
        )
        runtime_context.run_index.refresh(force=True)
        url = f"/api/v1/debug/runs/{run_id}/nodes/simulate/simulation-result"
        response = (
            client.get(url, params={"artifact_id": str(profile_a.artifact_id)})
            if explicit
            else client.get(url)
        )

        assert response.status_code == expected_status, f"{case_name}: {response.text}"
        assert response.headers["cache-control"] == "no-store"
        payload = response.json()
        if expected_status == 200:
            assert payload["debug"]["node_id"] == "test.simulate.row0@1.0.0"
            assert payload["debug"]["artifact_ref"]["artifact_id"] == str(profile_a.artifact_id)
            assert (
                payload["debug"]["artifact_ref"]["manifest_profile_sha256"]
                == profile_a.manifest_profile_sha256
            )
        else:
            assert "debug" not in payload, f"{case_name}: {payload}"
            if expected_code is not None:
                assert payload["code"] == expected_code, f"{case_name}: {payload}"
