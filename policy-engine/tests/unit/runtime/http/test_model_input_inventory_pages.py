"""Complete, bounded-memory control-store inventory pages."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import polisyos.runtime.http.services.control_plane_store as store_module
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from tests.unit.runtime.http.test_control_plane_store_evaluation_frontier import (
    _generic_ref,
    _generic_selected_evaluation,
)
from tests.unit.runtime.http.test_control_plane_store_generic_initial import (
    _create_job,
    _initial_frontier_bundle,
    _lease_job,
)


def _insert_selected_frontier(
    store: ControlPlaneStore,
    tmp_path: Path,
    *,
    source_job_id: str,
    candidate_id: str,
    design_problem_ref: str,
) -> str:
    from polisyos.runtime.quality.acquisition_evaluation import (
        GenericModelInputEvaluationBasisV1,
        GenericModelInputEvaluationDecisionV1,
    )

    key = store_module.GenericModelInputEvaluationFrontierKey(
        tenant_id="tenant-a",
        cell_id="cell-a",
        source_job_id=source_job_id,
        design_problem_ref=design_problem_ref,
        candidate_id=candidate_id,
    )
    value = store_module.GenericModelInputEvaluationFrontierValue(
        basis_ref=_generic_ref(
            tmp_path, "inventory-selected-basis", GenericModelInputEvaluationBasisV1.ARTIFACT_KIND
        ),
        basis_content_hash="sha256:" + "b" * 64,
        selected_evaluation=_generic_selected_evaluation(
            tmp_path, action_job_id="inventory-action", suffix="inventory-selected"
        ),
        selection_decision_ref=_generic_ref(
            tmp_path,
            "inventory-selected-decision",
            GenericModelInputEvaluationDecisionV1.ARTIFACT_KIND,
        ),
    )
    record = store_module._generic_model_input_frontier_record(key=key, revision=1, value=value)
    with sqlite3.connect(store._sqlite_path) as connection:
        connection.execute(
            """
            INSERT INTO runtime_generic_model_input_evaluation_frontier_versions (
                tenant_id, cell_id, source_job_id, design_problem_ref, candidate_id,
                family, revision, frontier_ref, basis_ref_json, basis_content_hash,
                selected_evaluation_json, selected_evaluation_content_hash,
                selection_decision_ref_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                key.tenant_id,
                key.cell_id,
                key.source_job_id,
                key.design_problem_ref,
                key.candidate_id,
                key.family,
                record.revision,
                record.frontier_ref,
                store_module._generic_model_input_frontier_json(
                    value.basis_ref.model_dump(mode="json")
                ),
                value.basis_content_hash,
                store_module._generic_model_input_frontier_json(
                    value.selected_evaluation.model_dump(mode="json")
                ),
                value.selected_evaluation_content_hash,
                store_module._generic_model_input_frontier_json(
                    value.selection_decision_ref.model_dump(mode="json")
                ),
                "2026-11-15T00:00:00+00:00",
            ),
        )
    return record.frontier_ref


