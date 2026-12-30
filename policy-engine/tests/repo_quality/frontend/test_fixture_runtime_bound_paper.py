"""Semantic fixture contract for dashboard run-paper routes."""

from __future__ import annotations

import importlib
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest
from pydantic_core import PydanticSerializationError

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURE_SERVER = REPO_ROOT / "apps/runtime-dashboard/scripts/serve_fixture_runtime_api.py"
BOUND_ARTIFACT_KINDS = {
    "policyos.layer2_s2.design_record_v0",
    "policyos.layer2_s2.search_ledger",
    "policyos.pdc.run_bound_design_record_binding",
}


def _load_fixture_server() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ds11_fixture_runtime_api", FIXTURE_SERVER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dashboard_fixture_clerk_session_reads_a_verified_revision(tmp_path: Path) -> None:
    """Require the verifier on the Clerk path and preserve the ordinary fixture scope."""
    server = _load_fixture_server()
    env = server._build_dashboard_fixture_env(
        tmp_path,
        include_run_paper_fixtures=False,
        include_bound_run_paper_fixture=False,
        include_test_client=True,
        include_verified_clerk_session=True,
    )
    path = "/api/v1/_dashboard_fixture_clerk/auth/me"
    try:
        ordinary = env["client"].get("/api/v1/auth/me")
        first = env["client"].get(path)
        second = env["client"].get(path)
        missing = env["client"].get(path, headers={"Authorization": ""})
        fixture = next(item for item in env["app"].user_middleware if "bearer" in item.kwargs)
        signed_input, signature = fixture.kwargs["bearer"].rsplit(".", 1)
        different = "B" if signature.startswith("A") else "A"
        invalid = env["client"].get(
            path,
            headers={"Authorization": f"Bearer {signed_input}.{different}{signature[1:]}"},
        )
    finally:
        server._close_dashboard_fixture_env(env)

    assert ordinary.status_code == 200
    assert ordinary.json()["user_id"] == "fixture-analyst"
    assert "auth_session_revision" not in ordinary.json()
    assert first.status_code == second.status_code == 200
    identity = first.json()
    revision = identity["auth_session_revision"]
    assert revision.startswith("sha256:") and len(revision) == 71
    assert second.json()["auth_session_revision"] == revision
    assert identity["tenant_id"] == ordinary.json()["tenant_id"]
    assert identity["cell_id"] == ordinary.json()["cell_id"]
    assert identity["user_id"] == "fixture-clerk-analyst"
    assert "runs.launch" in identity["permissions"]
    assert missing.status_code == invalid.status_code == 401
    assert missing.json()["code"] == "missing_bearer_token"
    assert invalid.json()["code"] == "invalid_token"
    assert "auth_session_revision" not in invalid.json()


def test_fixture_metadata_json_serializes_real_artifact_refs_and_selected_profile(
    tmp_path: Path,
) -> None:
    """Keep nested fixture references typed through the metadata JSON boundary."""
    from polisyos.core.artifacts import ArtifactRef

    server = _load_fixture_server()
    env = server._build_dashboard_fixture_env(
        tmp_path,
        include_run_paper_fixtures=False,
        include_bound_run_paper_fixture=False,
        include_test_client=True,
    )
    try:
        metadata = {
            key: value
            for key, value in env.items()
            if key
            not in {
                "app",
                "client",
                "cas_root",
                "_runtime_http_catalog_fixture",
                "_dashboard_fixture_monkeypatch",
            }
        }
        registry_ref = metadata["registry_bundle_ref"]
        assert isinstance(registry_ref, ArtifactRef)
        selected_profile_ref = registry_ref.model_copy(
            update={"manifest_profile_sha256": "sha256:" + "b" * 64}
        )
        metadata["selected_profile_ref"] = selected_profile_ref

        encoded = server._serialize_fixture_metadata(metadata)
        decoded = json.loads(encoded)

        assert decoded["registry_bundle_ref"] == registry_ref.model_dump(mode="json")
        assert decoded["selected_profile_ref"] == selected_profile_ref.model_dump(mode="json")
    finally:
        server._close_dashboard_fixture_env(env)


def test_fixture_metadata_json_rejects_unknown_objects() -> None:
    """Do not stringify unsupported fixture values at the server boundary."""
    server = _load_fixture_server()

    with pytest.raises(PydanticSerializationError):
        server._serialize_fixture_metadata({"unknown": object()})


