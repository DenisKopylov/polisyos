from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.runtime.http.services.acquisition_surface_contracts import (
    EpochQualificationDisclosure,
    GapClass,
)
from polisyos.runtime.http.services.acquisition_surface_projection import (
    build_acquisition_growth_projection,
    build_acquisition_growth_projection_v2,
    select_acquisition_evidence_edition,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
PDC_ROOT = REPO_ROOT / "architecture/policy_design_case"


def _json(name: str) -> dict[str, object]:
    value = json.loads((PDC_ROOT / name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _sources() -> dict[str, dict[str, object]]:
    return {
        "census": _json("layer3_gy_n13a_acquisition_census.json"),
        "journal": _json("layer3_gy_n13a_live_probe_journal.json"),
        "carrier_liveness": _json(
            "layer3_gy_n13a_worldbank_government_balance_carrier_liveness.json"
        ),
        "executor_contract": _json("layer3_gy_n13b_acquisition_executor_contract.json"),
        "lifecycle_manifest": _json("layer3_gy_n13b_lifecycle_manifest.json"),
        "reentry_trace": _json("layer3_gy_n13b_reentry_trace.json"),
    }


def test_selected_publication_does_not_use_the_historical_writer_pair() -> None:
    registry = (REPO_ROOT / "architecture/generated_artifacts.toml").read_bytes()
    selected = select_acquisition_evidence_edition(registry)
    assert selected.ordinal == 2
    historical = _sources()
    current = {
        **historical,
        "executor_contract": _json(Path(selected.executor_path).name),
        "lifecycle_manifest": _json(Path(selected.lifecycle_path).name),
        "reentry_trace": _json(Path(selected.reentry_path).name),
    }
    first = build_acquisition_growth_projection(**historical).n13b_history
    second = build_acquisition_growth_projection(**current).n13b_history
    assert (first.attempt_count, first.raw_response_count) == (5, 2)
    assert (second.attempt_count, second.raw_response_count) == (6, 3)
    assert first.response_admitted_count == second.response_admitted_count == 0
    assert first.world_growth == second.world_growth == "no_growth"


def test_edition_selection_rejects_partial_mixed_unknown_or_duplicate_writers() -> None:
    registry = (REPO_ROOT / "architecture/generated_artifacts.toml").read_bytes()
    selected = select_acquisition_evidence_edition(registry)
    executor, lifecycle = selected.executor_path, selected.lifecycle_path
    legacy = [key.replace(".attempt-002", "") for key in (executor, lifecycle)]

    def declared(paths: list[str]) -> bytes:
        return (
            '[[family]]\nid = "policy-design-case-layer3-gy-n13b-acquisition-executor"\n'
            f"outputs = {json.dumps(paths)}\n"
        ).encode()

    assert select_acquisition_evidence_edition(declared(legacy)).ordinal == 1
    for paths in (
        [executor],
        [executor, legacy[1]],
        [executor, executor, lifecycle],
        [executor, lifecycle, *legacy],
        [key.replace(".attempt-002", ".attempt-003") for key in (executor, lifecycle)],
    ):
        with pytest.raises(ValueError, match="registry_edition_mismatch"):
            select_acquisition_evidence_edition(declared(paths))
    with pytest.raises(ValueError, match="registry_owner_ambiguous"):
        select_acquisition_evidence_edition(declared(legacy) + declared([executor, lifecycle]))


def test_acquisition_growth_admits_the_current_governed_epoch() -> None:
    sources = _sources()
    assert sources["executor_contract"]["schema_version"].endswith(".v5")
    assert sources["lifecycle_manifest"]["schema_version"].endswith(".v3")

    payload = build_acquisition_growth_projection(**sources)

    assert payload.n13b_history.admission == "not_reached"
    assert payload.n13b_history.world_growth == "no_growth"


@pytest.mark.parametrize("previous_epoch", ["executor_contract", "lifecycle_manifest", "both"])
def test_acquisition_growth_refuses_previous_epochs_at_current_admission(
    previous_epoch: str,
) -> None:
    sources = _sources()
    if previous_epoch in {"executor_contract", "both"}:
        sources["executor_contract"]["schema_version"] = (
            "policyos.layer3.gy.n13b.acquisition_executor_contract.v4"
        )
    if previous_epoch in {"lifecycle_manifest", "both"}:
        sources["lifecycle_manifest"]["schema_version"] = (
            "policyos.layer3.gy.n13b.lifecycle_manifest.v2"
        )

    with pytest.raises(ValueError, match="acquisition_growth_source_schema_mismatch"):
        build_acquisition_growth_projection(**sources)


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("registered_output_count", "n13b_lifecycle_registration_count_mismatch"),
        ("content_bound_output_count", "n13b_lifecycle_registration_partition_mismatch"),
    ],
)
def test_acquisition_growth_rejects_drifted_lifecycle_counts(field: str, reason: str) -> None:
    sources = _sources()
    manifest = sources["lifecycle_manifest"]
    manifest[field] += 1

    with pytest.raises(ValueError, match=reason):
        build_acquisition_growth_projection(**sources)


def test_acquisition_growth_rejects_a_foreign_writer_with_matching_partition() -> None:
    sources = _sources()
    registrations = sources["lifecycle_manifest"]["registrations"]
    writer = next(row for row in registrations if row["registration_status"] == "writer_managed")
    writer["path"] = "architecture/policy_design_case/foreign_executor_contract.json"
    registrations.sort(key=lambda row: row["path"])

    with pytest.raises(ValueError, match="n13b_lifecycle_registration_partition_mismatch"):
        build_acquisition_growth_projection(**sources)


def test_acquisition_growth_preserves_structural_and_data_denominators() -> None:
    """DS15-STRUCTURAL-NOT-DATA and DS15-BINDING-NOT-DATA."""

    sources = _sources()
    structural = sources["census"]["route_evidence"]
    assert isinstance(structural, list)
    structural[0]["row_addressable_supply"] = {
        "catalog_rows": 99,
        "fetchable": True,
        "cost": 1.0,
        "gap_class": "data_gap",
    }
    payload = build_acquisition_growth_projection(**sources)

    assert len(payload.structural_routes) == 3
    assert all(route.gap_class is GapClass.STRUCTURAL_GAP for route in payload.structural_routes)
    assert all(route.action_eligibility == "not_applicable" for route in payload.structural_routes)
    assert len(payload.backlog) == 15
    by_variable = {row.variable_id: row for row in payload.backlog}
    assert by_variable["government.balance"].gap_class is GapClass.DATA_GAP
    assert by_variable["government.balance"].classification_basis == ("independently_reconciled")
    assert by_variable["avg_hh_income_uah"].gap_class is GapClass.NOT_ESTABLISHED

    without_owner_evidence = copy.deepcopy(sources)
    without_owner_evidence["reentry_trace"].pop("requirement_gap")
    changed = build_acquisition_growth_projection(**without_owner_evidence)
    changed_by_variable = {row.variable_id: row for row in changed.backlog}
    assert changed_by_variable["government.balance"].gap_class is GapClass.NOT_ESTABLISHED


def test_acquisition_growth_discloses_zero_ranking_basis_and_voi_owner() -> None:
    """DS15-RANKING-NOT-VOI and DS15-ZERO-SCORE-DISCLOSURE."""

    payload = build_acquisition_growth_projection(**_sources())

    assert payload.summary.family_scorecard_count == 12
    assert payload.summary.actual_network_call_count == 18
    assert payload.summary.selected_record_count == 144
    assert payload.summary.metric_resolution_count == 124
    assert payload.summary.backlog_count == 15
    assert payload.summary.structural_route_count == 3
    assert all(row.binding_confidence == 0.0 for row in payload.backlog)
    assert all(row.ranking_score == 0.0 for row in payload.backlog)
    assert sum(row.route_demand == 2.0 for row in payload.backlog) == 3
    assert sum(row.route_demand == 1.0 for row in payload.backlog) == 12
    assert {row.ranking_method for row in payload.backlog} == {
        "interim_binding_confidence_x_route_demand"
    }
    assert {row.authority_boundary for row in payload.backlog} == {"ranking_only_not_voi"}
    assert {row.voi_owner_fit for row in payload.backlog} == {
        "metric_residual_granularity_not_supported"
    }
    assert {row.voi_owner_integration for row in payload.backlog} == {"routed_to_gy_n13b"}
    assert {row.voi_owner_ref for row in payload.backlog} == {
        "polisyos.runtime.quality.acquisition_planner.plan_evidence_acquisition"
    }


def test_acquisition_growth_v2_distinguishes_unbound_from_measured_zero() -> None:
    sources = _sources()
    census = sources["census"]
    backlog_rows = census["growth_backlog"]
    residual_rows = census["reverse_demand_residuals"]
    assert isinstance(backlog_rows, list) and isinstance(residual_rows, list)
    measured_id = backlog_rows[0]["variable_id"]
    measured_backlog = next(row for row in backlog_rows if row["variable_id"] == measured_id)
    measured_residual = next(row for row in residual_rows if row["variable_id"] == measured_id)
    measured_backlog["gap_kind"] = "connector_gap"
    measured_backlog["binding_confidence"] = 0.0
    measured_backlog["ranking_score"] = 0.0
    measured_residual["gap_kind"] = "connector_gap"
    measured_residual["binding_count"] = 1
    measured_residual["binding_tier_counts"] = {"catalog": 1}
    measured_residual["connector_ids"] = ["fixture.connector"]
    measured_residual["best_binding_confidence"] = 0.0

    legacy = build_acquisition_growth_projection(**sources)
    versioned = build_acquisition_growth_projection_v2(**sources)
    legacy_by_id = {row.variable_id: row for row in legacy.backlog}
    versioned_by_id = {row.variable_id: row for row in versioned.backlog}

    assert versioned.schema_version == "policyos.runtime.acquisition_growth_projection.v2"
    assert tuple(row.variable_id for row in versioned.backlog) == tuple(
        row.variable_id for row in legacy.backlog
    )
    assert tuple(row.rank for row in versioned.backlog) == tuple(row.rank for row in legacy.backlog)
    established = versioned_by_id[measured_id]
    assert established.binding_count == 1
    assert established.gap_kind == "connector_gap"
    assert established.score_status == "established"
    assert established.score_unavailable_reason is None
    assert established.binding_confidence == 0.0
    assert established.ranking_score == 0.0
    assert legacy_by_id[measured_id].ranking_score == 0.0

    unbound = next(row for row in versioned.backlog if row.binding_count == 0)
    assert unbound.gap_kind == "binding_gap"
    assert unbound.score_status == "not_established"
    assert unbound.score_unavailable_reason == "no_binding"
    assert unbound.binding_confidence is None
    assert unbound.ranking_score is None


@pytest.mark.parametrize(
    ("mismatch", "expected_error"),
    [
        ("binding_count", "bound_growth_backlog_gap_kind_mismatch"),
        ("gap_kind", "growth_backlog_residual_gap_kind_mismatch"),
    ],
)
def test_acquisition_growth_v2_rejects_source_evidence_mismatch(
    mismatch: str,
    expected_error: str,
) -> None:
    sources = copy.deepcopy(_sources())
    residual_rows = sources["census"]["reverse_demand_residuals"]
    assert isinstance(residual_rows, list) and residual_rows
    if mismatch == "binding_count":
        residual_rows[0]["binding_count"] = 1
    else:
        backlog_rows = sources["census"]["growth_backlog"]
        assert isinstance(backlog_rows, list) and backlog_rows
        backlog_rows[0]["gap_kind"] = "connector_gap"

    with pytest.raises(ValueError, match=expected_error):
        build_acquisition_growth_projection_v2(**sources)


@pytest.mark.parametrize("score_state", ["absent", "null"])
def test_acquisition_growth_refuses_absent_or_null_owner_ranking_score(
    score_state: str,
) -> None:
    """A removed or null source score is not rewritten as a measured zero."""

    sources = _sources()
    backlog = sources["census"]["growth_backlog"]
    assert isinstance(backlog, list) and backlog
    first_row = backlog[0]
    assert isinstance(first_row, dict)
    assert first_row["ranking_score"] == 0.0
    if score_state == "absent":
        del first_row["ranking_score"]
    else:
        first_row["ranking_score"] = None

    with pytest.raises(ValueError, match="ranking_score_must_be_number"):
        build_acquisition_growth_projection(**sources)


def test_acquisition_growth_keeps_qualification_and_n13b_history_negative() -> None:
    """DS15-QUALIFICATION-DISCLOSURE and DS15-N13B-NEGATIVE-HONESTY."""

    payload = build_acquisition_growth_projection(**_sources())
    history = payload.n13b_history
    qualification = history.epoch_qualification

    assert history.attempt_count == 5
    assert history.raw_response_count == 2
    assert history.response_admitted_count == 0
    assert history.overlay_epoch_count == 0
    assert history.execution_phase == "terminal"
    assert history.admission == "not_reached"
    assert history.world_growth == "no_growth"
    assert history.reentry == "deeper_terminal"
    assert qualification.epoch_state == "pending_epoch_activation"
    assert qualification.status == "not_established"
    assert qualification.code == "policy_admission_missing"
    assert qualification.authority_owner_ref is None
    assert qualification.appointment_state == "unappointed"

    upgraded = qualification.model_dump(mode="json")
    upgraded.update({"epoch_state": "active", "status": "qualified"})
    with pytest.raises(ValidationError):
        EpochQualificationDisclosure.model_validate(upgraded)