def test_job_inventory_pages_stream_in_order_and_generation_covers_late_rows(
    tmp_path: Path,
) -> None:
    path = tmp_path / "job-inventory.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=path)
    run_id = "inventory-run"
    for index in range(35):
        _create_job(store, job_id=f"job-{index:03}", run_id=run_id)

    page_ids: list[str] = []
    generation: str | None = None
    for offset in range(0, 35, 9):
        rows, raw_count, total, page_generation = store.page_jobs_by_run_and_kind(
            run_id=run_id,
            kind="natural_language_run",
            limit=9,
            offset=offset,
        )
        assert total == 35
        assert raw_count == len(rows) == min(9, 35 - offset)
        assert page_generation == page_generation.lower()
        assert len(page_generation) == 64
        assert all(character in "0123456789abcdef" for character in page_generation)
        if generation is None:
            generation = page_generation
        assert page_generation == generation
        page_ids.extend(row.job_id for row in rows)

    assert page_ids == [f"job-{index:03}" for index in range(35)]
    small_page, _, _, same_generation = store.page_jobs_by_run_and_kind(
        run_id=run_id,
        kind="natural_language_run",
        limit=1,
        offset=34,
    )
    assert tuple(row.job_id for row in small_page) == ("job-034",)
    assert same_generation == generation

    _create_job(store, job_id="job-late", run_id=run_id)
    _, _, late_total, late_generation = store.page_jobs_by_run_and_kind(
        run_id=run_id,
        kind="natural_language_run",
        limit=9,
        offset=0,
    )
    assert late_total == 36
    assert late_generation != generation

    store.upsert_progress(job_id="job-late", progress={"late": True})
    _, _, _, changed_generation = store.page_jobs_by_run_and_kind(
        run_id=run_id,
        kind="natural_language_run",
        limit=9,
        offset=0,
    )
    assert changed_generation != late_generation

    with sqlite3.connect(path) as connection:
        connection.execute("DELETE FROM control_job_progress WHERE job_id = ?", ("job-late",))
        connection.execute("DELETE FROM control_job_events WHERE job_id = ?", ("job-late",))
        connection.execute("DELETE FROM control_jobs WHERE job_id = ?", ("job-late",))
    _, _, after_delete_total, after_delete_generation = store.page_jobs_by_run_and_kind(
        run_id=run_id,
        kind="natural_language_run",
        limit=9,
        offset=0,
    )
    assert after_delete_total == 35
    assert after_delete_generation == generation


def test_generic_pages_count_raw_denominator_and_candidate_lookup_is_exact(
    tmp_path: Path,
) -> None:
    path = tmp_path / "generic-inventory.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=path)
    job = _create_job(store, job_id="generic-source", run_id="generic-run")
    worker, attempt = _lease_job(store, job, "generic-worker")
    candidate_a = _initial_frontier_bundle(tmp_path, job, candidate_id="candidate-a")
    candidate_b = _initial_frontier_bundle(tmp_path, job, candidate_id="candidate-b")
    with store.job_execution_fence(job_id=job.job_id, worker_id=worker, attempt=attempt):
        store.complete_job(
            job_id=job.job_id,
            run_id=job.run_id,
            generic_model_input_initial_frontiers=(candidate_b[4], candidate_a[4]),
        )

    first_page, raw_count, total, generation = (
        store.page_generic_model_input_initial_frontiers_by_source(
            tenant_id="tenant-a",
            cell_id="cell-a",
            source_job_id=job.job_id,
            limit=1,
            offset=0,
        )
    )
    second_page, second_raw_count, second_total, second_generation = (
        store.page_generic_model_input_initial_frontiers_by_source(
            tenant_id="tenant-a",
            cell_id="cell-a",
            source_job_id=job.job_id,
            limit=1,
            offset=1,
        )
    )
    assert raw_count == second_raw_count == 1
    assert total == second_total == 2
    assert generation == second_generation
    assert len(first_page) + len(second_page) == 2
    assert tuple(row.key.candidate_id for row in (*first_page, *second_page)) == (
        "candidate-a",
        "candidate-b",
    )

    initial_generation = generation
    selected_ref = _insert_selected_frontier(
        store,
        tmp_path,
        source_job_id=job.job_id,
        candidate_id="candidate-a",
        design_problem_ref="sha256:" + "c" * 64,
    )
    _, _, late_total, late_generation = store.page_generic_model_input_initial_frontiers_by_source(
        tenant_id="tenant-a",
        cell_id="cell-a",
        source_job_id=job.job_id,
        limit=2,
        offset=0,
    )
    assert late_total == 3
    assert late_generation != initial_generation
    raw_pages = [
        store.page_generic_model_input_initial_frontiers_by_source(
            tenant_id="tenant-a",
            cell_id="cell-a",
            source_job_id=job.job_id,
            limit=1,
            offset=offset,
        )
        for offset in range(late_total)
    ]
    assert all(page[1] == 1 and page[2] == late_total for page in raw_pages)
    assert len({page[3] for page in raw_pages}) == 1
    assert tuple(row.key.candidate_id for page in raw_pages for row in page[0]) == (
        "candidate-a",
        "candidate-b",
    )

    candidate_rows, candidate_count = (
        store.read_generic_model_input_initial_frontiers_for_candidate(
            tenant_id="tenant-a",
            cell_id="cell-a",
            source_job_id=job.job_id,
            candidate_id="candidate-a",
        )
    )
    assert candidate_count == 2
    assert len(candidate_rows) == 1
    assert candidate_rows[0].key.candidate_id == "candidate-a"
    no_rows, no_count = store.read_generic_model_input_initial_frontiers_for_candidate(
        tenant_id="tenant-a",
        cell_id="cell-a",
        source_job_id=job.job_id,
        candidate_id="absent",
    )
    assert no_rows == ()
    assert no_count == 0

    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE runtime_generic_model_input_evaluation_frontier_versions "
            "SET created_at = ? WHERE frontier_ref = ?",
            ("2026-11-16T00:00:00+00:00", selected_ref),
        )
    _, _, _, changed_generation = store.page_generic_model_input_initial_frontiers_by_source(
        tenant_id="tenant-a",
        cell_id="cell-a",
        source_job_id=job.job_id,
        limit=2,
        offset=0,
    )
    assert changed_generation != late_generation

    with sqlite3.connect(path) as connection:
        connection.execute(
            "DELETE FROM runtime_generic_model_input_evaluation_frontier_versions "
            "WHERE frontier_ref = ?",
            (selected_ref,),
        )
    _, _, after_delete_total, after_delete_generation = (
        store.page_generic_model_input_initial_frontiers_by_source(
            tenant_id="tenant-a",
            cell_id="cell-a",
            source_job_id=job.job_id,
            limit=2,
            offset=0,
        )
    )
    assert after_delete_total == 2
    assert after_delete_generation == initial_generation