def test_dashboard_fixture_publishes_one_content_bound_s2_run_paper(
    tmp_path: Path,
) -> None:
    """Require a current packet/claim readback without granting authority."""
    server = _load_fixture_server()
    env = server._build_dashboard_fixture_env(
        tmp_path,
        include_run_paper_fixtures=True,
        include_bound_run_paper_fixture=True,
        include_test_client=True,
    )
    try:
        run_id = env["run_paper_bound_run_id"]
        tenant_a = env["tenant_a"]
        cell_a = env["cell_a"]
        response = env["client"].get(f"/api/v1/runs/{run_id}/paper")
        negative_response = env["client"].get(f"/api/v1/runs/{env['core_run_id']}/paper")
    finally:
        server._close_dashboard_fixture_env(env)

    assert response.status_code == 200, response.text
    packet = response.json()
    case = packet["case_record"]
    binding = case["design_record_binding"]
    basis = packet["basis_binding"]
    assert run_id == "packet-snapshot"
    assert case["availability"] == "record_available_authority_abstaining"
    assert case["authority_projection"] == "abstained"
    assert binding["run_id"] == run_id == packet["run"]["run_id"]
    assert binding["tenant_id"] == tenant_a == packet["run"]["tenant_id"]
    assert binding["cell_id"] == cell_a
    assert basis["run_id"] == run_id
    assert basis["tenant_id"] == tenant_a
    assert basis["cell_id"] == cell_a
    assert basis["authority_purpose"] == "decision_packet_claim_head_linkage"
    assert basis["binding_status"] == "current"
    assert basis["predicate_class"] == "recomputed"
    assert basis["decision_validity_status"] == "active"
    assert basis["decision_validity_review_required"] is False
    assert basis["claim_currentness"] == "current"
    assert basis["claim_bridge_pending"] is False
    assert basis["completed_batch_denominator_established"] is True
    assert basis["claim_predicate_class"] == "independently_reconciled"
    assert basis["claim_head_ref"] is not None
    assert basis["claim_ledger_ref"] is not None
    assert basis["may_authorize"] is False
    assert basis["issues"] == []
    linked_kinds = [link["artifact_ref"]["kind"] for link in packet["artifact_links"]]
    assert {kind for kind in linked_kinds if kind in BOUND_ARTIFACT_KINDS} == (BOUND_ARTIFACT_KINDS)
    assert all(linked_kinds.count(kind) == 1 for kind in BOUND_ARTIFACT_KINDS)

    assert negative_response.status_code == 200, negative_response.text
    negative_basis = negative_response.json()["basis_binding"]
    assert negative_basis["binding_status"] == "limited"
    assert negative_basis["predicate_class"] == "not_established"
    assert "decision_packet_not_registered" in negative_basis["issues"]
    assert negative_basis["may_authorize"] is False


def test_bound_run_paper_fixture_is_opt_in_and_preserves_default_run_population(
    tmp_path: Path,
) -> None:
    """Keep the S2 report witness out of unrelated Playwright and visual suites."""
    server = _load_fixture_server()
    default_env = server._build_dashboard_fixture_env(
        tmp_path / "default",
        include_run_paper_fixtures=False,
        include_bound_run_paper_fixture=False,
        include_test_client=True,
    )
    try:
        default_runs = default_env["client"].get("/api/v1/runs?limit=100").json()["runs"]
    finally:
        server._close_dashboard_fixture_env(default_env)

    bound_env = server._build_dashboard_fixture_env(
        tmp_path / "bound",
        include_run_paper_fixtures=False,
        include_bound_run_paper_fixture=True,
        include_test_client=True,
    )
    try:
        bound_runs = bound_env["client"].get("/api/v1/runs?limit=100").json()["runs"]
    finally:
        server._close_dashboard_fixture_env(bound_env)

    bound_run_id = "packet-snapshot"
    assert "run_paper_bound_run_id" not in default_env
    assert all(row["run_id"] != bound_run_id for row in default_runs)
    assert bound_env["run_paper_bound_run_id"] == bound_run_id
    assert [row["run_id"] for row in bound_runs].count(bound_run_id) == 1
    assert len(bound_runs) == len(default_runs) + 1


def test_visual_run_paper_fixtures_bind_three_distinct_s2_records(
    tmp_path: Path,
) -> None:
    """Make each governed visual case reach the authority-abstaining arm."""
    server = _load_fixture_server()
    env = server._build_dashboard_fixture_env(
        tmp_path,
        include_run_paper_fixtures=True,
        include_bound_run_paper_fixture=False,
        include_test_client=True,
    )
    try:
        run_ids = [
            env["run_paper_bound_run_id"],
            env["run_paper_empty_run_id"],
            env["run_paper_growth_run_id"],
        ]
        responses = [env["client"].get(f"/api/v1/runs/{run_id}/paper") for run_id in run_ids]
    finally:
        server._close_dashboard_fixture_env(env)

    assert all(response.status_code == 200 for response in responses), [
        response.text for response in responses
    ]
    packets = [response.json() for response in responses]
    cases = [packet["case_record"] for packet in packets]
    assert [packet["run"]["run_id"] for packet in packets] == run_ids
    assert all(case["availability"] == "record_available_authority_abstaining" for case in cases)
    assert all(case["authority_projection"] == "abstained" for case in cases)
    assert [case["design_record_binding"]["run_id"] for case in cases] == run_ids
    assert (
        len({case["design_record_binding"]["design_record_content_digest"] for case in cases}) == 3
    )
    for packet in packets:
        linked_kinds = [link["artifact_ref"]["kind"] for link in packet["artifact_links"]]
        assert all(linked_kinds.count(kind) == 1 for kind in BOUND_ARTIFACT_KINDS)
    growth_kinds = [link["artifact_ref"]["kind"] for link in packets[2]["artifact_links"]]
    assert growth_kinds.count("test.run_paper_growth_output") == 64
    assert len(packets[2]["artifact_links"]) == len(packets[1]["artifact_links"]) + 64
