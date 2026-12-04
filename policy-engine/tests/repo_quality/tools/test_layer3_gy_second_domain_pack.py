from __future__ import annotations

import copy
import json
from pathlib import Path

from tools.quality.validation import check_layer3_gy_second_domain_pack as checker

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_first_vertical_overlap_control_tracks_the_bound_request_inputs(tmp_path: Path) -> None:
    source_paths = (
        "architecture/policy_design_case/layer3_gx_pinned_request.json",
        "architecture/policy_design_case/layer3_gy_value_gate_contract.json",
        "architecture/policy_design_case/layer3_gy_data_state_substrate_contract.json",
    )
    for relative in source_paths:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO_ROOT / relative).read_bytes())

    original = checker._first_vertical_control_instrument(REPO_ROOT)
    pinned_path = tmp_path / source_paths[0]
    pinned = json.loads(pinned_path.read_text(encoding="utf-8"))
    replacement = "policy.alternate_access"
    pinned["g2_request"]["cause"] = replacement
    for row in pinned.get("requested_constructs", []):
        if row.get("role") == "cause":
            row["g2_variable_ref"] = replacement
    pinned_path.write_text(json.dumps(pinned), encoding="utf-8")

    changed = checker._first_vertical_control_instrument(tmp_path)

    assert original != replacement
    assert changed == replacement


def test_distinctness_rejects_an_injected_first_vertical_instrument() -> None:
    pack = copy.deepcopy(checker._load_frozen_bundle(REPO_ROOT)["pack"])
    instrument = checker._first_vertical_control_instrument(REPO_ROOT)
    baseline_issues: list[dict[str, object]] = []

    checker._validate_distinctness(REPO_ROOT, pack, baseline_issues)
    assert "distinctness_lever_overlap" not in {issue["code"] for issue in baseline_issues}

    pack["components"]["lever_vocabulary"]["entries"].append(
        {
            "lever_id": "first_vertical_control",
            "instrument": instrument,
            "status": "candidate_unbound",
        }
    )
    changed_issues: list[dict[str, object]] = []
    checker._validate_distinctness(REPO_ROOT, pack, changed_issues)

    assert "distinctness_lever_overlap" in {issue["code"] for issue in changed_issues}
