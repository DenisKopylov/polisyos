from __future__ import annotations

import numpy as np
import pytest

from polisyos.foundry.agent_sim.world.models import (
    InterventionSpec,
    SyntheticWorldDGP,
    WorldFamily,
)
from polisyos.foundry.agent_sim.world.operators import (
    survey_unit_treatment_assignments,
    survey_wave_treatment_assignments,
)
from polisyos.foundry.agent_sim.world.templates.survey_repeated_cs import (
    materialize_survey_repeated_cross_section_world,
)


@pytest.mark.parametrize(
    ("unit_count", "share", "expected_treated"),
    [
        (1, 0.0, 0),
        (1, 0.5, 1),
        (1, 1.0, 1),
        (7, 0.0, 0),
        (7, 0.5, 4),
        (7, 1.0, 7),
        (8, 0.0, 0),
        (8, 0.5, 4),
        (8, 1.0, 8),
    ],
)
def test_unit_treatment_uses_exact_half_up_population_count(
    unit_count: int,
    share: float,
    expected_treated: int,
) -> None:
    assignments = survey_unit_treatment_assignments(
        unit_ids=np.arange(unit_count, dtype=int), treatment_share=share, seed=17
    )

    assert assignments.shape == (unit_count,)
    assert int(assignments.sum()) == expected_treated
    assert set(np.unique(assignments)).issubset({0, 1})


@pytest.mark.parametrize(
    ("wave_count", "share", "expected_treated"),
    [
        (1, 0.0, 0),
        (1, 0.5, 1),
        (1, 1.0, 1),
        (7, 0.0, 0),
        (7, 0.5, 4),
        (7, 1.0, 7),
        (8, 0.0, 0),
        (8, 0.5, 4),
        (8, 1.0, 8),
    ],
)
def test_wave_assignments_keep_exact_zero_full_and_rounded_counts(
    wave_count: int,
    share: float,
    expected_treated: int,
) -> None:
    assignments = survey_wave_treatment_assignments(
        wave_index=np.arange(wave_count, dtype=int), treatment_share=share
    )

    assert int(assignments.sum()) == expected_treated


def test_unit_treatment_is_id_stable_and_does_not_consume_world_randomness() -> None:
    unit_ids = np.arange(8, dtype=int)
    assigned = survey_unit_treatment_assignments(unit_ids=unit_ids, treatment_share=0.5, seed=7)
    permutation = np.array([5, 2, 7, 0, 4, 1, 6, 3], dtype=int)
    permuted = survey_unit_treatment_assignments(
        unit_ids=unit_ids[permutation], treatment_share=0.5, seed=7
    )
    np.testing.assert_array_equal(permuted, assigned[permutation])

    def materialize(share: float):
        spec = SyntheticWorldDGP(
            world_id="survey-treatment-random-stream",
            family=WorldFamily.SURVEY_REPEATED_CROSS_SECTION,
            seed=41,
            n_units=8,
            n_waves=4,
            intervention=InterventionSpec(treatment_share=share),
        )
        return materialize_survey_repeated_cross_section_world(spec)

    control = materialize(0.0)
    treated = materialize(0.5)
    control_mean = np.asarray(control.latent_table["conditional_mean"], dtype=float)
    control_treatment = np.asarray(control.latent_table["treatment"], dtype=float)
    treated_mean = np.asarray(treated.latent_table["conditional_mean"], dtype=float)
    treated_treatment = np.asarray(treated.latent_table["treatment"], dtype=float)
    np.testing.assert_array_equal(control.latent_table["unit_id"], treated.latent_table["unit_id"])
    np.testing.assert_array_equal(control.latent_table["wave"], treated.latent_table["wave"])
    np.testing.assert_allclose(control_mean - control_treatment, treated_mean - treated_treatment)

    assignment = treated.metadata["treatment_assignment"]
    assert assignment["requested_share"] == 0.5
    assert assignment["population_denominator"] == 8
    assert assignment["treated_population_units"] == 4
    assert assignment["realized_share"] == 0.5

    for unit_id in unit_ids:
        unit_rows = np.asarray(treated.latent_table["unit_id"]) == unit_id
        assert len(np.unique(np.asarray(treated.latent_table["treatment"])[unit_rows])) == 1


def test_same_seed_replays_complete_survey_payload() -> None:
    """A fresh materialization with identical inputs reproduces every emitted artifact."""
    from dataclasses import fields

    spec = SyntheticWorldDGP(
        world_id="survey-treatment-exact-replay",
        family=WorldFamily.SURVEY_REPEATED_CROSS_SECTION,
        seed=41,
        n_units=8,
        n_waves=4,
        intervention=InterventionSpec(treatment_share=0.5),
    )
    first = materialize_survey_repeated_cross_section_world(spec)
    replay = materialize_survey_repeated_cross_section_world(spec.model_copy(deep=True))

    def assert_same_value(left: object, right: object, path: str) -> None:
        assert type(left) is type(right), path
        if isinstance(left, np.ndarray):
            np.testing.assert_array_equal(left, right, err_msg=path)
        elif isinstance(left, dict):
            assert left.keys() == right.keys(), path
            for key in left:
                assert_same_value(left[key], right[key], f"{path}.{key}")
        elif isinstance(left, (list, tuple)):
            assert len(left) == len(right), path
            for index, (left_item, right_item) in enumerate(zip(left, right, strict=True)):
                assert_same_value(left_item, right_item, f"{path}[{index}]")
        elif isinstance(left, (set, frozenset)):
            assert left == right, path
        else:
            assert left == right, path

    for payload_field in fields(first):
        name = payload_field.name
        assert_same_value(getattr(first, name), getattr(replay, name), name)
