"""Reopen the exact Scientist measurement recommendation at the N7 offer boundary."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

import polisyos.scientist.methods.search as search
from polisyos.core import artifacts
from polisyos.data_forge.read_api import catalog

if TYPE_CHECKING:
    from datetime import datetime

    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionCostBasisRecord,
        OrdinaryAcquisitionOffer,
        OrdinaryAcquisitionOfferScope,
    )
    from polisyos.scientist.methods.search import (
        MeasurementObjectiveResult,
        MeasurementProjection,
        MeasurementRequest,
    )


class MeasurementObservationRule(BaseModel):
    """Deployment-selected cut over a scalar in the offer's canonical unit."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    threshold: Decimal = Field(allow_inf_nan=False)
    at_or_above: str = Field(min_length=1, strict=True)
    below: str = Field(min_length=1, strict=True)

    @model_validator(mode="after")
    def _validate_signal_partition(self) -> MeasurementObservationRule:
        if self.below == self.at_or_above:
            raise ValueError("measurement_acquisition_signal_partition_not_distinct")
        return self

    def signal_for(self, value: Decimal) -> str:
        """Select a declared interval using its numeric observation boundary."""
        if not value.is_finite():
            raise ValueError("measurement_acquisition_observation_nonfinite")
        return self.at_or_above if value >= self.threshold else self.below


