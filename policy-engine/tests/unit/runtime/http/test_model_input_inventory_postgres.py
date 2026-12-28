"""Real-PostgreSQL proofs for bounded model-input inventory scans."""

from __future__ import annotations

import importlib
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import polisyos.runtime.http.services.control_plane_store as store_module
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from tests.unit.runtime.http.test_control_plane_store_generic_initial import (
    _create_job,
    _initial_frontier_bundle,
    _lease_job,
    _persist_record,
    _rehash_record,
    _sha,
)

pytest_plugins = ("tests.unit.runtime.http.test_runtime_postgres_linearizability",)


@pytest.fixture
def named_cursor_fetches(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, int]:
    """Record fetchmany calls and require the actual PostgreSQL named cursor path."""
    fetches: dict[str, int] = {}
    original = ControlPlaneStore._inventory_fetch_batch

    def _record(cursor: Any, columns: tuple[str, ...]) -> list[dict[str, Any]]:
        cursor_name = getattr(cursor, "name", None)
        assert isinstance(cursor_name, str) and cursor_name.startswith("polisyos_inventory_")
        fetches[cursor_name] = fetches.get(cursor_name, 0) + 1
        return original(cursor, columns)

    monkeypatch.setattr(
        ControlPlaneStore,
        "_inventory_fetch_batch",
        staticmethod(_record),
    )
    return fetches


def _postgres_store(postgres_dsn: str, tmp_path: Path) -> ControlPlaneStore:
    store = ControlPlaneStore(
        backend="postgres",
        sqlite_path=tmp_path / "unused-postgres-inventory.sqlite3",
        postgres_dsn=postgres_dsn,
    )
    assert store.backend == "postgres"
    return store


def _same_candidate_other_design(
    tmp_path: Path,
    source: store_module.GenericModelInputInitialFrontierCAS,
) -> store_module.GenericModelInputInitialFrontierCAS:
    """Build a second valid initial frontier for the same candidate in another design."""
    design_problem_ref = _sha("postgres-inventory-other-design")
    design_problem_basis_ref = _sha("postgres-inventory-other-design-basis")
    basis_fields = {
        field: getattr(source.basis, field)
        for field in type(source.basis).model_fields
        if field != "content_hash"
    }
    basis_fields["design_problem_ref"] = design_problem_ref
    basis_fields["design_problem_basis_ref"] = design_problem_basis_ref
    basis = _rehash_record(type(source.basis), basis_fields)
    basis_ref = _persist_record(tmp_path, basis)

    decision_fields = {
        field: getattr(source.decision, field)
        for field in type(source.decision).model_fields
        if field != "content_hash"
    }
    decision_fields["design_problem_ref"] = design_problem_ref
    decision_fields["design_problem_basis_ref"] = design_problem_basis_ref
    decision_fields["current_basis_ref"] = basis_ref
    decision = _rehash_record(type(source.decision), decision_fields)
    decision_ref = _persist_record(tmp_path, decision)

    return store_module.GenericModelInputInitialFrontierCAS(
        key=replace(source.key, design_problem_ref=design_problem_ref),
        decision_ref=decision_ref,
        decision=decision,
        basis=basis,
    )


def test_postgres_control_job_inventory_streams_multiple_batches_and_binds_digest(
    postgres_dsn: str,
    tmp_path: Path,
    named_cursor_fetches: dict[str, int],
) -> None:
    """Read ordered job pages with a named cursor across the full inventory."""
    suffix = uuid.uuid4().hex
    store = _postgres_store(postgres_dsn, tmp_path)
    run_id = f"inventory-run-{suffix}"
    job_ids = tuple(
        f"inventory-job-{index:03}-{suffix}"
        for index in range(store_module._INVENTORY_SCAN_BATCH_SIZE + 2)
    )
    jobs = tuple(_create_job(store, job_id=job_id, run_id=run_id) for job_id in job_ids)

    page_ids: list[str] = []
    generation: str | None = None
    for offset in range(0, len(job_ids), 7):
        rows, raw_count, total, page_generation = store.page_jobs_by_run_and_kind(
            run_id=run_id,
            kind="natural_language_run",
            limit=7,
            offset=offset,
        )
        expected_count = min(7, len(job_ids) - offset)
        assert total == len(job_ids)
        assert raw_count == len(rows) == expected_count
        generation = page_generation if generation is None else generation
        assert page_generation == generation
        page_ids.extend(row.job_id for row in rows)

    assert tuple(page_ids) == job_ids
    sought, raw_count, total, seek_generation = store.page_jobs_by_run_and_kind(
        run_id=run_id,
        kind="natural_language_run",
        limit=3,
        offset=store_module._INVENTORY_SCAN_BATCH_SIZE - 1,
    )
    seek_offset = store_module._INVENTORY_SCAN_BATCH_SIZE - 1
    assert tuple(row.job_id for row in sought) == job_ids[seek_offset : seek_offset + 3]
    assert raw_count == 3 and total == len(job_ids)
    assert seek_generation == generation

    store.upsert_progress(job_id=jobs[-1].job_id, progress={"inventory_revision": "changed"})
    _, _, changed_total, changed_generation = store.page_jobs_by_run_and_kind(
        run_id=run_id,
        kind="natural_language_run",
        limit=7,
        offset=0,
    )
    assert changed_total == total
    assert changed_generation != generation
    assert named_cursor_fetches
    assert all(fetch_count >= 2 for fetch_count in named_cursor_fetches.values())


