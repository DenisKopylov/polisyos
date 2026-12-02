from __future__ import annotations

import json
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.testclient import TestClient

from polisyos.core.artifacts import artifact_ref_for_manifest, write_bytes_atomic
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.foundry import BasinMapRef, ContinuationBranch, ContinuationBranchRef
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http import container as runtime_container
from polisyos.runtime.http.access_audit import RuntimeDataAccessAuditTrail
from polisyos.runtime.http.dependencies import build_runtime_api_context, get_runtime_api_context
from polisyos.runtime.http.dev_identity_middleware import DevelopmentFixtureIdentityMiddleware
from polisyos.runtime.http.errors import install_exception_handlers
from polisyos.runtime.http.routes.analysis import router
from polisyos.runtime.http.security import build_fixture_identity_claims

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

    from polisyos.runtime.http.dependencies import RuntimeApiContext


def _analysis_client(context: RuntimeApiContext) -> TestClient:
    app = FastAPI()
    app.dependency_overrides[get_runtime_api_context] = lambda: context
    app.add_middleware(DevelopmentFixtureIdentityMiddleware)
    install_exception_handlers(app)
    app.include_router(router)
    return TestClient(app)


def test_continuation_reads_only_the_child_and_audits_the_requested_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Persist real sidecars and observe detached reads on a fresh Runtime context."""
    claims = build_fixture_identity_claims()
    writer = build_runtime_api_context(
        cas_root=tmp_path, core_runs_root=tmp_path / "runs", allow_unscoped_artifacts=True
    )
    branch = ContinuationBranch(
        branch_id="branch-owned",
        analysis_id="saved-logical-label",
        branch_kind="equilibrium",
        points=[{"point_id": "equilibrium-a", "state": {"income": 1.0}}],
    )
    prefix = "/api/v1/analysis"
    with _analysis_client(writer) as client:
        created = client.post(f"{prefix}/continuation", json=branch.model_dump(mode="json"))
        assert created.status_code == 200, created.text
        branch_ref = ContinuationBranchRef.model_validate(created.json())
        other_kind = client.post(
            f"{prefix}/basin-map",
            json={
                "basin_id": "detached_basin",
                "sampling_method": "enumeration",
                "state_projection": {"variables": ["income"], "reduced_dimension": 1},
            },
        )
        assert other_kind.status_code == 200, other_kind.text
        basin_ref = BasinMapRef.model_validate(other_kind.json())

    with tenant_scope(
        None, tenant_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", cell_id=claims.cell_id
    ):
        foreign_ref = writer.analysis.persist_continuation_branch(
            branch.model_copy(update={"branch_id": "branch-foreign"})
        )
    reader = build_runtime_api_context(
        cas_root=tmp_path, core_runs_root=tmp_path / "runs", allow_unscoped_artifacts=True
    )
    assert reader.analysis is not writer.analysis
    audit = RuntimeDataAccessAuditTrail(path=tmp_path / "continuation-reads.jsonl")
    monkeypatch.setattr(runtime_container, "resolve_runtime_access_audit", lambda _: audit)

    missing_id = "sha256:" + "0" * 64
    contexts = ("saved-logical-label", "other-logical-label", missing_id, "not-a-cas-id")
    with _analysis_client(reader) as client:
        for requested in contexts:
            response = client.get(f"{prefix}/{requested}/branch/{branch_ref.artifact_id}")
            assert response.status_code == 200, response.text
            assert ContinuationBranch.model_validate(response.json()) == branch

        scan = audit.scan_read_only()
        assert scan.audit_read_error_count == 0
        assert len(scan.entries) == len(contexts)
        for requested, event in zip(contexts, scan.entries, strict=True):
            assert event["method"] == "GET"
            assert event["resource_kind"] == "runtime.continuation_branch"
            assert event["resource_id"] == str(branch_ref.artifact_id)
            assert event["tenant_id"] == claims.tenant_id
            assert event["metadata"] == {
                "kind": "continuation_branch",
                "requested_analysis_id": requested,
                "analysis_relationship_status": "not_established",
            }

        omitted = client.get(f"{prefix}//branch/{branch_ref.artifact_id}")
        assert omitted.status_code == 404, omitted.text
        for child_id, status, code in (
            (foreign_ref.artifact_id, 404, "continuation_branch_not_found"),
            (missing_id, 404, "continuation_branch_not_found"),
            (basin_ref.artifact_id, 400, "invalid_continuation_branch"),
            ("not-a-cas-id", 400, "invalid_artifact_id"),
        ):
            refused = client.get(f"{prefix}/saved-logical-label/branch/{child_id}")
            assert refused.status_code == status, refused.text
            assert refused.json()["code"] == code

        store = FileSystemCAS(tmp_path).for_tenant(claims.tenant_id, claims.cell_id)
        selected_ref = artifact_ref_for_manifest(store.get_manifest(branch_ref))
        assert selected_ref.manifest_profile_sha256 is not None
        profile_path = store._manifest_path_for_ref(
            selected_ref.artifact_id, selected_ref.manifest_profile_sha256
        )
        original = profile_path.read_bytes()
        manifest = json.loads(original)
        manifest["canon"].pop("separators")
        try:
            write_bytes_atomic(profile_path, json.dumps(manifest, sort_keys=True).encode("utf-8"))
            refused = client.get(f"{prefix}/saved-logical-label/branch/{branch_ref.artifact_id}")
            assert refused.status_code == 409, refused.text
            assert refused.json()["code"] == "canon_profile_incomplete"
        finally:
            write_bytes_atomic(profile_path, original)
        assert audit.scan_read_only().entries == scan.entries
