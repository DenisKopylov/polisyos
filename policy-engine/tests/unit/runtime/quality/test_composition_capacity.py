"""Keep native participant capacity separate from coupling authority."""

from __future__ import annotations

import pytest

from polisyos.core.contracts import resolve_limit
from polisyos.runtime.quality.design_axes.composition_capacity import (
    NATIVE_COMPOSITION_OPERATION,
    NATIVE_COMPOSITION_UNIT,
    require_composition_capacity,
)
from polisyos.runtime.quality.design_axes.coupling_composition import (
    MODULE_DISCOVERY_SCALE_SCHEMA_VERSION,
    ModuleDiscoveryResult,
    ScaledModuleDiscoveryResult,
    discover_design_modules,
)


def _profile(available: int | None):
    return resolve_limit(
        operation=NATIVE_COMPOSITION_OPERATION,
        unit=NATIVE_COMPOSITION_UNIT,
        constraints={"executor": available},
        profile_version="native-composition-test.v1",
    )


def test_participant_profile_is_selected_and_graph_bound_is_separate() -> None:
    assert require_composition_capacity(None, 40) is None
    with pytest.raises(ValueError, match="profile_required"):
        require_composition_capacity(None, 41)
    assert require_composition_capacity(_profile(41), 41).effective == 41
    with pytest.raises(ValueError, match="budget_exceeded"):
        require_composition_capacity(_profile(40), 41)
    with pytest.raises(ValueError, match="capacity_not_established"):
        require_composition_capacity(_profile(None), 41)
    with pytest.raises(ValueError, match="wire_capacity_exceeded"):
        require_composition_capacity(_profile(100), 81)
    forged = _profile(1).model_copy(update={"effective": 41})
    with pytest.raises(ValueError, match="capacity decision does not match inputs"):
        require_composition_capacity(forged, 41)


def test_forty_one_module_discovery_preserves_complete_candidate_roster() -> None:
    refs = tuple(f"module://{i:02}" for i in range(41))
    kwargs = {
        "design_ref": "test://design",
        "candidate_module_refs": refs,
        "case_signal_refs": ("test://source",),
        "rule_version_ref": "test://rule",
    }
    with pytest.raises(ValueError, match="profile_required"):
        discover_design_modules(**kwargs)
    selected = discover_design_modules(**kwargs, composition_limit=_profile(41))
    assert isinstance(selected, ScaledModuleDiscoveryResult)
    assert selected.schema_version == MODULE_DISCOVERY_SCALE_SCHEMA_VERSION
    assert tuple(selected.user_supplied_module_refs) == refs
    assert tuple(selected.discovered_module_refs) == refs
    assert not selected.candidate_module_split_is_proof
    assert ScaledModuleDiscoveryResult.model_validate_json(selected.model_dump_json()) == selected
    with pytest.raises(ValueError):
        ModuleDiscoveryResult.model_validate(selected.model_dump(mode="python"))
