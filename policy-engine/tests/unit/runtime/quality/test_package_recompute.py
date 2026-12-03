"""Semantic checks for joint capacity and exact revision through native Foundry."""

from __future__ import annotations

from collections import defaultdict, deque
from typing import TYPE_CHECKING, Literal

import pytest

from polisyos.core.artifacts import FileSystemCAS, ensure_ir_artifact_store
from polisyos.ir import load_ncm_spec_default_view, persist_ncm_spec
from polisyos.runtime.quality.package_recompute import (
    PackageRecomputeRead,
    PackageRecomputeRequest,
    PackageScaleMeasure,
    PackageScaleNorm,
    PackageScaleProgram,
    PackageScaleResource,
    _edges,
    _open_run,
    _put,
    _request_refs,
    _run_refs,
    execute_package_recompute,
    persist_package_scale_norm,
    persist_package_scale_program,
    persist_package_scale_resource,
    read_package_recompute,
)

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactRef

YEAR = 2026


def make_program(size: int, shape: Literal["sparse", "dense"]) -> PackageScaleProgram:
    """Build a deterministic four-layer benchmark with real shared and feedback roles."""
    width = (size + 3) // 4
    measures = []
    for index in range(size):
        band, column = divmod(index, width)
        if shape == "dense":
            offsets = range(min(4, width))
            uses_norm = band == 0 and column % 5 != 0
            uses_release = band == 0 and column % 4 != 3
        else:
            offsets = (0, 1) if column % 4 == 0 and width > 1 else (0,)
            uses_norm = band == 0 and column < max(1, width // 10)
            uses_release = band == 0 and width // 2 <= column < width // 2 + max(1, width // 8)
        measures.append(
            PackageScaleMeasure(
                measure_id=f"delivery-{index:04d}",
                base_slots=2 + index % 7,
                uses_norm=uses_norm,
                uses_resource_release=uses_release,
                predecessor_ids=tuple(
                    f"delivery-{(band - 1) * width + (column + offset) % width:04d}"
                    for offset in offsets
                    if band > 0
                ),
            )
        )
    return PackageScaleProgram(package_id=f"{shape}-{size}", year=YEAR, measures=tuple(measures))


def selected_sources(store: FileSystemCAS, program: PackageScaleProgram) -> PackageRecomputeRequest:
    """Select the independent baseline norm, resource and authored service program."""
    return PackageRecomputeRequest(
        program_ref=persist_package_scale_program(store, program),
        norm_ref=persist_package_scale_norm(
            store,
            PackageScaleNorm(version="norm-r1", year=YEAR, mandatory_slots=4),
        ),
        resource_ref=persist_package_scale_resource(
            store,
            PackageScaleResource(
                version="resource-r1",
                year=YEAR,
                released_slots=3,
                available_slots=40 * len(program.measures),
            ),
        ),
    )


def oracles(
    program: PackageScaleProgram,
    norm_slots: int,
    released_slots: int,
    *,
    changed: Literal["norm", "resource"],
) -> tuple[dict[str, int], tuple[str, ...]]:
    """Evaluate path contributions and traverse an independent reverse incidence map."""
    authored = {measure.measure_id: measure for measure in program.measures}
    children: dict[str, set[str]] = defaultdict(set)
    seeds: set[str] = set()
    for measure in authored.values():
        for parent in measure.predecessor_ids:
            children[parent].add(measure.measure_id)
        if (changed == "norm" and measure.uses_norm) or (
            changed == "resource" and measure.uses_resource_release
        ):
            seeds.add(measure.measure_id)
    affected = set(seeds)
    todo = deque(seeds)
    while todo:
        for new in children[todo.popleft()] - affected:
            affected.add(new)
            todo.append(new)

    def contribution(measure_id: str) -> int:
        measure = authored[measure_id]
        own = (
            measure.base_slots
            + norm_slots * measure.uses_norm
            + released_slots * measure.uses_resource_release
        )
        return own + sum(map(contribution, measure.predecessor_ids))

    return {name: contribution(name) for name in authored}, tuple(
        name for name in authored if name in affected
    )


def read(
    path: Path,
    ref: ArtifactRef,
    request: PackageRecomputeRequest,
) -> PackageRecomputeRead:
    """Open through a fresh artifact store and exact request selection."""
    return read_package_recompute(FileSystemCAS(path), ref, expected_request=request)


def _small() -> PackageScaleProgram:
    return PackageScaleProgram(
        package_id="joined-small",
        year=YEAR,
        measures=(
            PackageScaleMeasure(measure_id="permit", base_slots=2, uses_norm=True),
            PackageScaleMeasure(measure_id="intake", base_slots=3, uses_resource_release=True),
            PackageScaleMeasure(
                measure_id="retrofit", base_slots=5, predecessor_ids=("permit", "intake")
            ),
            PackageScaleMeasure(
                measure_id="inspection", base_slots=7, predecessor_ids=("retrofit",)
            ),
            PackageScaleMeasure(
                measure_id="follow-up", base_slots=11, predecessor_ids=("inspection",)
            ),
            PackageScaleMeasure(measure_id="outreach", base_slots=13),
        ),
    )


def test_joint_conflict_and_sparse_revisions_match_independent_oracles(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    program = _small()
    request = selected_sources(store, program)
    baseline = execute_package_recompute(store, request)
    original = read(tmp_path, baseline, request)
    assert original.measure_slots == {
        "permit": 6,
        "intake": 6,
        "retrofit": 17,
        "inspection": 24,
        "follow-up": 35,
        "outreach": 13,
    }
    assert original.signed_slot_shortfall == -139

    norm = persist_package_scale_norm(
        store, PackageScaleNorm(version="norm-r2", year=YEAR, mandatory_slots=9)
    )
    resource = persist_package_scale_resource(
        store,
        PackageScaleResource(
            version="resource-r2", year=YEAR, released_slots=5, available_slots=80
        ),
    )
    for changed, updates in (
        ("norm", {"norm_ref": norm}),
        ("resource", {"resource_ref": resource}),
    ):
        warm_request = request.model_copy(
            update=updates | {"mode": "selective", "baseline_run_ref": baseline}
        )
        cold_request = warm_request.model_copy(update={"mode": "full"})
        warm_ref = execute_package_recompute(store, warm_request)
        cold_ref = execute_package_recompute(store, cold_request)
        warm = read(tmp_path, warm_ref, warm_request)
        cold = read(tmp_path, cold_ref, cold_request)
        values, affected = oracles(
            program, warm.norm.mandatory_slots, warm.resource.released_slots, changed=changed
        )
        assert warm.measure_slots == cold.measure_slots == values
        assert warm.affected_measure_ids == cold.affected_measure_ids == affected
        assert set(affected) == {
            name for name, value in values.items() if original.measure_slots[name] != value
        }
        assert warm.slots_requested == cold.slots_requested == sum(values.values())
        assert (
            warm.signed_slot_shortfall
            == cold.signed_slot_shortfall
            == sum(values.values()) - warm.slots_available
        )
        assert warm.conflict_ref == cold.conflict_ref
        assert warm.measure_slots["follow-up"] != original.measure_slots["follow-up"]
        assert len(warm.calculated_node_ids) < len(cold.calculated_node_ids)


def test_unknown_edges_force_full_evaluation_with_limited_coverage(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    program = _small().model_copy(update={"unresolved_dependency_ids": ("follow-up",)})
    request = selected_sources(store, program)
    baseline = execute_package_recompute(store, request)
    norm = persist_package_scale_norm(
        store, PackageScaleNorm(version="norm-r2", year=YEAR, mandatory_slots=9)
    )
    revision = request.model_copy(
        update={"norm_ref": norm, "mode": "selective", "baseline_run_ref": baseline}
    )
    view = read(tmp_path, execute_package_recompute(store, revision), revision)
    assert view.coverage == "limited_by_unresolved_dependencies"
    assert view.effective_mode == "conservative_full"
    assert len(view.affected_measure_ids) == len(program.measures)
    assert view.authority == "candidate_only"


def test_revision_with_no_consumers_reuses_the_exact_joint_result(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path)
    program = _small()
    program = program.model_copy(
        update={
            "measures": tuple(
                row.model_copy(update={"uses_norm": False}) for row in program.measures
            )
        }
    )
    request = selected_sources(store, program)
    baseline = execute_package_recompute(store, request)
    original = read(tmp_path, baseline, request)
    norm = persist_package_scale_norm(
        store, PackageScaleNorm(version="unused-norm-r2", year=YEAR, mandatory_slots=9)
    )
    revision = request.model_copy(
        update={"norm_ref": norm, "mode": "selective", "baseline_run_ref": baseline}
    )
    view = read(tmp_path, execute_package_recompute(store, revision), revision)
    assert view.effective_mode == "unchanged"
    assert view.native_model_ref is None
    assert not view.calculated_node_ids and not view.affected_measure_ids
    assert view.measure_slots == original.measure_slots
    assert view.signed_slot_shortfall == original.signed_slot_shortfall


def test_same_completed_size_rejects_independent_copies_and_dropped_descendant(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path)
    program = _small()
    request = selected_sources(store, program)
    baseline = execute_package_recompute(store, request)
    norm = persist_package_scale_norm(
        store, PackageScaleNorm(version="norm-r2", year=YEAR, mandatory_slots=9)
    )
    revision = request.model_copy(
        update={"norm_ref": norm, "mode": "selective", "baseline_run_ref": baseline}
    )
    revised_ref = execute_package_recompute(store, revision)
    original = _open_run(store, revised_ref)
    previous = _open_run(store, baseline)
    wrong_results = original.results | {"follow-up": previous.results["follow-up"]}
    omitted = original.model_copy(update={"results": wrong_results})
    assert len(omitted.results) == len(original.results)
    assert omitted.calculated_node_ids == original.calculated_node_ids
    with pytest.raises(ValueError, match="exact selected native dependencies"):
        read(tmp_path, _put(store, "run", omitted, _run_refs(omitted)), revision)

    independent_program = program.model_copy(
        update={
            "measures": tuple(
                measure.model_copy(update={"predecessor_ids": ()}) for measure in program.measures
            )
        }
    )
    independent_request = revision.model_copy(
        update={
            "program_ref": persist_package_scale_program(store, independent_program),
            "baseline_run_ref": None,
            "mode": "full",
        }
    )
    independent_ref = execute_package_recompute(store, independent_request)
    independent = _open_run(store, independent_ref)
    assert len(independent.results) == len(original.results)
    with pytest.raises(ValueError, match="independently selected request"):
        read(tmp_path, independent_ref, revision)

    # Hold the exact selected input manifest, recorded schedule and completion
    # cardinality fixed. Replace just the native graph by the independent one.
    assert original.native is not None and independent.native is not None
    ir_store = ensure_ir_artifact_store(store)
    independent_model = load_ncm_spec_default_view(ir_store, independent.native.model_ref)
    rebound = persist_ncm_spec(ir_store, independent_model, inputs=_edges(_request_refs(revision)))
    assert list(store.get_manifest(rebound).inputs) == _edges(_request_refs(revision))
    disguised = original.model_copy(
        update={"native": original.native.model_copy(update={"model_ref": rebound})}
    )
    with pytest.raises(ValueError, match="native model, variants or selected dependencies differ"):
        read(tmp_path, _put(store, "run", disguised, _run_refs(disguised)), revision)
