from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from polisyos.core import artifacts
from polisyos.runtime.quality.acquisition_measurement_handoff import (
    MeasurementAcquisitionHandoff,
    _require_exact_target_binding,
    _validate_measurement_supplier_scope,
    project_measurement_acquisition_request,
)
from polisyos.scientist.methods.search.measurement_voi import (
    MeasurementObjectiveResult,
    MeasurementRequest,
    MeasurementScope,
    SignalDecision,
)


def _ref(suffix: str, kind: str) -> artifacts.ArtifactRef:
    digest = "sha256:" + suffix * 64
    return artifacts.ArtifactRef(
        artifact_id=digest,
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "f" * 64,
    )


def _source_scope(*, denominator: str = "total_labor_force") -> SimpleNamespace:
    return SimpleNamespace(
        population="national_labor_force",
        denominator=denominator,
        quantity_kind="share_of_denominator",
    )


def _scope() -> SimpleNamespace:
    return SimpleNamespace(
        canonical_variable_id="employment.formal_share",
        canonical_unit="percent_gdp",
        country_code="UKR",
        year=2024,
    )


def _request_scope(*, unit: str = "% of GDP", denominator: dict[str, int] | None = None):
    return MeasurementScope(
        measure="employment.formal_share",
        unit=unit,
        estimand="annual formal employment share",
        population="national_labor_force",
        horizon_days=90,
        denominator=denominator or {"total_labor_force": 10_000},
    )


def _supplier(
    *,
    country_codes: tuple[str, ...] = ("UKR",),
    temporal_start: str | None = "2024",
    temporal_end: str | None = "2024",
) -> SimpleNamespace:
    return SimpleNamespace(
        entry=SimpleNamespace(
            source_measure_scope=_source_scope(),
            country_codes=country_codes,
            temporal_start=temporal_start,
            temporal_end=temporal_end,
        )
    )


def test_supplier_scope_accepts_equivalent_unit_and_exact_route_denominator() -> None:
    request = SimpleNamespace(scope=_request_scope())

    _validate_measurement_supplier_scope(
        request=request,
        scope=_scope(),
        supplier=_supplier(),
    )


@pytest.mark.parametrize(
    ("request_scope", "supplier", "scope", "reason"),
    [
        (
            _request_scope(denominator={"total_labor_force": 10_000, "households": 2_000}),
            _supplier(),
            _scope(),
            "measurement_acquisition_scope_mismatch",
        ),
        (
            _request_scope(),
            _supplier(country_codes=("USA",)),
            _scope(),
            "measurement_acquisition_scope_mismatch",
        ),
        (
            _request_scope(),
            _supplier(temporal_start="2023", temporal_end="2023"),
            _scope(),
            "measurement_acquisition_scope_mismatch",
        ),
        (
            _request_scope(),
            _supplier(temporal_start=None),
            _scope(),
            "measurement_acquisition_source_period_unverified",
        ),
    ],
)
def test_supplier_scope_refuses_denominator_geography_or_period_substitution(
    request_scope: MeasurementScope,
    supplier: SimpleNamespace,
    scope: SimpleNamespace,
    reason: str,
) -> None:
    with pytest.raises(ValueError, match=reason):
        _validate_measurement_supplier_scope(
            request=SimpleNamespace(scope=request_scope),
            scope=scope,
            supplier=supplier,
        )


def _measurement_comparison() -> tuple[SimpleNamespace, MeasurementObjectiveResult]:
    supplier_ref = _ref("b", "catalog.acquisition_supplier_declaration")
    report_ref = _ref("a", "scientist.voi_run_report")
    request = MeasurementRequest(
        scope=_request_scope(),
        required_precision=0.25,
        deadline=datetime(2026, 12, 8, 13, 1, 5, tzinfo=UTC),
        cost_ceiling=16,
        cost_unit="normalized service loss",
        source=supplier_ref,
        addressee="supplier owner",
        changes=(
            SignalDecision(
                signal="high",
                probability=0.6,
                options=("activate_targeted_option",),
                risk=3,
            ),
        ),
    )
    comparison = MeasurementObjectiveResult(
        objective="service_loss",
        loss_unit="normalized service loss",
        current_risks={"continue_current_policy": 8},
        current_options=("continue_current_policy",),
        current_risk=8,
        signal_decisions=request.changes,
        evpi=9,
        gross_evsi=6,
        net_value=3,
        next_action="request_measurement",
        next_addressee="supplier owner",
        request=request,
    )
    offer = SimpleNamespace(
        measurement_handoff=MeasurementAcquisitionHandoff(
            report_ref=report_ref,
            objective_id="service_loss",
            maximum_connector_cost_usd=Decimal("125.00"),
        ),
        supplier_ref=supplier_ref,
        scope=SimpleNamespace(
            canonical_variable_id="employment.formal_share",
            canonical_unit="percent_gdp",
            country_code="UKR",
            year=2024,
        ),
    )
    return offer, comparison


def test_projection_carries_exact_measurement_basis_effect_and_unknowns() -> None:
    offer, comparison = _measurement_comparison()
    projection = project_measurement_acquisition_request(
        offer=offer,
        comparison=comparison,
        cost_basis=SimpleNamespace(total_amount=125.0),
    )

    assert projection.estimand == "annual formal employment share"
    assert projection.denominator == {"total_labor_force": 10_000}
    assert projection.horizon_days == 90
    assert projection.required_precision == 0.25
    assert projection.measurement_cost_unit == "normalized service loss"
    assert projection.connector_cost_basis_usd == Decimal("125.0")
    assert projection.connector_cap_usd == Decimal("125.00")
    assert projection.gross_value == 6
    assert projection.net_value == 3
    assert projection.changes_current_choice is True
    assert projection.no_response_options == ("continue_current_policy",)
    assert projection.no_response_effect == "continue_with_current_options"
    assert "acquisition_permission" in projection.unestablished_requirements
    assert "privacy_storage_profile" in projection.unestablished_requirements
    assert "sample_plan" in projection.unestablished_requirements
    assert "request_origin_span" in projection.unestablished_requirements
    assert projection.acquisition_target_digest is None


def test_live_order_requires_matching_target_and_historical_replay_keeps_legacy_reads() -> None:
    digest = "sha256:" + "a" * 64
    _require_exact_target_binding(
        handoff_digest=digest,
        basis_digest=digest,
        request_digest=digest,
        historical_replay=False,
    )
    _require_exact_target_binding(
        handoff_digest=None,
        basis_digest=None,
        request_digest=None,
        historical_replay=True,
    )

    with pytest.raises(ValueError, match="measurement_acquisition_target_unbound"):
        _require_exact_target_binding(
            handoff_digest=None,
            basis_digest=digest,
            request_digest=digest,
            historical_replay=False,
        )
    with pytest.raises(ValueError, match="measurement_acquisition_target_binding_mismatch"):
        _require_exact_target_binding(
            handoff_digest="sha256:" + "b" * 64,
            basis_digest=digest,
            request_digest=digest,
            historical_replay=True,
        )


def test_projection_refuses_measurement_without_positive_net_choice_change() -> None:
    offer, comparison = _measurement_comparison()
    unchanged_request = comparison.request.model_copy(update={"changes": ()})
    unchanged_comparison = comparison.model_copy(
        update={"request": unchanged_request, "next_action": "continue_current"}
    )

    with pytest.raises(ValueError, match="measurement_acquisition_recommendation_not_positive"):
        project_measurement_acquisition_request(
            offer=offer,
            comparison=unchanged_comparison,
            cost_basis=SimpleNamespace(total_amount=125.0),
        )