def test_postgres_initial_frontier_inventory_orders_seeks_and_counts_ambiguity(
    postgres_dsn: str,
    tmp_path: Path,
    named_cursor_fetches: dict[str, int],
) -> None:
    """Page >32 actual frontier rows, bind their digest, and count duplicate subjects."""
    suffix = uuid.uuid4().hex
    store = _postgres_store(postgres_dsn, tmp_path)
    job = _create_job(
        store,
        job_id=f"inventory-source-{suffix}",
        run_id=f"inventory-run-{suffix}",
    )
    worker_id, attempt = _lease_job(store, job, f"inventory-worker-{suffix}")
    unique_candidate_count = store_module._INVENTORY_SCAN_BATCH_SIZE + 1
    initial_frontiers = [
        _initial_frontier_bundle(
            tmp_path,
            job,
            candidate_id=f"candidate-{index:03}",
        )[4]
        for index in range(unique_candidate_count)
    ]
    duplicate = _same_candidate_other_design(tmp_path, initial_frontiers[0])
    initial_frontiers.append(duplicate)
    with store.job_execution_fence(job_id=job.job_id, worker_id=worker_id, attempt=attempt):
        store.complete_job(
            job_id=job.job_id,
            run_id=job.run_id,
            generic_model_input_initial_frontiers=tuple(initial_frontiers),
        )

    scope = {
        "tenant_id": "tenant-a",
        "cell_id": "cell-a",
        "source_job_id": job.job_id,
    }
    all_records: list[Any] = []
    generation: str | None = None
    for offset in range(0, len(initial_frontiers), 7):
        rows, raw_count, total, page_generation = (
            store.page_generic_model_input_initial_frontiers_by_source(
                **scope,
                limit=7,
                offset=offset,
            )
        )
        expected_count = min(7, len(initial_frontiers) - offset)
        assert total == unique_candidate_count + 1
        assert raw_count == len(rows) == expected_count
        generation = page_generation if generation is None else generation
        assert page_generation == generation
        all_records.extend(rows)

    order_keys = tuple(
        (
            row.key.design_problem_ref,
            row.key.candidate_id,
            row.key.family,
            row.frontier_ref,
        )
        for row in all_records
    )
    assert order_keys == tuple(sorted(order_keys))
    sought, raw_count, total, seek_generation = (
        store.page_generic_model_input_initial_frontiers_by_source(
            **scope,
            limit=3,
            offset=store_module._INVENTORY_SCAN_BATCH_SIZE - 1,
        )
    )
    seek_offset = store_module._INVENTORY_SCAN_BATCH_SIZE - 1
    assert tuple(row.frontier_ref for row in sought) == tuple(
        row.frontier_ref for row in all_records[seek_offset : seek_offset + 3]
    )
    assert raw_count == 3 and total == unique_candidate_count + 1
    assert seek_generation == generation

    ambiguous, ambiguous_count = store.read_generic_model_input_initial_frontiers_for_candidate(
        **scope,
        candidate_id="candidate-000",
    )
    unique, unique_count = store.read_generic_model_input_initial_frontiers_for_candidate(
        **scope,
        candidate_id="candidate-001",
    )
    assert ambiguous_count == len(ambiguous) == 2
    assert {row.key.design_problem_ref for row in ambiguous} == {
        initial_frontiers[0].key.design_problem_ref,
        duplicate.key.design_problem_ref,
    }
    assert unique_count == len(unique) == 1

    psycopg = importlib.import_module("psycopg")
    with psycopg.connect(postgres_dsn) as connection:
        connection.execute(
            "UPDATE runtime_generic_model_input_evaluation_frontier_versions "
            "SET created_at = %s WHERE frontier_ref = %s",
            (datetime(2099, 1, 1, tzinfo=UTC), all_records[-1].frontier_ref),
        )
    _, _, changed_total, changed_generation = (
        store.page_generic_model_input_initial_frontiers_by_source(
            **scope,
            limit=7,
            offset=0,
        )
    )
    assert changed_total == total
    assert changed_generation != generation
    assert any(fetch_count >= 2 for fetch_count in named_cursor_fetches.values())
