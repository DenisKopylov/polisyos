from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.core import artifacts
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.data_forge.read_api import catalog
from polisyos.runtime.quality.acquisition_measurement_handoff import (
    MeasurementAcquisitionHandoff,
    MeasurementObservationRule,
    _require_exact_target_binding,
    _validate_measurement_supplier_scope,
    construct_measurement_acquisition_handoff,
    project_measurement_acquisition_request,
    reopen_measurement_acquisition_handoff,
)
from polisyos.runtime.quality.acquisition_planner import (
    AcquisitionGap,
    AcquisitionGapType,
    AcquisitionStrategy,
    AuthorityLevel,
    MeasurementVOIRankingBinding,
)
from polisyos.scientist.methods.search.measurement_voi import (
    MeasurementAlternative,
    MeasurementCostBasis,
    MeasurementDecisionBasis,
    MeasurementExperiment,
    MeasurementObjective,
    MeasurementObjectiveResult,
    MeasurementRequest,
    MeasurementScope,
    SignalDecision,
    append_measurement_decision,
    persist_measurement_input,
)
from polisyos.scientist.methods.search.voi_models import VOIRunReport
from polisyos.scientist.methods.search.voi_scheduler import persist_voi_run_report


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


def _persisted_positive_voi_case(
    tmp_path: Path,
) -> tuple[
    FileSystemCAS,
    artifacts.ArtifactRef,
    SimpleNamespace,
    tuple[artifacts.ArtifactRef, ...],
    catalog.AcquisitionSupplierDeclaration,
    SimpleNamespace,
]:
    store = FileSystemCAS(tmp_path / "cas")
    from tests.unit.runtime.quality.test_acquisition_planner_source_offers import (
        _controlled_supplier_refs,
    )

    _, supplier_refs = _controlled_supplier_refs(tmp_path / "supplier-catalog", store)
    supplier_ref = supplier_refs[0]
    supplier = catalog.load_acquisition_supplier_declaration(store, supplier_ref)
    supplier_scope = supplier.entry.source_measure_scope
    assert supplier_scope is not None
    denominator = (
        {supplier_scope.denominator: 100}
        if supplier_scope.denominator is not None
        else {"all": 100}
    )
    gap = AcquisitionGap(
        gap_id="gap:service-access",
        gap_type=AcquisitionGapType.ACADEMIC_SCHOLAR_SUPPORT,
        claim_ref="claim:service-access",
        authority_level=AuthorityLevel.RESEARCH,
    )
    target_digest = MeasurementVOIRankingBinding.target_digest(
        run_id="service-access",
        gap=gap,
        strategy=AcquisitionStrategy.PUBLIC_REGISTRY,
        objective_id="service_loss",
    )
    design_problem_ref = "sha256:" + "d" * 64
    scope = SimpleNamespace(
        scenario_id="service-access",
        design_problem_ref=design_problem_ref,
        canonical_variable_id=supplier.entry.target_variable,
        canonical_unit=supplier.entry.canonical_unit,
        country_code=supplier.entry.country_codes[0],
        year=2024,
    )
    basis = MeasurementDecisionBasis(
        decision_id=f"{scope.scenario_id}@{design_problem_ref}",
        decision_owner="service access owner",
        as_of=datetime(2029, 12, 1, tzinfo=UTC),
        scope=MeasurementScope(
            measure=scope.canonical_variable_id,
            unit=scope.canonical_unit,
            estimand="annual access share",
            population=supplier_scope.population,
            horizon_days=90,
            denominator=denominator,
        ),
        policy_rule="service-access/1",
        state_probabilities={"high": 0.5, "low": 0.5},
        group_loss_ceilings={"all": 10},
        alternatives={
            "act": MeasurementAlternative(
                kind="act_now",
                legal_status="permitted",
                loss_by_state_and_group={"high": {"all": 0}, "low": {"all": 4}},
            ),
            "status_quo": MeasurementAlternative(
                kind="status_quo",
                legal_status="permitted",
                loss_by_state_and_group={"high": {"all": 3}, "low": {"all": 0}},
            ),
            "contingent": MeasurementAlternative(
                kind="contingent",
                legal_status="permitted",
                loss_by_state_and_group={"high": {"all": 5}, "low": {"all": 5}},
            ),
            "trial": MeasurementAlternative(
                kind="reversible_trial",
                legal_status="permitted",
                loss_by_state_and_group={"high": {"all": 5}, "low": {"all": 5}},
            ),
            "wait": MeasurementAlternative(
                kind="wait",
                legal_status="permitted",
                loss_by_state_and_group={"high": {"all": 5}, "low": {"all": 5}},
            ),
        },
        objectives={
            "service_loss": MeasurementObjective(loss_unit="service loss", group_weights={"all": 1})
        },
        current_evidence=(),
        acquisition_target_digest=target_digest,
    )
    experiment = MeasurementExperiment(
        decision_id=basis.decision_id,
        scope=basis.scope,
        source=supplier_ref,
        source_addressee="supplier owner",
        access="feasible",
        required_precision=0.1,
        deliver_by=datetime(2030, 1, 1, tzinfo=UTC),
        on_time_probability=1,
        signal_probabilities={
            "high": {"positive": 0.9, "negative": 0.1},
            "low": {"positive": 0.1, "negative": 0.9},
        },
    )
    basis_ref = persist_measurement_input(store, basis)
    experiment_ref = persist_measurement_input(store, experiment)
    cost_ref = persist_measurement_input(
        store,
        MeasurementCostBasis(
            experiment_ref=experiment_ref,
            unit="service loss",
            access=0.25,
            delivery_work=0,
            delay=0,
            opportunity=0,
            mitigation=0,
            cost_ceiling=0.25,
        ),
    )
    report = append_measurement_decision(
        store,
        VOIRunReport(run_id="service-access", total_expected_cost=0, calibration_status="shadow"),
        basis_ref=basis_ref,
        experiment_ref=experiment_ref,
        cost_ref=cost_ref,
    )
    report_ref = persist_voi_run_report(store, report)
    cost_basis = SimpleNamespace(currency="USD", total_amount=Decimal("3"))
    return store, report_ref, scope, supplier_refs, supplier, cost_basis


