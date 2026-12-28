"""Expose whether candidate capacity output consumes changed source measurements."""

from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import DataSnapshot
from polisyos.core.security import CellSpec, CellTier, tenant_scope
from polisyos.data_forge.read_api.catalog import build_slice0_fixture_catalog_graph
from polisyos.fabric.connectors.base import ConnectionConfig
from polisyos.fabric.data_plane.orchestrator import run_orchestrated_ingestion
from polisyos.fabric.ingestion.ingestion_providers import resolve_ingestion_dependencies
from polisyos.ir import persist_ncm_spec
from polisyos.runtime.http import dev_identity_middleware
from polisyos.runtime.http.security import build_fixture_identity_claims
from polisyos.runtime.quality.capacity_candidate_handoff import (
    CapacityCandidateSelection,
    resolve_capacity_candidate_comparison,
)
from polisyos.runtime.quality.problem_framing import ProblemFramingSelectionRequest
from polisyos.runtime.quality.search_scale import read_search_scale
from polisyos.runtime.quality.substrate_registry import CatalogServingSourceSelection
from tests._helpers.runtime_http import build_runtime_api_env, close_runtime_api_env
from tests.integration.runtime.http import test_nl_capacity_candidate_handoff as capacity_fixture


@pytest.mark.integration
def test_changed_south_completion_is_bound_but_does_not_change_candidate_numbers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A one-value source change leaves the declared candidate model unchanged."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("POLISYOS_LLM_SIMULATION_MODE", "1")
    monkeypatch.setenv("POLISYOS_CACHE_HOME", str(tmp_path / "cache"))
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1").cell_id
    author = build_fixture_identity_claims().model_copy(update={"cell_id": cell})
    monkeypatch.setattr(dev_identity_middleware, "build_fixture_identity_claims", lambda: author)

    catalog = tmp_path / "catalog"
    build_slice0_fixture_catalog_graph(catalog)
    env = build_runtime_api_env(
        tmp_path,
        app_kwargs={
            "catalog_source_selection": CatalogServingSourceSelection(
                snapshot_root=catalog,
                source_owner_root=catalog,
                database_relative_path=Path("catalog.duckdb"),
                catalog_run_profile="prod_full",
            ),
        },
    )
    try:
        client = env["client"]
        tenant = author.tenant_id
        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            store = FileSystemCAS(env["cas_root"], tenant_id=tenant, cell_id=cell)
            model_id = str(
                persist_ncm_spec(
                    ensure_ir_artifact_store(store),
                    capacity_fixture._capacity_model(),
                ).artifact_id
            )

        first = capacity_fixture._frame(client, 50, model_id)
        second = capacity_fixture._frame(client, 51, model_id, first.revision_ref)
        framing = ProblemFramingSelectionRequest(
            revision_ref=second.revision_ref,
            frame_id="allocation",
            frame_scope_ref=second.frame_scope_refs["allocation"],
        )

        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            original_snapshot = capacity_fixture._snapshot(tmp_path, store)
            source = tmp_path / "weekly-ledger.csv"
            source.write_text(
                "group,eligible,completed\nNorth,75,66\nSouth,45,31\n",
                encoding="utf-8",
            )
            changed_capture = run_orchestrated_ingestion(
                connector_manifest={
                    "datasets": [{"connector_id": "files.tabular", "dataset_id": source.stem}]
                },
                source="original fictional weekly QA ledger",
                license_name="local rehearsal",
                cas_root=store.root,
                connection_config=ConnectionConfig(url=source.as_uri()),
                ingestion_dependencies=resolve_ingestion_dependencies(
                    store_factory=lambda _: store
                ),
            )
            assert changed_capture.status == "completed"
            assert changed_capture.data_snapshot_ref is not None
            changed_snapshot = ArtifactRef.model_validate(
                changed_capture.data_snapshot_ref.model_dump(mode="json")
            )
            assert changed_snapshot != original_snapshot
            original_data = validate_core_model_json_artifact(
                DataSnapshot, store, original_snapshot
            )
            changed_data = validate_core_model_json_artifact(DataSnapshot, store, changed_snapshot)
            assert changed_data.data_ref != original_data.data_ref

            original_search, original_programs = capacity_fixture._search(
                store, original_snapshot, (first, second)
            )
            changed_search, changed_programs = capacity_fixture._search(
                store, changed_snapshot, (first, second)
            )
            original_profile = read_search_scale(store, original_search).profile
            changed_profile = read_search_scale(store, changed_search).profile
            assert original_profile is not None and changed_profile is not None
            original_model_ref = original_profile.model_ref
            changed_model_ref = changed_profile.model_ref
            assert original_model_ref.artifact_id == changed_model_ref.artifact_id
            assert original_model_ref.manifest_profile_sha256 is not None
            assert changed_model_ref.manifest_profile_sha256 is not None
            assert original_model_ref.manifest_profile_sha256 != (
                changed_model_ref.manifest_profile_sha256
            )
            assert original_profile.model_copy(update={"model_ref": changed_model_ref}) == (
                changed_profile
            )

            original_manifest = store.get_manifest(original_model_ref)
            changed_manifest = store.get_manifest(changed_model_ref)
            original_observation_edges = [
                edge for edge in original_manifest.inputs if edge.role == "observation"
            ]
            changed_observation_edges = [
                edge for edge in changed_manifest.inputs if edge.role == "observation"
            ]
            assert original_observation_edges == [
                input_ref_from_artifact_ref(original_snapshot, role="observation")
            ]
            assert changed_observation_edges == [
                input_ref_from_artifact_ref(changed_snapshot, role="observation")
            ]
            assert tuple(
                edge for edge in original_manifest.inputs if edge.role != "observation"
            ) == tuple(edge for edge in changed_manifest.inputs if edge.role != "observation")

            original_comparison = resolve_capacity_candidate_comparison(
                store,
                selection=CapacityCandidateSelection(
                    search_ref=original_search,
                    selected_program_id=original_programs[51],
                ),
                framing=framing,
                snapshot_ref=original_snapshot,
                tenant_id=tenant,
                cell_id=cell,
            )
            changed_comparison = resolve_capacity_candidate_comparison(
                store,
                selection=CapacityCandidateSelection(
                    search_ref=changed_search,
                    selected_program_id=changed_programs[51],
                ),
                framing=framing,
                snapshot_ref=changed_snapshot,
                tenant_id=tenant,
                cell_id=cell,
            )

        for comparison in (original_comparison, changed_comparison):
            assert "snapshot_derivation_not_established" in comparison.limits
            comparison.require_current_limits()
        assert original_comparison.selected.do == changed_comparison.selected.do
        assert original_comparison.selected.values == changed_comparison.selected.values
        assert original_comparison.selected.values == ((102, 31),)
        assert (
            original_comparison.selected.population_values
            == changed_comparison.selected.population_values
        )
        assert original_comparison.selected.population_values == ({"north": 61, "south": 36},)
    finally:
        close_runtime_api_env(env)
