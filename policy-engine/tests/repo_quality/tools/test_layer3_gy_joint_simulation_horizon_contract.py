from __future__ import annotations

import json
from pathlib import Path

from polisyos.runtime.quality.proving_ground.pinned_route_demand_home import (
    LAYER3_GX_DATA_HOME_CASES_PATH,
    LAYER3_GX_PINNED_REQUEST_FILENAME,
    resolve_layer3_gx_data_home_selection,
)
from tools.quality.validation import check_layer3_gy_joint_simulation_horizon_contract as owner

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_joint_horizon_probe_executes_the_bound_outcome_and_rejects_a_cycle(tmp_path: Path) -> None:
    recipe = json.loads((REPO_ROOT / owner._PROBE_INPUT_PATH).read_text())
    selection = resolve_layer3_gx_data_home_selection(REPO_ROOT, case=recipe["case_ref"])
    request_path = selection.data_home_artifact_path(LAYER3_GX_PINNED_REQUEST_FILENAME)
    registry = tmp_path / LAYER3_GX_DATA_HOME_CASES_PATH
    registry.parent.mkdir(parents=True)
    registry.write_bytes((REPO_ROOT / LAYER3_GX_DATA_HOME_CASES_PATH).read_bytes())
    request = json.loads((REPO_ROOT / request_path).read_text())
    pinned_input = tmp_path / request_path
    pinned_input.parent.mkdir(parents=True)
    pinned_input.write_text(json.dumps(request))
    recipe_path = tmp_path / owner._PROBE_INPUT_PATH
    recipe_path.parent.mkdir(parents=True)

    original_outcome = recipe["query_target"]["outcome_variables"][0]
    outcome = "service_continuity"
    recipe["query_target"]["outcome_variables"] = [outcome]
    for field in ("baseline_state", "world_credal_state_before"):
        recipe[field][outcome] = recipe[field].pop(original_outcome)
    for field in ("structural_equations", "exogenous_specs"):
        key = "variable" if field == "structural_equations" else "associated_endogenous"
        for row in recipe["ncm"][field]:
            if row[key] == original_outcome:
                row[key] = outcome
    recipe["ncm"]["endogenous_vars"] = [
        outcome if variable == original_outcome else variable
        for variable in recipe["ncm"]["endogenous_vars"]
    ]
    recipe_path.write_text(json.dumps(recipe))

    mismatched = owner.check(tmp_path)
    assert mismatched["status"] == "fail"
    assert mismatched["issues"][0]["code"] == "joint_horizon_probe_input_unavailable"
    assert "probe outcome does not bind" in mismatched["issues"][0]["detail"]

    effect = next(row for row in request["requested_constructs"] if row["role"] == "effect")
    effect["construct_ref"] = outcome
    pinned_input.write_text(json.dumps(request))
    probe = owner._load_probe_input(tmp_path)
    selected = owner._request(probe=probe)
    controller = owner.JointSimulationHorizonController()
    result = controller.run(selected)

    assert selected.selected_outcomes == (outcome,)
    assert result.engine_decisions[0].decision == "selected"
    joint = next(
        trajectory for trajectory in result.trajectories if trajectory.run_level == "joint"
    )
    assert joint.points[-1].outcomes == {outcome: 11.0}
    assert any(
        term.outcome == outcome and term.by_step == {0: 5.0} for term in result.interaction_terms
    )

    cyclic = controller.run(owner._request(probe=probe, ncm=owner._cyclic_ncm(probe)))
    assert "cyclic_ncm_rejected" in cyclic.engine_decisions[0].blockers
    assert not cyclic.trajectories


def test_joint_horizon_validator_refuses_an_absent_selected_recipe(tmp_path: Path) -> None:
    (tmp_path / owner._PROBE_INPUT_PATH.name).write_bytes(
        (REPO_ROOT / owner._PROBE_INPUT_PATH).read_bytes()
    )

    report = owner.check(tmp_path)

    assert report["status"] == "fail"
    assert report["issues"][0]["code"] == "joint_horizon_probe_input_unavailable"
    assert report["issues"][0]["path"] == owner._PROBE_INPUT_PATH.as_posix()