def test_constructed_handoff_reopens_the_bound_positive_persisted_decision(
    tmp_path: Path,
) -> None:
    store, report_ref, scope, supplier_refs, supplier, cost_basis = _persisted_positive_voi_case(
        tmp_path
    )
    supplier_ref = supplier_refs[0]

    handoff = construct_measurement_acquisition_handoff(
        store,
        report_ref=report_ref,
        objective_id="service_loss",
        scope=scope,
        supplier_ref=supplier_ref,
        cost_basis=cost_basis,
        maximum_connector_cost_usd=Decimal("5"),
        at=datetime(2029, 12, 15, tzinfo=UTC),
        observation_rule=MeasurementObservationRule(
            threshold=Decimal("0.5"), at_or_above="positive", below="negative"
        ),
    )
    comparison = reopen_measurement_acquisition_handoff(
        store,
        handoff=handoff,
        scope=scope,
        supplier_ref=supplier_ref,
        supplier=supplier,
        cost_basis=cost_basis,
        at=datetime(2029, 12, 15, tzinfo=UTC),
    )

    assert handoff.acquisition_target_digest == MeasurementVOIRankingBinding.target_digest(
        run_id="service-access",
        gap=AcquisitionGap(
            gap_id="gap:service-access",
            gap_type=AcquisitionGapType.ACADEMIC_SCHOLAR_SUPPORT,
            claim_ref="claim:service-access",
            authority_level=AuthorityLevel.RESEARCH,
        ),
        strategy=AcquisitionStrategy.PUBLIC_REGISTRY,
        objective_id="service_loss",
    )
    assert supplier.entry.target_variable == scope.canonical_variable_id
    assert supplier.entry.canonical_unit == scope.canonical_unit
    assert scope.country_code in supplier.entry.country_codes
    assert supplier.entry.source_measure_scope is not None
    assert supplier.entry.source_measure_scope.population == "central_government"
    assert comparison.next_action == "request_measurement"
    assert comparison.net_value is not None and comparison.net_value > 0
    assert comparison.request is not None
    assert artifacts.artifact_ref_identity_key(
        comparison.request.source
    ) == artifacts.artifact_ref_identity_key(supplier_ref)
    offer = SimpleNamespace(measurement_handoff=handoff, supplier_ref=supplier_ref, scope=scope)
    projection = project_measurement_acquisition_request(
        offer=offer, comparison=comparison, cost_basis=cost_basis
    )
    assert projection.authority == "recommendation_only"
    assert "acquisition_permission" in projection.unestablished_requirements


def test_reopened_handoff_rejects_target_substitution_from_a_persisted_decision(
    tmp_path: Path,
) -> None:
    store, report_ref, scope, supplier_refs, supplier, cost_basis = _persisted_positive_voi_case(
        tmp_path
    )
    supplier_ref = supplier_refs[0]
    handoff = construct_measurement_acquisition_handoff(
        store,
        report_ref=report_ref,
        objective_id="service_loss",
        scope=scope,
        supplier_ref=supplier_ref,
        cost_basis=cost_basis,
        maximum_connector_cost_usd=Decimal("5"),
        at=datetime(2029, 12, 15, tzinfo=UTC),
    )

    substituted = handoff.model_copy(update={"acquisition_target_digest": "sha256:" + "e" * 64})
    with pytest.raises(ValueError, match="measurement_acquisition_target_binding_mismatch"):
        reopen_measurement_acquisition_handoff(
            store,
            handoff=substituted,
            scope=scope,
            supplier_ref=supplier_ref,
            supplier=supplier,
            cost_basis=cost_basis,
            at=datetime(2029, 12, 15, tzinfo=UTC),
        )


