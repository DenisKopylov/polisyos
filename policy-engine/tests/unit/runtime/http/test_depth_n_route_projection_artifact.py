from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.pdc import gy_content_hash
from polisyos.runtime.http.services import governed_projections

REPO_ROOT = Path(__file__).resolve().parents[4]
SOURCE_PATH = (
    REPO_ROOT / "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json"
)
ROUTE_REFERENCE_FIELDS = frozenset(
    {
        "owner_content_hash",
        "owner_schema",
        "planner_report_content_hash",
        "requirement_gap_id",
    }
)


def _source() -> dict[str, Any]:
    return json.loads(SOURCE_PATH.read_text(encoding="utf-8"))


def _acquisition_route_references(value: object) -> Iterator[dict[str, Any]]:
    if isinstance(value, Mapping):
        for key, child in value.items():
            if key == "acquisition_route" and isinstance(child, dict):
                yield child
            yield from _acquisition_route_references(child)
    elif isinstance(value, list):
        for child in value:
            yield from _acquisition_route_references(child)


def test_route_reference_contract_admits_every_committed_owner_instance() -> None:
    route_model = governed_projections.DepthNAcquisitionRouteReference
    references = tuple(_acquisition_route_references(_source()))

    assert len(references) == 8
    assert {frozenset(reference) for reference in references} == {ROUTE_REFERENCE_FIELDS}
    assert len([route_model.model_validate(reference) for reference in references]) == len(
        references
    )

    for field in ROUTE_REFERENCE_FIELDS:
        missing = dict(references[0])
        del missing[field]
        with pytest.raises(ValidationError):
            route_model.model_validate(missing)
    with pytest.raises(ValidationError):
        route_model.model_validate({**references[0], "owner": "invented"})


def test_depth_n_projection_separates_route_reference_from_resolved_economics() -> None:
    source = _source()
    projected = governed_projections._project_depth_n(source)
    projected_payload = governed_projections.DepthNCycleBoardPayload.model_validate(projected)

    for role, run in source["domain_runs"].items():
        projected_run = projected_payload.domain_runs[role]
        route_reference = run["evidence_witness"].get("acquisition_route")
        planner_report = run["terminal"]["costed_plan"]["canonical_planner_report"]
        planner_hash = run["stage_trace"]["acquisition"]["planner_report_content_hash"]
        acquisition_record = planner_report["acquisition_records"][0]
        strategy = next(
            item
            for item in acquisition_record["strategy_records"]
            if item["strategy"] == acquisition_record["recommended_strategy"]
        )
        expected_economics = governed_projections.DepthNAcquisitionEconomicsProjection(
            planner_report_content_hash=planner_hash,
            planner_status=planner_report["status"],
            missing_requirement_fields=tuple(acquisition_record["missing_requirement_fields"]),
            recommended_strategy=acquisition_record["recommended_strategy"],
            expected_cost=strategy["voi_expected_cost"],
            expected_voi=strategy["voi_expected_value"],
            voi_rank=strategy["voi_rank"],
            decision_owner_ref=acquisition_record["decision_owner_ref"],
            producer_expected=acquisition_record["producer_expected"],
            next_action=acquisition_record["next_actions"][0]["action"],
        )

        if route_reference is None:
            assert projected_run.acquisition_route is None
        else:
            assert projected_run.acquisition_route == (
                governed_projections.DepthNAcquisitionRouteReference.model_validate(route_reference)
            )
        assert projected_run.acquisition_economics == expected_economics
        assert gy_content_hash(planner_report) == planner_hash

    assert projected_payload.domain_runs["education"].acquisition_route is None