class MeasurementAcquisitionHandoff(BaseModel):
    """Owner-selected advisory basis for an independently authorized acquisition.

    This handoff binds a recommendation to a selected target. It records neither
    permission to collect, a dispatched order, nor a receipt from an executor.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    report_ref: artifacts.ArtifactRef
    objective_id: str = Field(min_length=1, strict=True)
    acquisition_target_digest: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    maximum_connector_cost_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    observation_rule: MeasurementObservationRule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class MeasurementAcquisitionRequestProjection(BaseModel):
    """Recomputed advisory request and its separately priced connector offer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    authority: Literal["recommendation_only"] = "recommendation_only"
    report_ref: artifacts.ArtifactRef
    supplier_ref: artifacts.ArtifactRef
    objective_id: str
    acquisition_target_digest: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    canonical_variable_id: str
    canonical_unit: str
    population: str
    country_code: str
    year: int
    request_deadline: AwareDatetime
    options_before: tuple[str, ...]
    connector_cost_basis_usd: Decimal
    connector_cap_usd: Decimal
    loss_unit: str
    measurement_cost_ceiling: float
    estimand: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    denominator: dict[str, int] | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )
    horizon_days: int | None = Field(default=None, gt=0, exclude_if=lambda value: value is None)
    required_precision: float | None = Field(
        default=None, gt=0, allow_inf_nan=False, exclude_if=lambda value: value is None
    )
    measurement_cost_unit: str | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )
    gross_value: float | None = Field(
        default=None, ge=0, allow_inf_nan=False, exclude_if=lambda value: value is None
    )
    net_value: float | None = Field(
        default=None, allow_inf_nan=False, exclude_if=lambda value: value is None
    )
    changes_current_choice: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    no_response_options: tuple[str, ...] | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )
    no_response_effect: Literal["continue_with_current_options"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    unestablished_requirements: (
        tuple[
            Literal[
                "source_freshness",
                "source_version",
                "acquisition_permission",
                "supplier_terms",
                "measurement_method",
                "sample_plan",
                "extraction_quality",
                "privacy_storage_profile",
                "rejected_source_comparison",
                "request_origin_span",
            ],
            ...,
        ]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)


class MeasurementAcquisitionOutcome(MeasurementAcquisitionRequestProjection):
    """Candidate decision read from an activated observation and its selected world."""

    activation_ref: artifacts.ArtifactRef
    reentry_ref: artifacts.ArtifactRef
    previous_data_snapshot_ref: artifacts.ArtifactRef
    world_state_ref: artifacts.ArtifactRef
    world_model_record_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    observation_id: str
    observation_value: Decimal = Field(allow_inf_nan=False)
    signal: str
    options_after: tuple[str, ...]
    world_limitations: tuple[str, ...]


def reopen_measurement_acquisition_handoff(
    store: artifacts.ArtifactStore,
    *,
    handoff: MeasurementAcquisitionHandoff,
    scope: OrdinaryAcquisitionOfferScope,
    supplier_ref: artifacts.ArtifactRef,
    supplier: catalog.AcquisitionSupplierDeclaration,
    cost_basis: AcquisitionCostBasisRecord,
    at: datetime,
    historical_replay: bool = False,
) -> MeasurementObjectiveResult:
    """Recompute one live recommendation and bind its exact offer and monetary basis.

    Args:
        store: CAS containing the selected Scientist report and its pinned inputs.
        handoff: The offer's owner-selected report, objective and US dollar cap.
        scope: The independently reopened ordinary N7 need.
        supplier_ref: Selected Catalog declaration already checked by the offer owner.
        supplier: The declaration of the supplier's exact measure and source scope.
        cost_basis: Current recomputed dollar-denominated cost basis.
        at: Applicability time for a new request or a retained historic decision.
        historical_replay: Whether this read only reconstructs a prior result and cannot
            authorize a new order. Legacy unbound history remains readable in this mode.

    Returns:
        The selected advisory comparison for this exact request.

    Raises:
        ValueError: The report, inputs, subject, scope, deadline or dollar cap differs.
    """
    if at.utcoffset() is None:
        raise ValueError("measurement_acquisition_time_unestablished")
    projection, inputs = _read_measurement_projection(store, handoff.report_ref)
    if projection is None or projection.status != "available":
        raise ValueError("measurement_acquisition_recommendation_unverified")
    if projection.decision_id != f"{scope.scenario_id}@{scope.design_problem_ref}":
        raise ValueError("measurement_acquisition_case_revision_mismatch")
    selected = tuple(row for row in projection.objectives if row.objective == handoff.objective_id)
    if len(selected) != 1:
        raise ValueError("measurement_acquisition_request_unavailable")
    (comparison,) = selected
    request = comparison.request
    if request is None:
        raise ValueError("measurement_acquisition_request_unavailable")
    basis = artifacts.validate_core_model_json_artifact(
        search.MeasurementDecisionBasis, store, inputs[search.MEASUREMENT_BASIS_REF]
    )
    _require_exact_target_binding(
        handoff_digest=handoff.acquisition_target_digest,
        basis_digest=basis.acquisition_target_digest,
        request_digest=request.acquisition_target_digest,
        historical_replay=historical_replay,
    )
    if not basis.as_of <= at < request.deadline:
        raise ValueError("measurement_acquisition_request_not_current")
    if artifacts.artifact_ref_identity_key(request.source) != artifacts.artifact_ref_identity_key(
        supplier_ref
    ):
        raise ValueError("measurement_acquisition_supplier_mismatch")

    _validate_measurement_supplier_scope(request=request, scope=scope, supplier=supplier)
    if (
        comparison.next_action != "request_measurement"
        or comparison.net_value is None
        or comparison.net_value <= 0
        or not request.changes
    ):
        raise ValueError("measurement_acquisition_recommendation_not_positive")
    if (
        cost_basis.currency != "USD"
        or Decimal(str(cost_basis.total_amount)) > handoff.maximum_connector_cost_usd
    ):
        raise ValueError("measurement_acquisition_monetary_cap_exceeded")
    if handoff.observation_rule is not None and {
        row.signal for row in comparison.signal_decisions
    } != {handoff.observation_rule.at_or_above, handoff.observation_rule.below}:
        raise ValueError("measurement_acquisition_signal_basis_mismatch")
    return comparison


def construct_measurement_acquisition_handoff(
    store: artifacts.ArtifactStore,
    *,
    report_ref: artifacts.ArtifactRef,
    objective_id: str,
    scope: OrdinaryAcquisitionOfferScope,
    supplier_ref: artifacts.ArtifactRef,
    cost_basis: AcquisitionCostBasisRecord,
    maximum_connector_cost_usd: Decimal,
    at: datetime,
    observation_rule: MeasurementObservationRule | None = None,
) -> MeasurementAcquisitionHandoff:
    """Construct a candidate handoff from the exact persisted positive VOI decision.

    The supplier declaration is reopened through the catalog reader. The VOI report,
    its selected measurement inputs, target digest, current scope, and cost are then
    re-read before returning. The returned value is still advisory and does not carry
    an order, collection permission, dispatch event, or executor receipt.
    """
    if at.utcoffset() is None:
        raise ValueError("measurement_acquisition_time_unestablished")
    projection, _inputs = _read_measurement_projection(store, report_ref)
    if projection is None or projection.status != "available":
        raise ValueError("measurement_acquisition_recommendation_unverified")
    if projection.decision_id != f"{scope.scenario_id}@{scope.design_problem_ref}":
        raise ValueError("measurement_acquisition_case_revision_mismatch")
    selected = tuple(row for row in projection.objectives if row.objective == objective_id)
    if len(selected) != 1 or selected[0].request is None:
        raise ValueError("measurement_acquisition_request_unavailable")
    request = selected[0].request
    if request.acquisition_target_digest is None:
        raise ValueError("measurement_acquisition_target_unbound")
    if artifacts.artifact_ref_identity_key(request.source) != artifacts.artifact_ref_identity_key(
        supplier_ref
    ):
        raise ValueError("measurement_acquisition_supplier_mismatch")
    supplier = catalog.load_acquisition_supplier_declaration(store, supplier_ref)
    handoff = MeasurementAcquisitionHandoff(
        report_ref=report_ref,
        objective_id=objective_id,
        acquisition_target_digest=request.acquisition_target_digest,
        maximum_connector_cost_usd=maximum_connector_cost_usd,
        observation_rule=observation_rule,
    )
    reopen_measurement_acquisition_handoff(
        store,
        handoff=handoff,
        scope=scope,
        supplier_ref=supplier_ref,
        supplier=supplier,
        cost_basis=cost_basis,
        at=at,
    )
    return handoff


def _read_measurement_projection(
    store: artifacts.ArtifactStore,
    ref: artifacts.ArtifactRef,
) -> tuple[MeasurementProjection | None, dict[str, artifacts.ArtifactRef]]:
    """Reopen the report and its exact selected basis, experiment, and cost inputs."""
    if (
        ref.kind != search.VOI_RUN_REPORT_KIND
        or ref.media_type != "application/json"
        or ref.manifest_profile_sha256 is None
        or not store.verify(ref).ok
    ):
        raise ValueError("measurement_acquisition_report_unverified")
    report = search.load_voi_run_report(store, ref)
    records = tuple(
        row for row in report.decisions if row.decision_type is search.VOIDecisionType.MEASUREMENT
    )
    if len(records) != 1:
        raise ValueError("measurement_acquisition_decision_not_unique")
    (measurement,) = records
    input_roles_by_kind = {
        search.MeasurementDecisionBasis.ARTIFACT_KIND: search.MEASUREMENT_BASIS_REF,
        search.MeasurementExperiment.ARTIFACT_KIND: search.MEASUREMENT_EXPERIMENT_REF,
        search.MeasurementCostBasis.ARTIFACT_KIND: search.MEASUREMENT_COST_REF,
    }
    inputs: dict[str, artifacts.ArtifactRef] = {}
    for item in measurement.input_refs:
        role = input_roles_by_kind.get(item.kind)
        if role is None or role in inputs or item.manifest_profile_sha256 is None:
            raise ValueError("measurement_acquisition_input_set_mismatch")
        inputs[role] = item
    if len(inputs) != len(input_roles_by_kind):
        raise ValueError("measurement_acquisition_input_set_mismatch")
    projection = search.read_measurement_decision(
        store, report, report_ref=ref, run_id=report.run_id, selected_inputs=inputs
    )
    return projection, inputs


def _source_period_covers_scope(
    supplier: catalog.AcquisitionSupplierDeclaration, year: int
) -> bool:
    """Require the selected supplier declaration to cover the exact route year."""
    start = _year_from_source_bound(supplier.entry.temporal_start)
    end = _year_from_source_bound(supplier.entry.temporal_end)
    return start is not None and end is not None and start <= year <= end


def _validate_measurement_supplier_scope(
    *,
    request: MeasurementRequest,
    scope: OrdinaryAcquisitionOfferScope,
    supplier: catalog.AcquisitionSupplierDeclaration,
) -> None:
    """Require the selected supplier to cover the exact variable and route scope."""
    requested_scope = request.scope
    declared_scope = supplier.entry.source_measure_scope
    scope_unit = catalog.normalize_acquisition_unit(scope.canonical_unit)
    if (
        declared_scope is None
        or not scope_unit
        or requested_scope.measure != scope.canonical_variable_id
        or catalog.normalize_acquisition_unit(requested_scope.unit) != scope_unit
        or declared_scope.population != requested_scope.population
        or (
            declared_scope.denominator is not None
            and declared_scope.denominator not in requested_scope.denominator
        )
        or (
            declared_scope.quantity_kind == "share_of_denominator"
            and set(requested_scope.denominator) != {declared_scope.denominator}
        )
        or scope.country_code not in supplier.entry.country_codes
    ):
        raise ValueError("measurement_acquisition_scope_mismatch")
    if not _source_period_is_established(supplier):
        raise ValueError("measurement_acquisition_source_period_unverified")
    if not _source_period_covers_scope(supplier, scope.year):
        raise ValueError("measurement_acquisition_scope_mismatch")


def _source_period_is_established(supplier: catalog.AcquisitionSupplierDeclaration) -> bool:
    """Return whether both supplier period bounds have a known year."""
    return (
        _year_from_source_bound(supplier.entry.temporal_start) is not None
        and _year_from_source_bound(supplier.entry.temporal_end) is not None
    )


def _year_from_source_bound(value: str | None) -> int | None:
    """Read the year prefix of a catalog period without guessing unknown formats."""
    if value is None or len(value) < 4 or not value[:4].isdigit():
        return None
    return int(value[:4])


def project_measurement_acquisition_request(
    *,
    offer: OrdinaryAcquisitionOffer,
    comparison: MeasurementObjectiveResult,
    cost_basis: AcquisitionCostBasisRecord,
) -> MeasurementAcquisitionRequestProjection:
    """Expose an already reopened comparison and the authenticated route's cost."""
    handoff, request = offer.measurement_handoff, comparison.request
    if handoff is None or request is None:
        raise ValueError("measurement_acquisition_request_unavailable")
    if comparison.gross_evsi is None or comparison.net_value is None:
        raise ValueError("measurement_acquisition_value_not_established")
    changed_choice = any(
        not set(row.options).intersection(comparison.current_options) for row in request.changes
    )
    if comparison.next_action != "request_measurement" or not changed_choice:
        raise ValueError("measurement_acquisition_recommendation_not_positive")
    return MeasurementAcquisitionRequestProjection(
        report_ref=handoff.report_ref,
        supplier_ref=offer.supplier_ref,
        objective_id=comparison.objective,
        acquisition_target_digest=request.acquisition_target_digest,
        canonical_variable_id=offer.scope.canonical_variable_id,
        canonical_unit=offer.scope.canonical_unit,
        population=request.scope.population,
        country_code=offer.scope.country_code,
        year=offer.scope.year,
        request_deadline=request.deadline,
        options_before=comparison.current_options,
        connector_cost_basis_usd=Decimal(str(cost_basis.total_amount)),
        connector_cap_usd=handoff.maximum_connector_cost_usd,
        loss_unit=comparison.loss_unit,
        measurement_cost_ceiling=request.cost_ceiling,
        estimand=request.scope.estimand,
        denominator=request.scope.denominator,
        horizon_days=request.scope.horizon_days,
        required_precision=request.required_precision,
        measurement_cost_unit=request.cost_unit,
        gross_value=comparison.gross_evsi,
        net_value=comparison.net_value,
        changes_current_choice=changed_choice,
        no_response_options=comparison.current_options,
        no_response_effect="continue_with_current_options",
        unestablished_requirements=(
            "source_freshness",
            "source_version",
            "acquisition_permission",
            "supplier_terms",
            "measurement_method",
            "sample_plan",
            "extraction_quality",
            "privacy_storage_profile",
            "rejected_source_comparison",
            "request_origin_span",
        ),
    )


def _require_exact_target_binding(
    *,
    handoff_digest: str | None,
    basis_digest: str | None,
    request_digest: str | None,
    historical_replay: bool,
) -> None:
    """Require a live handoff to match its owner-selected exact acquisition target."""
    if request_digest != basis_digest or (
        handoff_digest is not None and handoff_digest != basis_digest
    ):
        raise ValueError("measurement_acquisition_target_binding_mismatch")
    if historical_replay:
        return
    if basis_digest is None or handoff_digest is None:
        raise ValueError("measurement_acquisition_target_unbound")


def resolve_measurement_observation_signal(
    *,
    rule: MeasurementObservationRule,
    comparison: MeasurementObjectiveResult,
    scope: OrdinaryAcquisitionOfferScope,
    observation: catalog.CanonicalAcquisitionObservation,
    world_value: Decimal,
) -> tuple[str, tuple[str, ...]]:
    """Condition the native comparison on one matching observed annual scalar."""
    request = comparison.request
    if request is None:
        raise ValueError("measurement_acquisition_request_unavailable")
    if (
        observation.canonical_var != scope.canonical_variable_id
        or observation.country_code != scope.country_code
        or observation.year != scope.year
        or observation.survey_year is not None
        or observation.wave is not None
        or observation.observation_class is not catalog.ObservationProvenanceClass.OBSERVED
    ):
        raise ValueError("measurement_acquisition_observation_scope_mismatch")
    measured = Decimal(str(observation.value))
    signal = rule.signal_for(measured)
    if rule.signal_for(world_value) != signal or abs(world_value - measured) > Decimal(
        str(request.required_precision)
    ):
        raise ValueError("measurement_acquisition_world_observation_mismatch")
    rows = tuple(row for row in comparison.signal_decisions if row.signal == signal)
    if len(rows) != 1 or not rows[0].options:
        raise ValueError("measurement_acquisition_signal_basis_mismatch")
    return signal, rows[0].options
