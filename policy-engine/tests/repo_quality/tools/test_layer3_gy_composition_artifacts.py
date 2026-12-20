from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.design_axes.coupling_composition import (
    _independence_consistency_binds,
    build_coupling_graph,
)
from tools.quality.validation import check_layer3_gy_composition_artifacts as checker

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_negative_consistency_control_uses_a_valid_recomputed_foreign_graph_hash() -> None:
    graph = build_coupling_graph(
        design_ref="pdc://probe/design",
        module_refs=("ws-probe-a", "ws-probe-b"),
        module_discovery_ref="pdc://probe/discovery",
        interaction_edges=(),
        rule_version_ref="policyos.probe.composition.v1",
        evidence_state="observed",
    )
    foreign_graph = graph.model_copy(update={"graph_id": f"{graph.graph_id}.foreign"})

    observed = checker._recomputed_foreign_graph_hash(graph)

    assert re.fullmatch(r"sha256:[0-9a-f]{64}", observed)
    assert observed == gy_content_hash(foreign_graph.model_dump(mode="json"))
    assert observed != gy_content_hash(graph.model_dump(mode="json"))

    binding = {
        "binding": {
            "graph_hash": observed,
            "boundary_ref": "boundary://probe",
            "source_module_ref": "ws-probe-a",
            "target_module_ref": "ws-probe-b",
            "relation": "observed_independent_measurement",
        }
    }
    context = {
        "graph_hash": gy_content_hash(graph.model_dump(mode="json")),
        "boundary_ref": "boundary://probe",
        "source_module_ref": "ws-probe-a",
        "target_module_ref": "ws-probe-b",
        "relation": "observed_independent_measurement",
    }

    assert _independence_consistency_binds(binding, context=context) is False


def test_recursive_composition_validator_rejects_n9_authority_in_candidate_run() -> None:
    payload = json.loads((REPO_ROOT / checker.CERTIFICATES_PATH).read_text(encoding="utf-8"))
    recursive_run = payload["recursive_runs"][0]
    recursive_run["authority_scope"] = "production"
    leaf = next(node for node in recursive_run["nodes"] if not node["child_refs"])
    promotion_port = leaf["cycle_run"]["promotion_port"]
    promotion_port["status"] = "certified_current_valid"
    promotion_port["certified_candidate_ids"] = ["candidate-synthetic"]

    issues: list[dict[str, str]] = []
    checker._validate_certificate_payload(payload, issues, path="$candidate")

    codes = {issue["code"] for issue in issues}
    assert "layer3_gy_recursive_run_authority_scope_invalid" in codes
    assert "layer3_gy_recursive_n9_authority_leaked" in codes


def test_composition_writer_keeps_retained_certificate_on_recomputed_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    retained = (REPO_ROOT / checker.CERTIFICATES_PATH).read_bytes()
    target = tmp_path / checker.CERTIFICATES_PATH
    target.parent.mkdir(parents=True)
    target.write_bytes(retained)
    (tmp_path / "architecture/generated_artifacts.toml").write_bytes(
        (REPO_ROOT / "architecture/generated_artifacts.toml").read_bytes()
    )
    changed = json.loads(retained)
    changed["writer_role"] = "llm_candidate"

    def invalid_composition(root: Path) -> dict[str, dict[str, object]]:
        assert root == tmp_path
        return {checker.CERTIFICATES_PATH: changed}

    monkeypatch.setattr(checker, "_ensure_src_path", lambda root: None)
    monkeypatch.setattr(checker, "build_live_composition_artifacts", invalid_composition)
    report = checker.validate(tmp_path, write=True)

    assert report["status"] == "fail"
    assert {"code": "layer3_gy_composition_writer_role_invalid", "path": "$live"} in report[
        "issues"
    ]
    assert target.read_bytes() == retained


def test_composition_comparison_checks_cas_address_before_projecting_n5() -> None:
    payload = json.loads((REPO_ROOT / checker.CERTIFICATES_PATH).read_bytes())
    run = payload["recursive_runs"][0]
    branch = next(node for node in run["nodes"] if node["joint_simulation"] is not None)
    result_ref = branch["joint_simulation_ref"]
    assert result_ref["manifest_profile_sha256"]
    assert "artifact_id" in result_ref
    assert checker.comparison_payload(payload)["recursive_runs"][0]["nodes"]

    result_ref["artifact_id"] = "sha256:" + "f" * 64
    run["content_hash"] = gy_content_hash(
        {key: value for key, value in run.items() if key != "content_hash"}
    )

    with pytest.raises(ValueError, match="layer3_gy_composition_n5_cas_binding_invalid"):
        checker.comparison_payload(payload)