def test_inventory_page_validation_and_out_of_window_job_decode(tmp_path: Path) -> None:
    path = tmp_path / "inventory-validation.sqlite3"
    store = ControlPlaneStore(backend="sqlite", sqlite_path=path)
    run_id = "validation-run"
    for job_id in ("job-a", "job-b"):
        _create_job(store, job_id=job_id, run_id=run_id)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE control_jobs SET method_execution_selection_json = ? WHERE job_id = ?",
            ("{bad json", "job-b"),
        )

    rows, _, total, _ = store.page_jobs_by_run_and_kind(
        run_id=run_id,
        kind="natural_language_run",
        limit=1,
        offset=0,
    )
    assert tuple(row.job_id for row in rows) == ("job-a",)
    assert total == 2
    with pytest.raises(json.JSONDecodeError):
        store.page_jobs_by_run_and_kind(
            run_id=run_id,
            kind="natural_language_run",
            limit=1,
            offset=1,
        )
    with pytest.raises(ValueError, match="model_input_inventory_page_limit_invalid"):
        store.page_jobs_by_run_and_kind(
            run_id=run_id,
            kind="natural_language_run",
            limit=129,
            offset=0,
        )
    with pytest.raises(ValueError, match="model_input_inventory_page_offset_invalid"):
        store.page_generic_model_input_initial_frontiers_by_source(
            tenant_id="tenant-a",
            cell_id="cell-a",
            source_job_id="source",
            limit=1,
            offset=-1,
        )
    empty_rows, empty_count, empty_total, empty_generation = (
        store.page_generic_model_input_initial_frontiers_by_source(
            tenant_id="tenant-a",
            cell_id="cell-a",
            source_job_id="source",
            limit=1,
            offset=0,
        )
    )
    assert empty_rows == ()
    assert empty_count == empty_total == 0
    assert len(empty_generation) == 64
