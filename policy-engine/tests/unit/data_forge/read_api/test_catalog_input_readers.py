"""Reopen catalog publication and index selection through the runtime read API."""

from __future__ import annotations

from pathlib import Path

from polisyos.data_forge.kernel.embeddings import (
    GENERATION_SELECTOR_FILENAME,
    build_embedding_generation,
)
from polisyos.data_forge.read_api import catalog


def test_catalog_publish_reader_is_exported_and_reports_absent_publish_lineage(
    tmp_path: Path,
) -> None:
    assert "current_catalog_publish_receipt" in catalog.__all__
    assert callable(catalog.current_catalog_publish_receipt)

    database_path = tmp_path / "datasets" / "graph" / "dataset_catalog.duckdb"
    database_path.parent.mkdir(parents=True)
    database_path.touch()

    receipt = catalog.current_catalog_publish_receipt(database_path)

    assert receipt == {
        "state": "not_established",
        "reason": "producer_stage_state_absent",
    }


def test_embedding_input_reader_tracks_selected_files_and_legacy_fallback(
    tmp_path: Path,
) -> None:
    assert "embedding_generation_input_paths" in catalog.__all__
    assert callable(catalog.embedding_generation_input_paths)

    index_dir = tmp_path / "selected-index"
    legacy_embeddings_path = tmp_path / "legacy-embeddings.npz"
    legacy_index_path = tmp_path / "legacy-index.hnsw"
    legacy_embeddings_path.write_bytes(b"legacy embeddings")
    legacy_index_path.write_bytes(b"legacy index")

    build_embedding_generation(
        rows=[],
        index_dir=index_dir,
        embedding_model="fixture-model",
        embedding_device="cpu",
        embedding_dimension=2,
        legacy_embeddings_path=legacy_embeddings_path,
        legacy_index_path=legacy_index_path,
    )

    selected = catalog.embedding_generation_input_paths(
        index_dir,
        legacy_embeddings_path=legacy_embeddings_path,
        legacy_index_path=legacy_index_path,
    )
    manifest = catalog.embedding_generation_manifest(index_dir)

    assert manifest is not None
    metadata, manifest_paths = manifest
    assert metadata["status"] == "empty_generation"
    assert selected == manifest_paths
    assert selected[0] == index_dir / GENERATION_SELECTOR_FILENAME
    assert all(path.is_file() for path in selected)
    assert legacy_embeddings_path not in selected
    assert legacy_index_path not in selected

    legacy_dir = tmp_path / "legacy-index-dir"
    legacy_dir.mkdir()
    fallback = catalog.embedding_generation_input_paths(
        legacy_dir,
        legacy_embeddings_path=legacy_embeddings_path,
        legacy_index_path=legacy_index_path,
    )

    assert fallback == (
        legacy_dir / GENERATION_SELECTOR_FILENAME,
        legacy_embeddings_path,
        legacy_index_path,
    )
