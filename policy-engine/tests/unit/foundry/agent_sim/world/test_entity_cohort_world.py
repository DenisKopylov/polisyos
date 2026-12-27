"""Bind synthetic cross-sectional targets to real split rows and cohort scopes."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.fabric.entity_resolution import (
    AdministrativeChange,
    EntityMatchStore,
    EntityRecord,
    SimulationSource,
    WeightedEntityMatchResolver,
    persist_simulation_source,
    simulation_basis_ref,
)
from polisyos.foundry.agent_sim.world import SyntheticWorld, SyntheticWorldDGP, WorldFamily
from polisyos.foundry.agent_sim.world.targets import register_entity_distributional_targets

if TYPE_CHECKING:
    from polisyos.core.artifacts.manifest import ArtifactRef

_CHANGE = date(2026, 7, 1)


def _source_case(
    store: FileSystemCAS,
) -> tuple[list[EntityRecord], list[ArtifactRef], ArtifactRef, str]:
    records = [
        EntityRecord(
            source=source,
            namespace="programmes",
            entity_id="programme-17",
            canonical_name="Допомога",
            name_locale="uk",
            territory="north",
            provenance_ref=f"fixture:{source}:programme-17",
            valid_from=date(2026, 1, 1),
            valid_until=date(2026, 12, 31),
        )
        for source in ("town", "district")
    ]
    resolver = WeightedEntityMatchResolver()
    candidate = resolver.resolve(records, min_confidence=0)[0]
    source_refs = [
        persist_simulation_source(
            store,
            SimulationSource(
                record=record,
                change=AdministrativeChange(
                    role="predecessor" if index == 0 else "successor",
                    counterpart_scope_id=records[1 - index].scope_id,
                    effective_from=_CHANGE,
                ),
            ),
        )
        for index, record in enumerate(records)
    ]
    batch_ref = EntityMatchStore(store).persist_candidates([candidate], method=resolver.method)
    return records, source_refs, batch_ref, candidate.match_id


def test_seeded_world_split_cohort_basis_tracks_values_assignment_and_split(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    records, source_refs, batch_ref, match_id = _source_case(store)
    world = SyntheticWorld.from_spec(
        SyntheticWorldDGP(
            world_id="sw.test.entity-cohort.cross-sectional",
            family=WorldFamily.CROSS_SECTIONAL,
            seed=20261216,
            n_units=80,
            n_features=3,
        )
    )
    sample = world.sample(split="test", n=None, observed=True, format="python")
    assert sample.row_count > 0
    outcomes = np.asarray(sample.columns["outcome"], dtype=float)
    scope_ids = tuple(record.scope_id for record in records)
    row_scope_ids = tuple(scope_ids[index % len(scope_ids)] for index in range(sample.row_count))

    def register(
        *,
        selected_split: str,
        selected_rows: tuple[str, ...],
        day: date = _CHANGE,
        declared_sample_day: date = _CHANGE,
        review: ArtifactRef | None = None,
    ) -> dict[str, dict[str, Any]]:
        return world.register_distributional_targets_for_split(
            store=store,
            source_refs=source_refs,
            batch_ref=batch_ref,
            match_id=match_id,
            override_ref=review,
            as_of=day,
            sample_as_of=declared_sample_day,
            split=selected_split,
            outcome_column="outcome",
            row_scope_ids=selected_rows,
        )

    targets = register(selected_split="test", selected_rows=row_scope_ids)
    means = targets["distributional.subgroup_means"]
    receipt = means["cohort_resolution"]
    assert receipt["reason"] == "current_review_missing"
    assert receipt["groups"] == {scope_id: scope_id for scope_id in scope_ids}
    actual_means = dict(zip(means["coords"]["group"], means["values"], strict=True))
    expected_means = {
        scope_id: float(np.mean(outcomes[np.asarray(row_scope_ids) == scope_id]))
        for scope_id in scope_ids
    }
    assert actual_means == pytest.approx(expected_means)
    assert means["resolved_group_sample_counts"] == {
        scope_id: row_scope_ids.count(scope_id) for scope_id in scope_ids
    }
    assert len(set(actual_means.values())) == 2
    assert sum(
        actual_means[key] * means["resolved_group_sample_counts"][key] for key in scope_ids
    ) == pytest.approx(float(np.sum(outcomes)))

    basis = means["sample_basis"]
    assert basis["as_of"] == _CHANGE.isoformat()
    assert basis["sample_as_of"] == _CHANGE.isoformat()
    assert basis["scope_ids"] == sorted(scope_ids)
    world_basis = means["world_sample_basis"]
    assert world_basis["world_id"] == world.spec.world_id
    assert world_basis["family"] == WorldFamily.CROSS_SECTIONAL.value
    assert world_basis["seed"] == world.spec.seed
    assert world_basis["config_hash"] == world.spec.config_hash()
    assert world_basis["split"] == "test"
    assert world_basis["row_count"] == sample.row_count
    assert world_basis["observed_hash"] == world.artifact(split="test").observed_hash
    assert world_basis["row_scope_ids"] == list(row_scope_ids)
    assert sum(world_basis["scope_row_counts"].values()) == sample.row_count

    review_store = EntityMatchStore(store)
    (candidate,) = review_store.load_candidates(batch_ref).candidates
    approval = review_store.persist_override(
        candidate,
        status="accepted",
        actor="scenario-reviewer",
        reason="Apply reciprocal notices to the simulated split",
        provenance_ref=str(batch_ref.artifact_id),
        merge_governance_ref=simulation_basis_ref(batch_ref, source_refs[0], source_refs[1]),
    )
    accepted = register(selected_split="test", selected_rows=row_scope_ids, review=approval)
    merged = accepted["distributional.subgroup_means"]
    assert merged["coords"]["group"] == [scope_ids[1]]
    assert merged["values"] == pytest.approx([float(outcomes.mean())])
    assert merged["resolved_group_sample_counts"] == {scope_ids[1]: sample.row_count}
    assert merged["values"][0] * merged["resolved_group_sample_counts"][
        scope_ids[1]
    ] == pytest.approx(float(np.sum(outcomes)))
    assert merged["sample_basis"] == basis
    assert merged["world_sample_basis"]["sha256"] != world_basis["sha256"]
    assert merged["cohort_resolution"]["reason"] == "reciprocal_change_in_simulation"
    assert merged["cohort_resolution"]["authoritative_for"] == []
    assert set(merged["cohort_resolution"]["may_not_use_for"]) == {
        "canonical_merge",
        "publication",
        "beneficiary_selection",
    }
    for outside in (_CHANGE - timedelta(days=1), date(2027, 1, 1)):
        unchanged = register(
            selected_split="test",
            selected_rows=row_scope_ids,
            review=approval,
            day=outside,
            declared_sample_day=outside,
        )["distributional.subgroup_means"]
        assert unchanged["cohort_resolution"]["reason"] == "outside_change_window"
        assert unchanged["coords"] == means["coords"]
        assert unchanged["values"] == means["values"]

    grouped_samples = {
        scope_id: outcomes[np.asarray(row_scope_ids) == scope_id].tolist() for scope_id in scope_ids
    }
    changed_values = {scope_id: list(values) for scope_id, values in grouped_samples.items()}
    changed_values[scope_ids[0]][0] += 1.0
    changed_value_targets = register_entity_distributional_targets(
        store=store,
        source_refs=source_refs,
        batch_ref=batch_ref,
        match_id=match_id,
        override_ref=None,
        as_of=_CHANGE,
        sample_as_of=_CHANGE,
        samples=changed_values,
    )
    assert (
        changed_value_targets["distributional.subgroup_means"]["sample_basis"]["sha256"]
        != basis["sha256"]
    )

    later_day = _CHANGE + timedelta(days=1)
    changed_day_targets = register(
        selected_split="test",
        selected_rows=row_scope_ids,
        day=later_day,
        declared_sample_day=later_day,
    )
    assert (
        changed_day_targets["distributional.subgroup_means"]["sample_basis"]["sha256"]
        != basis["sha256"]
    )
    with pytest.raises(ValueError, match="sample_as_of_mismatch"):
        register(
            selected_split="test",
            selected_rows=row_scope_ids,
            day=_CHANGE,
            declared_sample_day=later_day,
        )

    changed_assignment = list(row_scope_ids)
    changed_assignment[0] = scope_ids[1] if changed_assignment[0] == scope_ids[0] else scope_ids[0]
    changed_assignment_targets = register(
        selected_split="test",
        selected_rows=tuple(changed_assignment),
    )
    assert (
        changed_assignment_targets["distributional.subgroup_means"]["world_sample_basis"]["sha256"]
        != world_basis["sha256"]
    )

    all_sample = world.sample(split="all", n=None, observed=True, format="python")
    all_scope_rows = tuple(
        scope_ids[index % len(scope_ids)] for index in range(all_sample.row_count)
    )
    changed_split_targets = register(selected_split="all", selected_rows=all_scope_rows)
    all_basis = changed_split_targets["distributional.subgroup_means"]["world_sample_basis"]
    assert all_basis["split"] == "all"
    assert all_basis["row_count"] == all_sample.row_count
    assert all_basis["sha256"] != world_basis["sha256"]

    with pytest.raises(ValueError, match="row_scope_denominator_mismatch"):
        register(selected_split="test", selected_rows=row_scope_ids[:-1])
