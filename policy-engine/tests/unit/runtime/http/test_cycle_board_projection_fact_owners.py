from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from hashlib import sha256
from importlib import import_module
from typing import Any

import pytest

from polisyos.runtime.http.services.cycle_board_projection import (
    HistoricalDispositionError,
    load_ds4_realized_disposition,
    parse_ds4_realized_disposition,
)
from polisyos.runtime.http.services.governed_projections import (
    DepthNCycleBoardPayload,
    GovernedProjectionService,
    ProjectionId,
    _project_depth_n,
)
from tests.unit.runtime.http.test_cycle_board_projection_service import (
    N10_ORDER,
    OBSERVED_AT,
    REPO_ROOT,
    _assert_composed_route_equals_owner,
    _component_packets,
    _digest,
    _service,
)


def _recomputed_owner_truth(
    source: dict[str, Any],
) -> tuple[dict[str, tuple[str, tuple[str, ...]]], dict[str, str]]:
    validator = import_module(
        "tools.quality.validation.check_layer3_gy_depth_n_universality_contract"
    )
    from polisyos.pdc import SearchTerminalState
    from polisyos.runtime.quality.acquisition_planner import AcquisitionPlannerReport
    from polisyos.runtime.quality.generation_cycle import (
        CandidateGroundingObservation,
        ValuePortObservation,
    )

    runs = source["domain_runs"]
    assert frozenset(runs) == frozenset(N10_ORDER)
    assert tuple(validator.PLAIN_LANGUAGE_PROOF_REQUESTS) == N10_ORDER
    expected = {}
    historical_refusals = {}
    for role in validator.PLAIN_LANGUAGE_PROOF_REQUESTS:
        run = runs[role]
        terminal = SearchTerminalState.model_validate(run["terminal"])
        grounding = CandidateGroundingObservation.model_validate(
            run["stage_trace"]["grounding"]["owner_observation"]
        )
        value = ValuePortObservation.model_validate(
            run["stage_trace"]["value"]["owner_observation"]
        )
        planner = AcquisitionPlannerReport.model_validate(
            terminal.costed_plan["canonical_planner_report"]
        )
        try:
            witness = validator._domain_evidence_witness(
                selected_candidate_ref=run["stage_trace"]["grounding"]["selected_candidate_ref"],
                design_problem_ref=run["design_problem_ref"],
                grounding=grounding,
                value=value,
                terminal=terminal,
                planner_report=planner,
            )
        except validator.UniversalityContractError as exc:
            if role != "education" or str(exc) != "domain_estimand_refusal_owner_binding_invalid":
                raise
            historical_refusals[role] = str(exc)
            continue
        expected[role] = (witness["kind"], tuple(terminal.blocking_obligations))
    return expected, historical_refusals


def _assert_rows_equal_owner(rows: tuple[Any, ...], expected: dict[str, Any]) -> None:
    expected_roles = tuple(role for role in N10_ORDER if role in expected)
    assert tuple(expected) == expected_roles
    owner_rows = tuple(row for row in rows if row.cohort == "n10_capstone")
    assert tuple(row.domain_role for row in owner_rows) == N10_ORDER
    actual = {
        row.domain_role: (
            row.structural_evidence_class.value,
            tuple(row.weakest_links.value),
        )
        for row in rows
        if row.domain_role in expected
    }
    assert actual == expected