def test_handoff_constructor_rejects_a_different_persisted_supplier(
    tmp_path: Path,
) -> None:
    store, report_ref, scope, supplier_refs, _supplier, cost_basis = _persisted_positive_voi_case(
        tmp_path
    )

    with pytest.raises(ValueError, match="measurement_acquisition_supplier_mismatch"):
        construct_measurement_acquisition_handoff(
            store,
            report_ref=report_ref,
            objective_id="service_loss",
            scope=scope,
            supplier_ref=supplier_refs[1],
            cost_basis=cost_basis,
            maximum_connector_cost_usd=Decimal("5"),
            at=datetime(2029, 12, 15, tzinfo=UTC),
        )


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


def test_route_consumer_reopens_real_measurement_offer_and_refuses_lost_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The served route exposes a verified offer for review and withdraws lost bindings."""
    from polisyos.runtime.http.services import acquisition_action_service as action_service_module
    from polisyos.runtime.http.services.acquisition_action_service import (
        AcquisitionActionService,
        AcquisitionRouteReplayPins,
    )

    store, report_ref, scope, supplier_refs, _supplier, cost_basis = _persisted_positive_voi_case(
        tmp_path
    )
    supplier_ref = supplier_refs[0]

    class FixedDateTime(datetime):
        now_value = datetime(2029, 12, 15, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.now_value

    handoff = construct_measurement_acquisition_handoff(
        store,
        report_ref=report_ref,
        objective_id="service_loss",
        scope=scope,
        supplier_ref=supplier_ref,
        cost_basis=cost_basis,
        maximum_connector_cost_usd=Decimal("5"),
        at=FixedDateTime.now_value,
        observation_rule=MeasurementObservationRule(
            threshold=Decimal("0.5"), at_or_above="positive", below="negative"
        ),
    )
    cost_basis_record = SimpleNamespace(
        currency="USD",
        total_amount=cost_basis.total_amount,
        model_dump=lambda **_kwargs: {"currency": "USD", "total_amount": "3"},
    )
    closure = SimpleNamespace(
        tenant_id="tenant-a",
        cell_id="cell-a",
        run_id="service-access",
        source_job_id="source-job",
        route_id="sha256:" + "5" * 64,
        current_projection_hash="sha256:" + "6" * 64,
        planner_report={"fixture": "persisted positive measurement decision"},
        planner_record=SimpleNamespace(
            acquisition_id="acquisition-a",
            recommended_strategy=SimpleNamespace(value="targeted_primary_data_collection"),
        ),
        cost_basis_record=cost_basis_record,
        ordinary_offer=SimpleNamespace(
            measurement_handoff=handoff,
            supplier_ref=supplier_ref,
            scope=scope,
        ),
        prior_paid_input_admission=None,
    )
    service = object.__new__(AcquisitionActionService)
    service.control_service = SimpleNamespace(_artifact_store=store)
    service._authority_provider = SimpleNamespace(
        authority_available=False,
        external_nonclosures=("acquisition_permission:not_established",),
    )
    service._production_execution_port = None
    service._production_execution_bridge_installed = lambda: False
    service._production_execution_bridge_ready = lambda _closure: True
    service._pins = lambda _closure: AcquisitionRouteReplayPins(
        source_job_id="source-job",
        compiled_ref="sha256:" + "1" * 64,
        compiled_content_hash="sha256:" + "2" * 64,
        terminal_event_id="terminal-event",
        design_problem_ref=scope.design_problem_ref,
        cost_basis_hash="sha256:" + "3" * 64,
    )
    service._native_custody_recovery_descriptor = lambda _closure: None
    monkeypatch.setattr(action_service_module, "datetime", FixedDateTime)

    current = service._projection(closure)

    assert current.measurement_request is not None
    assert current.measurement_request.net_value is not None
    assert current.measurement_request.net_value > 0
    assert current.measurement_request.authority == "recommendation_only"
    assert current.measurement_request_status == "candidate"
    assert current.measurement_request_reason == "current_recommendation"
    assert current.measurement_action_readiness == "review_required"
    assert current.authority_capability == "producer_missing"
    assert service._projection(closure).measurement_request == current.measurement_request

    detached_report = handoff.model_copy(
        update={"report_ref": _ref("e", "scientist.voi_run_report")}
    )
    closure.ordinary_offer = SimpleNamespace(
        measurement_handoff=detached_report,
        supplier_ref=supplier_ref,
        scope=scope,
    )
    withdrawn = service._projection(closure)

    assert withdrawn.measurement_request is None
    assert withdrawn.measurement_request_status == "review_required"
    assert withdrawn.measurement_request_reason == "measurement_evidence_unverified"
    assert withdrawn.measurement_action_readiness == "review_required"

    closure.ordinary_offer = SimpleNamespace(
        measurement_handoff=handoff,
        supplier_ref=supplier_ref,
        scope=scope,
    )
    deadline = current.measurement_request.request_deadline

    FixedDateTime.now_value = deadline
    expired = service._projection(closure)

    assert expired.measurement_request is None
    assert expired.measurement_request_status == "stale"
    assert expired.measurement_request_reason == "measurement_deadline_elapsed"
    assert expired.measurement_action_readiness == "blocked"
