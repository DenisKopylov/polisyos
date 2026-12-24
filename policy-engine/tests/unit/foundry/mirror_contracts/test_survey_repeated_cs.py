from __future__ import annotations

import numpy as np

from polisyos.foundry.agent_sim.world.models import (
    InterventionSpec,
    SyntheticWorldDGP,
    WorldFamily,
)
from polisyos.foundry.agent_sim.world.templates.survey_repeated_cs import (
    materialize_survey_repeated_cross_section_world,
)
from tests._helpers.mirror_contracts import assert_source_stem_has_static_contract


def test_survey_repeated_cs_source_modules_have_static_contracts() -> None:
    assert_source_stem_has_static_contract("foundry", "survey_repeated_cs")


def test_materialized_repeated_survey_preserves_unit_coverage_and_replay() -> None:
    """The real template applies the same rounded cohort in every observed wave."""
    worlds = {}
    for share in (0.0, 0.5, 1.0):
        spec = SyntheticWorldDGP(
            world_id=f"mirror-survey-treatment-{share}",
            family=WorldFamily.SURVEY_REPEATED_CROSS_SECTION,
            seed=41,
            n_units=8,
            n_waves=3,
            intervention=InterventionSpec(treatment_share=share),
        )
        worlds[share] = materialize_survey_repeated_cross_section_world(spec)

    for share, expected_count in ((0.0, 0), (0.5, 4), (1.0, 8)):
        world = worlds[share]
        unit_ids = np.asarray(world.latent_table["unit_id"], dtype=int)
        wave_ids = np.asarray(world.latent_table["wave"], dtype=int)
        treatment = np.asarray(world.latent_table["treatment"], dtype=int)
        assert int(world.metadata["treatment_assignment"]["treated_population_units"]) == (
            expected_count
        )
        assert set(np.unique(treatment)).issubset({0, 1})
        assert set(np.unique(wave_ids)) == {0, 1, 2}
        if share == 0.0:
            assert not np.any(treatment)
        elif share == 1.0:
            assert np.all(treatment == 1)
        for unit_id in np.unique(unit_ids):
            assert len(np.unique(treatment[unit_ids == unit_id])) == 1

    repeated_spec = SyntheticWorldDGP(
        world_id="mirror-survey-treatment-repeat",
        family=WorldFamily.SURVEY_REPEATED_CROSS_SECTION,
        seed=41,
        n_units=8,
        n_waves=3,
        intervention=InterventionSpec(treatment_share=0.5),
    )
    repeated = materialize_survey_repeated_cross_section_world(repeated_spec)
    np.testing.assert_array_equal(
        worlds[0.5].latent_table["treatment"], repeated.latent_table["treatment"]
    )
    np.testing.assert_array_equal(worlds[0.5].latent_table["unit_id"], repeated.latent_table["unit_id"])
    np.testing.assert_array_equal(worlds[0.5].latent_table["wave"], repeated.latent_table["wave"])