def test_cycle_board_claims_equal_live_owner_recomputation_and_detect_corruption() -> None:
    source = json.loads(
        (
            REPO_ROOT
            / "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json"
        ).read_text(encoding="utf-8")
    )
    owner_projection = DepthNCycleBoardPayload.model_validate(_project_depth_n(source))
    packets = _component_packets(depth=owner_projection)
    service, _, _ = _service(packets=packets)
    packet = service.get()
    expected, historical_refusals = _recomputed_owner_truth(source)

    _assert_rows_equal_owner(packet.payload.rows, expected)
    surface_expected = dict(expected)
    assert set(historical_refusals) <= {"education"}
    if "education" in historical_refusals:
        from polisyos.foundry.methods.selection.advisor import reachable_value_method_fqns
        from polisyos.runtime.quality.generation_cycle import ValuePortObservation

        education_run = source["domain_runs"]["education"]
        receipt = ValuePortObservation.model_validate(
            education_run["stage_trace"]["value"]["owner_observation"]
        ).method_selection_receipt
        assert receipt is not None
        assert receipt.schema_version == "policyos.foundry.method_selection_receipt.v2"
        assert receipt.method_catalog_hash is None
        assert len(receipt.denominator) == 55
        live_methods = set(reachable_value_method_fqns())
        recorded_methods = set(receipt.denominator)
        assert recorded_methods < live_methods
        historical_row = next(row for row in packet.payload.rows if row.domain_role == "education")
        assert historical_row.structural_evidence_class.value == "estimand_binding_refusal"
        assert historical_row.structural_evidence_class.source_ref == (
            "fixtures/depth-n-cycle-board.json"
        )
        assert "method_estimand_binding_mismatch" in historical_row.weakest_links.value
        assert historical_refusals["education"] == ("domain_estimand_refusal_owner_binding_invalid")
        surface_expected["education"] = (
            education_run["evidence_witness"]["kind"],
            tuple(education_run["terminal"]["blocking_obligations"]),
        )
    for role in N10_ORDER:
        row = next(item for item in packet.payload.rows if item.domain_role == role)
        owner_run = owner_projection.domain_runs[role]
        _assert_composed_route_equals_owner(
            row,
            owner_run.acquisition_route,
            owner_run.acquisition_economics,
        )

    rows = list(packet.payload.rows)
    target_index = next(i for i, row in enumerate(rows) if row.domain_role in surface_expected)
    target = rows[target_index]
    other_class = next(
        value[0]
        for value in surface_expected.values()
        if value[0] != surface_expected[target.domain_role][0]
    )
    rows[target_index] = target.model_copy(
        update={
            "structural_evidence_class": target.structural_evidence_class.model_copy(
                update={"value": other_class}
            )
        }
    )
    with pytest.raises(AssertionError):
        _assert_rows_equal_owner(tuple(rows), surface_expected)
    rows = list(packet.payload.rows)
    target_index = next(
        i
        for i, row in enumerate(rows)
        if row.domain_role in surface_expected and len(surface_expected[row.domain_role][1]) > 1
    )
    target = rows[target_index]
    rows[target_index] = target.model_copy(
        update={
            "weakest_links": target.weakest_links.model_copy(
                update={"value": tuple(reversed(target.weakest_links.value))}
            )
        }
    )
    with pytest.raises(AssertionError):
        _assert_rows_equal_owner(tuple(rows), surface_expected)