@pytest.mark.parametrize(
    "mutation",
    ["missing_report", "mismatched_hash", "mismatched_requirement_gap"],
)
def test_unresolved_planner_report_preserves_route_and_types_economics_absent(
    mutation: str,
) -> None:
    source = _source()
    run = source["domain_runs"]["first_vertical"]
    if mutation == "missing_report":
        del run["terminal"]["costed_plan"]["canonical_planner_report"]
    elif mutation == "mismatched_hash":
        run["stage_trace"]["acquisition"]["planner_report_content_hash"] = "sha256:" + "0" * 64
    else:
        run["evidence_witness"]["acquisition_route"]["requirement_gap_id"] = (
            "requirement-gap:different-owner-gap"
        )
    expected_route = deepcopy(run["evidence_witness"]["acquisition_route"])

    projected = governed_projections._project_depth_n(source)
    projected_run = projected["domain_runs"]["first_vertical"]

    assert projected_run["acquisition_route"] == expected_route
    assert projected_run["acquisition_economics"] is None


def test_depth_n_http_uses_exact_legacy_evidence_and_rejects_rehashed_substitutes(
    runtime_api_env: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A self-consistent capstone cannot choose its composition proof format."""
    import subprocess

    from polisyos.core.security.identity import PolicyOSRole
    from polisyos.runtime.http.routes.governed_projections import (
        _get_cycle_board_projection_service,
    )
    from polisyos.runtime.http.services import governed_projection_validation_worker as worker
    from tests.unit.runtime.http.test_cycle_board_projection_service import _service
    from tests.unit.runtime.http.test_governed_projection_api import _cycle_board_secure_client
    from tools.quality.validation import (
        check_layer3_gy_depth_n_universality_contract as owner,
    )

    composition_path = tmp_path / owner.COMPOSITION_PATH
    composition_path.parent.mkdir(parents=True)
    composition = json.loads((REPO_ROOT / owner.COMPOSITION_PATH).read_bytes())
    composition_path.write_text(json.dumps(composition), encoding="utf-8")

    capstone = _source()
    capstone["source_refs"]["composition_contract"] = owner.COMPOSITION_PATH
    capstone["gy_g_strangle_receipt"] = composition["depth_n_strangle_receipt"]
    plan = owner.GyComparisonProjectionPlan(entries=())
    depth_path = tmp_path / owner.OUTPUT_PATH

    def write_depth(depth: dict[str, Any]) -> None:
        artifact = dict(capstone, depth_evidence=depth)
        owner._set_artifact_identities(artifact, plan)
        depth_path.write_text(json.dumps(artifact), encoding="utf-8")

    # Exercise the actual admission and file dependencies. The broader
    # capstone's domain validation is outside this HTTP boundary control.
    def assert_capstone_integrity(payload: dict[str, Any]) -> dict[str, Any]:
        assert payload["contract_content_hash"] == owner._contract_content_hash(payload)
        assert payload["comparison_content_hash"] == owner._comparison_content_hash(payload, plan)
        return {"status": "pass", "issues": []}

    monkeypatch.setattr(owner, "validate_payload", assert_capstone_integrity)

    original_run = subprocess.run
    worker_receipts: list[dict[str, Any]] = []

    def run_owner_in_process(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if Path(argv[-1]).name != "governed_projection_validation_worker.py":
            return original_run(argv, **kwargs)
        request = json.loads(kwargs["input"])
        assert request["projection_id"] == "depth-n-cycle-board"
        assert request["repository_root"] == str(tmp_path)
        receipt = worker._validate_request(request)
        worker_receipts.append(receipt)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(receipt), stderr="")

    monkeypatch.setattr(subprocess, "run", run_owner_in_process)
    board, other_sources, _ = _service()
    projection_service = governed_projections.GovernedProjectionService(tmp_path)
    read_other = other_sources.get
    projection_id = governed_projections.ProjectionId.DEPTH_N_CYCLE_BOARD

    def read_projection(selected: governed_projections.ProjectionId, **pins: Any):
        if selected is projection_id:
            return projection_service.get(selected, **pins)
        return read_other(selected, **pins)

    monkeypatch.setattr(other_sources, "get", read_projection)
    client, headers = _cycle_board_secure_client(
        runtime_api_env, role=PolicyOSRole.ANALYST, suffix="depth-composition-evidence"
    )
    client.app.dependency_overrides[_get_cycle_board_projection_service] = lambda: board
    endpoint = "/api/v1/exports/governed-projections/depth-n-cycle-board"

    def assert_raw_scope(scope: str) -> dict[str, str]:
        packet = projection_service.get(projection_id)
        assert isinstance(packet, governed_projections.AvailableGovernedProjectionPacket), (
            packet.absence_reason
        )
        pins = {
            "replay_target": "raw_v1",
            "artifact_content_hash": packet.source.artifact_content_hash,
            "projection_hash": packet.projection_hash,
            "source_dependency_hash": packet.source_dependency_hash,
            "source_as_of": packet.as_of.isoformat(),
        }
        response = client.get(endpoint, headers=headers, params=pins)
        assert response.status_code == 200, response.text
        reading = response.json()
        assert reading["availability"] == "available"
        assert reading["payload"]["depth_evidence"]["composition_source_scope"] == scope
        assert reading["payload"]["depth_evidence"]["authority_scope"] == "contract_testing"
        assert "publication_authority" in reading["may_not_use_for"]
        assert owner.COMPOSITION_PATH in worker_receipts[-1]["dependency_bindings"]
        return pins

    def assert_board_refuses(reason: str) -> None:
        response = client.get(endpoint, headers=headers)
        assert response.status_code == 200, response.text
        reading = response.json()
        depth_source = next(
            item for item in reading["composition_manifest"] if item["source_id"] == projection_id
        )
        assert depth_source["availability"] == "invalid_source"
        assert reading["payload"]["rows"]
        assert {row["cohort"] for row in reading["payload"]["rows"]} == {"legacy_fixture"}
        assert reason in depth_source["absence_reason"]
        assert worker_receipts[-1]["issue_codes"] == [reason]

    current = owner._composition_depth_evidence(composition)
    assert current["comparison_rule_version"]
    write_depth(current)
    assert_raw_scope("candidate_comparison")

    # A genuine legacy-shaped record remains readable with the exact selected
    # emission. The service still classifies the record as historical evidence.
    legacy = owner._legacy_composition_depth_evidence(composition)
    write_depth(legacy)
    historical_pins = assert_raw_scope("historical_exact")
    composition_path.unlink()
    response = client.get(endpoint, headers=headers, params=historical_pins)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "cycle_board_replay_conflict"
    assert worker_receipts[-1]["issue_codes"] == [
        "universality_composition_depth_evidence_unavailable"
    ]
    composition_path.write_text(json.dumps(composition), encoding="utf-8")

    drift = "universality_composition_depth_evidence_drift"
    downgraded = dict(current)
    del downgraded["comparison_rule_version"]
    downgraded["recursive_run_content_hash"] = legacy["recursive_run_content_hash"]
    write_depth(downgraded)
    assert_board_refuses(drift)

    counterfeit = deepcopy(legacy)
    counterfeit["joint_simulation_receipts"][0]["payload_hash"] = "sha256:" + "a" * 64
    write_depth(counterfeit)
    assert_board_refuses(drift)

    write_depth(dict(legacy, recursive_run_content_hash=None))
    assert_board_refuses(drift)

    # Exact projection equality with a forged source envelope is insufficient.
    forged_source = deepcopy(composition)
    (run,) = forged_source["recursive_runs"]
    branch = next(node for node in run["nodes"] if node["joint_simulation"] is not None)
    branch["joint_simulation_ref"]["artifact_id"] = "sha256:" + "f" * 64
    run["content_hash"] = gy_content_hash(
        {key: value for key, value in run.items() if key != "content_hash"}
    )
    composition_path.write_text(json.dumps(forged_source), encoding="utf-8")
    write_depth(owner._legacy_composition_depth_evidence(forged_source))
    assert_board_refuses("universality_composition_depth_evidence_unavailable")
