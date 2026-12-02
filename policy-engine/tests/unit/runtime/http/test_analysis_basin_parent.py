from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.testclient import TestClient

from polisyos.core.contracts.foundry import AttractorAnalysisRequest
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.dependencies import (
    build_runtime_api_context,
    get_runtime_api_context,
)
from polisyos.runtime.http.dev_identity_middleware import DevelopmentFixtureIdentityMiddleware
from polisyos.runtime.http.errors import install_exception_handlers
from polisyos.runtime.http.routes.analysis import router
from polisyos.runtime.http.security import build_fixture_identity_claims

if TYPE_CHECKING:
    from pathlib import Path


def test_basin_map_read_requires_the_persisted_analysis_parent(tmp_path: Path) -> None:
    """Reopen the selected basin, refusing an unrelated parent with identical measures."""
    claims = build_fixture_identity_claims()
    writer = build_runtime_api_context(
        cas_root=tmp_path,
        core_runs_root=tmp_path / "runs",
        allow_unscoped_artifacts=True,
    )
    request = AttractorAnalysisRequest(
        variable_ids=["income"],
        trajectories=[[[0.0] for _ in range(12)], [[1.0] for _ in range(12)]],
        seeds=[17, 23],
        persist_artifact=True,
    )
    with tenant_scope(None, tenant_id=claims.tenant_id, cell_id=claims.cell_id):
        analysis, analysis_ref, basin_ref = writer.analysis.analyze_attractors(request)
        sibling, sibling_ref, sibling_basin_ref = writer.analysis.analyze_attractors(
            request.model_copy(update={"seeds": [41, 43]})
        )
    with tenant_scope(
        None, tenant_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", cell_id=claims.cell_id
    ):
        _, foreign_ref, _ = writer.analysis.analyze_attractors(
            request.model_copy(update={"seeds": [47, 53]})
        )
    assert analysis.analysis_id == sibling.analysis_id
    assert analysis_ref is not None and sibling_ref is not None and foreign_ref is not None
    assert basin_ref is not None and sibling_basin_ref is not None
    assert analysis_ref.artifact_id != sibling_ref.artifact_id
    assert basin_ref.artifact_id != sibling_basin_ref.artifact_id

    reader = build_runtime_api_context(
        cas_root=tmp_path,
        core_runs_root=tmp_path / "runs",
        allow_unscoped_artifacts=True,
    )
    assert reader.analysis is not writer.analysis
    app = FastAPI()
    app.dependency_overrides[get_runtime_api_context] = lambda: reader
    app.add_middleware(DevelopmentFixtureIdentityMiddleware)
    install_exception_handlers(app)
    app.include_router(router)

    with TestClient(app) as client:
        prefix = "/api/v1/analysis"
        own = client.get(f"{prefix}/{analysis_ref.artifact_id}/basin/{basin_ref.artifact_id}")
        other = client.get(
            f"{prefix}/{sibling_ref.artifact_id}/basin/{sibling_basin_ref.artifact_id}"
        )
        assert own.status_code == other.status_code == 200
        assert own.json()["analysis_id"] == other.json()["analysis_id"]
        assert own.json()["basin_measure_estimates"] == other.json()["basin_measure_estimates"]

        for parent_id, status, code in (
            (str(sibling_ref.artifact_id), 404, "basin_map_not_found"),
            (str(foreign_ref.artifact_id), 404, "basin_map_not_found"),
            ("sha256:" + "0" * 64, 404, "basin_map_not_found"),
            ("not-a-sha256-id", 400, "invalid_artifact_id"),
            (str(sibling_basin_ref.artifact_id), 400, "invalid_basin_map"),
        ):
            refused = client.get(f"{prefix}/{parent_id}/basin/{basin_ref.artifact_id}")
            assert refused.status_code == status, refused.text
            assert refused.json()["code"] == code