def test_historical_education_receipt_rejects_catalog_add_remove_and_substitution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compare exact method identities when replaying the historical v2 receipt."""
    source = json.loads(
        (
            REPO_ROOT
            / "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json"
        ).read_text(encoding="utf-8")
    )
    validator = import_module(
        "tools.quality.validation.check_layer3_gy_depth_n_universality_contract"
    )
    advisor = import_module("polisyos.foundry.methods.selection.advisor")
    from polisyos.pdc import SearchTerminalState
    from polisyos.runtime.quality.acquisition_planner import AcquisitionPlannerReport
    from polisyos.runtime.quality.generation_cycle import (
        CandidateGroundingObservation,
        ValuePortObservation,
    )

    run = source["domain_runs"]["education"]
    terminal = SearchTerminalState.model_validate(run["terminal"])
    grounding = CandidateGroundingObservation.model_validate(
        run["stage_trace"]["grounding"]["owner_observation"]
    )
    value = ValuePortObservation.model_validate(run["stage_trace"]["value"]["owner_observation"])
    planner = AcquisitionPlannerReport.model_validate(
        terminal.costed_plan["canonical_planner_report"]
    )
    receipt = value.method_selection_receipt
    assert receipt is not None
    assert receipt.schema_version == "policyos.foundry.method_selection_receipt.v2"
    assert receipt.method_catalog_hash is None
    recorded_methods = receipt.denominator
    live_methods = tuple(advisor.reachable_value_method_fqns())
    assert len(recorded_methods) == 55
    assert len(live_methods) == len(set(live_methods))
    assert set(recorded_methods) < set(live_methods)

    replaceable = next(
        fqn for fqn in reversed(recorded_methods) if fqn != receipt.selected_method_fqn
    )
    added_method = "policyos.test.synthetic_added@1.0.0"
    substituted_method = "policyos.test.synthetic_substitute@1.0.0"
    catalogs = {
        "add": tuple(sorted((*recorded_methods, added_method))),
        "remove": tuple(fqn for fqn in recorded_methods if fqn != replaceable),
        "same_size_substitution": tuple(
            sorted((set(recorded_methods) - {replaceable}) | {substituted_method})
        ),
    }
    assert len(catalogs["add"]) == len(recorded_methods) + 1
    assert len(catalogs["remove"]) == len(recorded_methods) - 1
    assert len(catalogs["same_size_substitution"]) == len(recorded_methods)
    assert catalogs["same_size_substitution"] != recorded_methods

    def read_witness() -> dict[str, Any]:
        return validator._domain_evidence_witness(
            selected_candidate_ref=run["stage_trace"]["grounding"]["selected_candidate_ref"],
            design_problem_ref=run["design_problem_ref"],
            grounding=grounding,
            value=value,
            terminal=terminal,
            planner_report=planner,
        )

    # Replay only the historical comparison under its recorded catalog.
    # This does not grant the stored row authority under today's catalog.
    monkeypatch.setattr(advisor, "reachable_value_method_fqns", lambda: recorded_methods)
    assert read_witness()["kind"] == run["evidence_witness"]["kind"]

    for catalog in catalogs.values():
        monkeypatch.setattr(advisor, "reachable_value_method_fqns", lambda catalog=catalog: catalog)
        with pytest.raises(
            validator.UniversalityContractError,
            match="domain_estimand_refusal_owner_binding_invalid",
        ):
            read_witness()


def test_cycle_board_does_not_render_n10_rows_from_invalid_depth_source() -> None:
    """A live catalog mismatch invalidates the owner source and hides stale board rows."""
    source = json.loads(
        (
            REPO_ROOT
            / "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json"
        ).read_text(encoding="utf-8")
    )
    validator = import_module(
        "tools.quality.validation.check_layer3_gy_depth_n_universality_contract"
    )
    education_issue = next(
        issue
        for issue in validator.validate_payload(source)["issues"]
        if issue.get("code") == "domain_owner_observation_invalid"
        and issue.get("role") == "education"
    )
    assert education_issue["error"] == "domain_estimand_refusal_owner_binding_invalid"

    depth_packet = GovernedProjectionService(REPO_ROOT).get(ProjectionId.DEPTH_N_CYCLE_BOARD)
    assert depth_packet.availability.value == "invalid_source"
    assert depth_packet.source is not None
    assert depth_packet.source.validation.status == "failed"
    assert "domain_owner_observation_invalid" in depth_packet.source.validation.issue_codes
    assert depth_packet.authoritative_for == ()
    packets = _component_packets()
    packets[ProjectionId.DEPTH_N_CYCLE_BOARD] = depth_packet
    service, _, _ = _service(packets=packets)

    board = service.get()
    assert not any(row.cohort == "n10_capstone" for row in board.payload.rows)
    depth_source = next(
        item
        for item in board.composition_manifest
        if item.source_id == ProjectionId.DEPTH_N_CYCLE_BOARD.value
    )
    assert depth_source.availability == "invalid_source"


def test_cycle_board_uses_effective_authority_for_missing_invalid_and_reissued_sources() -> None:
    """Unavailable packets cannot retain catalog authority or turn green on a new hash."""
    governed = import_module("polisyos.runtime.http.services.governed_projections")
    projection_service = GovernedProjectionService(REPO_ROOT)
    catalog = {entry.projection_id: entry for entry in projection_service.catalog()}
    invalid_id = ProjectionId.N13A_ACQUISITION_CENSUS
    missing_id = ProjectionId.SURFACE_READINESS
    good_sibling_id = ProjectionId.N13A_LIVE_PROBE_JOURNAL
    invalid_definition = governed._DEFINITION_BY_ID[invalid_id]
    missing_definition = governed._DEFINITION_BY_ID[missing_id]

    invalid_hash = _digest({"source": invalid_id.value, "revision": "initial-invalid"})
    loaded = governed._LoadedSource(
        relative_path=invalid_definition.source_path,
        content_hash=invalid_hash,
        parsed={},
        modified_at=OBSERVED_AT,
        declared_content_hash=None,
        component_bindings=(),
    )
    validation = governed.ProjectionSourceValidation(
        validator_id=invalid_definition.owner_validator_id,
        validator_version=invalid_definition.owner_validator_version,
        status="failed",
        bound_artifact_content_hash=invalid_hash,
        bound_dependency_aggregate_identity=_digest({"dependencies": invalid_id.value}),
        bound_dependency_count=0,
        issue_codes=("fixture_owner_validation_failed",),
    )
    invalid = projection_service._invalid_packet(
        invalid_definition,
        loaded=loaded,
        reason="fixture owner validation failed",
        observed_at=OBSERVED_AT,
        validation=validation,
    )
    missing = projection_service._absence_packet(
        missing_definition,
        reason="fixture source absent",
        observed_at=OBSERVED_AT,
    )

    assert catalog[invalid_id].authoritative_for == invalid_definition.authoritative_for
    assert catalog[missing_id].authoritative_for == missing_definition.authoritative_for
    assert invalid_definition.authoritative_for
    assert missing_definition.authoritative_for
    assert invalid.authoritative_for == ()
    assert missing.authoritative_for == ()

    # Reissuing bytes with a new identity but a failed owner receipt stays invalid.
    reissued_hash = _digest({"source": invalid_id.value, "revision": "reissued-invalid"})
    reissued_validation = invalid.source.validation.model_copy(
        update={"bound_artifact_content_hash": reissued_hash}
    )
    reissued_source = invalid.source.model_copy(
        update={"artifact_content_hash": reissued_hash, "validation": reissued_validation}
    )
    legacy_invalid = invalid.model_copy(
        update={"authoritative_for": invalid_definition.authoritative_for}
    )
    legacy_missing = missing.model_copy(
        update={"authoritative_for": missing_definition.authoritative_for}
    )

    packets = _component_packets()
    packets[invalid_id] = legacy_invalid.model_copy(update={"source": reissued_source})
    packets[missing_id] = legacy_missing
    good_sibling = packets[good_sibling_id]
    assert good_sibling.authoritative_for
    board_service, _, _ = _service(packets=packets)
    board = board_service.get()
    sources = {item.source_id: item for item in board.composition_manifest}

    invalid_source = sources[invalid_id.value]
    assert invalid_source.availability == "invalid_source"
    assert invalid_source.artifact_content_hash == reissued_hash
    assert invalid_source.as_of == invalid.as_of
    assert invalid_source.authoritative_for == ()
    missing_source = sources[missing_id.value]
    assert missing_source.availability == "artifact_missing"
    assert missing_source.authoritative_for == ()
    good_source = sources[good_sibling_id.value]
    assert good_source.availability == "available"
    assert good_source.as_of == good_sibling.as_of
    assert good_source.authoritative_for == good_sibling.authoritative_for


def test_cycle_board_missing_source_replay_pins_ignore_observation_clock() -> None:
    """A missing artifact's observation time remains live but does not change replay identity."""
    governed = import_module("polisyos.runtime.http.services.governed_projections")
    projection_service = GovernedProjectionService(REPO_ROOT)
    definition = governed._DEFINITION_BY_ID[ProjectionId.SURFACE_READINESS]

    first_observed_at = datetime.now(UTC)
    time.sleep(0.002)
    second_observed_at = datetime.now(UTC)
    assert second_observed_at > first_observed_at

    first_missing = projection_service._absence_packet(
        definition,
        reason="fixture source absent",
        observed_at=first_observed_at,
    )
    second_missing = projection_service._absence_packet(
        definition,
        reason="fixture source absent",
        observed_at=second_observed_at,
    )
    assert first_missing.as_of == first_observed_at
    assert second_missing.as_of == second_observed_at
    first_packets = _component_packets()
    first_packets[ProjectionId.SURFACE_READINESS] = first_missing
    second_packets = _component_packets()
    second_packets[ProjectionId.SURFACE_READINESS] = second_missing

    first_service, _, _ = _service(packets=first_packets)
    second_service, _, _ = _service(packets=second_packets)
    first_board = first_service.get()
    second_board = second_service.get()

    first_source = next(
        item
        for item in first_board.composition_manifest
        if item.source_id == ProjectionId.SURFACE_READINESS.value
    )
    second_source = next(
        item
        for item in second_board.composition_manifest
        if item.source_id == ProjectionId.SURFACE_READINESS.value
    )
    assert first_source.availability == second_source.availability == "artifact_missing"
    assert first_source.freshness is not None and second_source.freshness is not None
    assert first_source.freshness.observed_at < second_source.freshness.observed_at
    assert first_source.as_of is second_source.as_of is None
    assert first_board.composition_manifest_hash == second_board.composition_manifest_hash
    assert first_board.source_dependency_hash == second_board.source_dependency_hash
    assert first_board.projection_hash == second_board.projection_hash
    assert first_board.replay_address == second_board.replay_address


def test_ds4_disposition_is_derived_from_complete_historical_owner_table() -> None:
    source_path = (
        REPO_ROOT / "docs/plans/active/atlas-slices/DS4-status-grammar-rebinding-closure.md"
    )
    source_text = source_path.read_text(encoding="utf-8")
    disposition = load_ds4_realized_disposition(REPO_ROOT)
    service, _, _ = _service()

    assert sum(disposition.counts.values()) == disposition.denominator
    assert disposition.source_class == "historical_ds4_component_disposition"
    assert disposition.source_content_hash == f"sha256:{sha256(source_text.encode()).hexdigest()}"
    assert service.get().payload.realized_ds4_disposition == disposition

    with pytest.raises(HistoricalDispositionError):
        parse_ds4_realized_disposition(
            source_text.replace("22 package, 2 rebind", "23 package, 2 rebind", 1),
            source_ref=str(source_path.relative_to(REPO_ROOT)),
        )
    with pytest.raises(HistoricalDispositionError):
        parse_ds4_realized_disposition(
            source_text.replace("| quantity | 5 | C06-C08 | 5 rebind |", "", 1),
            source_ref=str(source_path.relative_to(REPO_ROOT)),
        )
