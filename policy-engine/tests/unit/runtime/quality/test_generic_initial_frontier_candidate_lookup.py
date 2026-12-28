from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.runtime.quality.acquisition_evaluation import (
    GenericModelInputInitialEvaluation,
    _find_generic_initial_frontier_for_execution,
)


def _ref(digit: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=ArtifactID.from_sha256_hex(digit * 64),
        kind="runtime.quality.generic_cycle_simulation_n5_execution",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "f" * 64,
    )


def _frontier(candidate_id: str, execution_ref: ArtifactRef) -> object:
    return SimpleNamespace(
        key=SimpleNamespace(
            tenant_id="tenant",
            cell_id="cell",
            source_job_id="job",
            candidate_id=candidate_id,
        ),
        revision=1,
        selected_evaluation=GenericModelInputInitialEvaluation.model_construct(
            execution_ref=execution_ref
        ),
    )


class _ExactCandidateLookup:
    def __init__(self, rows: tuple[object, ...], raw_match_count: int) -> None:
        self.rows = rows
        self.raw_match_count = raw_match_count
        self.calls: list[tuple[str, str, str, str]] = []

    def read_generic_model_input_initial_frontiers_for_candidate(
        self,
        *,
        tenant_id: str,
        cell_id: str,
        source_job_id: str,
        candidate_id: str,
    ) -> tuple[tuple[object, ...], int]:
        self.calls.append((tenant_id, cell_id, source_job_id, candidate_id))
        return self.rows, self.raw_match_count


def test_finds_exact_candidate_with_one_scoped_lookup() -> None:
    execution_ref = _ref("1")
    frontier = _frontier("candidate", execution_ref)
    database = _ExactCandidateLookup((frontier,), 1)

    selected = _find_generic_initial_frontier_for_execution(
        database,
        tenant_id="tenant",
        cell_id="cell",
        source_job_id="job",
        candidate_id="candidate",
        execution_ref=execution_ref,
    )

    assert selected is frontier
    assert database.calls == [("tenant", "cell", "job", "candidate")]


@pytest.mark.parametrize(
    ("rows", "raw_count", "expected_code"),
    [
        (
            (_frontier("candidate", _ref("2")),),
            1,
            "generic_initial_reconciliation_selector_conflict",
        ),
        (
            (_frontier("candidate", _ref("1")), _frontier("candidate", _ref("1"))),
            2,
            "generic_initial_reconciliation_selector_ambiguous",
        ),
        (
            (_frontier("candidate", _ref("1")),),
            2,
            "generic_initial_reconciliation_selector_ambiguous",
        ),
    ],
)
def test_rejects_mismatched_or_ambiguous_exact_candidate(
    rows: tuple[object, ...], raw_count: int, expected_code: str
) -> None:
    database = _ExactCandidateLookup(rows, raw_count)

    with pytest.raises(ValueError, match=expected_code):
        _find_generic_initial_frontier_for_execution(
            database,
            tenant_id="tenant",
            cell_id="cell",
            source_job_id="job",
            candidate_id="candidate",
            execution_ref=_ref("1"),
        )


@pytest.mark.parametrize(("rows", "raw_count"), [((), 0), ((), 1)])
def test_absent_or_non_initial_candidate_stays_absent(
    rows: tuple[object, ...], raw_count: int
) -> None:
    database = _ExactCandidateLookup(rows, raw_count)

    selected = _find_generic_initial_frontier_for_execution(
        database,
        tenant_id="tenant",
        cell_id="cell",
        source_job_id="job",
        candidate_id="candidate",
        execution_ref=_ref("1"),
    )

    assert selected is None


@pytest.mark.parametrize(
    ("rows", "raw_count"),
    [((object(),), -1), ((object(), object(), object()), 3), ((object(),), 1)],
)
def test_rejects_invalid_owner_lookup_shape(rows: tuple[object, ...], raw_count: int) -> None:
    database = _ExactCandidateLookup(rows, raw_count)

    with pytest.raises(ValueError, match="generic_initial_reconciliation_selector_lookup_invalid"):
        _find_generic_initial_frontier_for_execution(
            database,
            tenant_id="tenant",
            cell_id="cell",
            source_job_id="job",
            candidate_id="candidate",
            execution_ref=_ref("1"),
        )


def test_finds_candidate_beyond_the_old_128_row_prefix_in_sqlite(tmp_path: Path) -> None:
    from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
    from tests.unit.runtime.http.test_control_plane_store_generic_initial import (
        _create_job,
        _initial_frontier_bundle,
        _lease_job,
    )

    store = ControlPlaneStore(backend="sqlite", sqlite_path=tmp_path / "candidate-lookup.sqlite3")
    job = _create_job(store, job_id="wide-job", run_id="wide-run")
    worker, attempt = _lease_job(store, job, "wide-worker")
    bundles = tuple(
        _initial_frontier_bundle(tmp_path, job, candidate_id=f"candidate-{index:03d}")
        for index in range(130)
    )
    selected_candidate = "candidate-129"
    selected_execution_ref = bundles[-1][1].execution_ref

    with store.job_execution_fence(job_id=job.job_id, worker_id=worker, attempt=attempt):
        store.complete_job(
            job_id=job.job_id,
            run_id=job.run_id,
            generic_model_input_initial_frontiers=tuple(bundle[4] for bundle in bundles),
        )

    selected = _find_generic_initial_frontier_for_execution(
        store,
        tenant_id="tenant-a",
        cell_id="cell-a",
        source_job_id=job.job_id,
        candidate_id=selected_candidate,
        execution_ref=selected_execution_ref,
    )

    assert selected is not None
    assert selected.key.candidate_id == selected_candidate
    assert type(selected.selected_evaluation) is GenericModelInputInitialEvaluation
    assert selected.selected_evaluation.execution_ref == selected_execution_ref
    with pytest.raises(
        ValueError,
        match="generic_initial_reconciliation_selector_conflict",
    ):
        _find_generic_initial_frontier_for_execution(
            store,
            tenant_id="tenant-a",
            cell_id="cell-a",
            source_job_id=job.job_id,
            candidate_id=selected_candidate,
            execution_ref=_ref("e"),
        )
