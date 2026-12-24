from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.core import artifacts
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.data_forge.read_api import catalog
from polisyos.runtime.http.services.acquisition_surface_execution import (
    _require_live_variable_route,
)
from polisyos.runtime.quality import generation_cycle
from polisyos.runtime.quality.acquisition_executor import (
    LiveAcquisitionExecutionError,
    LiveCatalogExecutionConstraints,
)
from polisyos.runtime.quality.acquisition_measurement_handoff import (
    MeasurementAcquisitionHandoff,
    MeasurementObservationRule,
    reopen_measurement_acquisition_handoff,
    resolve_measurement_observation_signal,
)
from polisyos.runtime.quality.acquisition_planner import (
    AcquisitionStrategy,
    MeasurementVOIRankingBinding,
    OrdinaryAcquisitionOffer,
    OrdinaryAcquisitionOfferScope,
    verify_ordinary_acquisition_offers,
)
from polisyos.scientist.methods.search.measurement_voi import (
    MeasurementAlternative,
    MeasurementCostBasis,
    MeasurementDecisionBasis,
    MeasurementExperiment,
    MeasurementObjective,
    MeasurementScope,
    append_measurement_decision,
    persist_measurement_input,
)
from polisyos.scientist.methods.search.voi_models import VOIRunReport
from polisyos.scientist.methods.search.voi_scheduler import persist_voi_run_report
from tests._helpers.acquisition_production import install_fixture_wdi_cost_basis, persist_wdi_route
from tests._helpers.lane01_wdi_profiles import (
    CandidateWDIProfile,
    FixtureWDIRoleBinding,
    build_fixture_wdi_authority_bundle,
)
from tests._helpers.runtime_http import _build_control_service
from tests.unit.runtime.quality.test_substrate_registry import _write_substrate_catalog_fixture

if TYPE_CHECKING:
    from pathlib import Path


_VARIABLE = "government.balance"
_ORIGINAL_DATASET = "GC.BAL.CASH.GD.ZS"
_ALTERNATE_DATASET = "GC.BAL.FIXTURE.ZS"


def _prospective_measurement_report(
    store: artifacts.FileSystemCAS,
    scope: OrdinaryAcquisitionOfferScope,
    supplier_ref: artifacts.ArtifactRef,
    clock: datetime,
    *,
    population: str = "central_government",
    case_revision: str | None = None,
    acquisition_target_digest: str | None = None,
) -> artifacts.ArtifactRef:
    """Build and seal a genuinely useful measurement for the selected N7 case."""
    measure = MeasurementScope(
        measure=scope.canonical_variable_id,
        unit=scope.canonical_unit,
        estimand="annual central government cash balance",
        population=population,
        horizon_days=365,
        denominator={population: 1},
    )
    loss_unit = "normalized gap loss"
    decision_id = f"{scope.scenario_id}@{case_revision or scope.design_problem_ref}"
    basis = MeasurementDecisionBasis(
        decision_id=decision_id,
        decision_owner="fixture-policy-owner",
        as_of=clock - timedelta(days=1),
        scope=measure,
        policy_rule="fixture-fiscal-policy/v1",
        state_probabilities={"high": 0.5, "low": 0.5},
        group_loss_ceilings={population: 150},
        alternatives={
            name: MeasurementAlternative(
                kind=kind,
                legal_status="permitted",
                loss_by_state_and_group={"high": {population: high}, "low": {population: low}},
            )
            for name, kind, high, low in (
                ("act", "act_now", 0, 100),
                ("keep", "status_quo", 60, 20),
                ("contingent", "contingent", 90, 90),
                ("trial", "reversible_trial", 100, 100),
                ("wait", "wait", 100, 100),
            )
        },
        objectives={
            "loss": MeasurementObjective(loss_unit=loss_unit, group_weights={population: 1})
        },
        current_evidence=(scope.compiled_ref,),
        acquisition_target_digest=acquisition_target_digest,
    )
    experiment_ref = persist_measurement_input(
        store,
        MeasurementExperiment(
            decision_id=decision_id,
            scope=measure,
            source=supplier_ref,
            source_addressee="fixture-supplier-owner",
            access="feasible",
            required_precision=0.25,
            deliver_by=clock + timedelta(hours=12),
            on_time_probability=1,
            signal_probabilities={"high": {"+": 1, "-": 0}, "low": {"+": 0, "-": 1}},
        ),
    )
    report = append_measurement_decision(
        store,
        VOIRunReport(
            run_id=f"{scope.run_id}.measurement",
            total_expected_cost=0,
            calibration_status="fixture_qualified",
        ),
        basis_ref=persist_measurement_input(store, basis),
        experiment_ref=experiment_ref,
        cost_ref=persist_measurement_input(
            store,
            MeasurementCostBasis(
                experiment_ref=experiment_ref,
                unit=loss_unit,
                access=1,
                delivery_work=1,
                delay=1,
                opportunity=1,
                mitigation=0,
                cost_ceiling=4,
            ),
        ),
    )
    return persist_voi_run_report(store, report)


def _controlled_supplier_refs(
    repo_root: Path, store: artifacts.FileSystemCAS
) -> tuple[catalog.CanonicalAcquisitionAuthority, tuple[artifacts.ArtifactRef, ...]]:
    """Configure real Catalog edges for tests of source and geography selection."""
    original = CandidateWDIProfile(
        construct="fiscal.government_balance",
        indicator_id=_ORIGINAL_DATASET,
        source_title="Government cash balance (% of GDP)",
        source_description="Annual government cash balance as a share of GDP.",
        target_slot=_VARIABLE,
        raw_unit="percent_gdp",
        canonical_unit="percent_gdp",
        transform="identity",
        transform_ref="fabric://units/percent-gdp-identity/v1",
        population="central_government",
        fixture_value=1.0,
        source_provenance_class="observed",
        country_code="UKR",
        country_id="UA",
        year=2024,
        catalog_metric_id="gov_balance",
    )
    profiles = (
        original,
        replace(
            original,
            target_slot="fixture.government_balance_alternative",
            indicator_id=_ALTERNATE_DATASET,
        ),
        replace(original, target_slot="fixture.government_balance_alias"),
        replace(
            original,
            target_slot="fixture.government_balance_foreign",
            indicator_id="GC.BAL.FIXTURE.USA.ZS",
            country_code="USA",
            country_id="US",
        ),
    )
    authority, produced = build_fixture_wdi_authority_bundle(
        repo_root,
        profiles,
        role_bindings={
            profile.target_slot: FixtureWDIRoleBinding(attempt_ids=(f"offer-{index}",))
            for index, profile in enumerate(profiles)
        },
    )
    # The fixture builder uses distinct target names to make independent Catalog
    # edges. The deployment aligns those edges to the same canonical variable.
    entries = []
    for entry in produced:
        values = dict(entry)
        del values["entry_id"]
        values["target_variable"] = _VARIABLE
        entries.append(catalog.build_authority_entry(**values))
    registry = catalog.build_authority_registry(
        baseline_content_sha256=authority.provision.baseline_content_sha256,
        l5_measurement_registry_sha256=authority.provision.l5_measurement_registry_content_sha256,
        entries=tuple(entries),
    )
    authority.registry_path.write_text(
        json.dumps(registry.model_dump(mode="json"), sort_keys=True), encoding="utf-8"
    )
    entry_ids = {old.entry_id: new.entry_id for old, new in zip(produced, entries, strict=True)}
    receipt_provisions = [
        {**receipt.model_dump(mode="json"), "entry_id": entry_ids[receipt.entry_id]}
        for receipt in authority.provision.live_harness_receipts
    ]
    receipt_provisions.sort(key=lambda row: (row["entry_id"], row["attempt_id"]))
    provision = catalog.build_acquisition_authority_provision(
        baseline_owner_ref=authority.provision.baseline_owner_ref,
        baseline_content_sha256=authority.provision.baseline_content_sha256,
        l5_measurement_registry_owner_ref=authority.provision.l5_measurement_registry_owner_ref,
        l5_measurement_registry_content_sha256=(
            authority.provision.l5_measurement_registry_content_sha256
        ),
        live_harness_receipts=tuple(receipt_provisions),
    )
    (repo_root / catalog.DEFAULT_ACQUISITION_AUTHORITY_PROVISION).write_text(
        json.dumps(provision.model_dump(mode="json"), sort_keys=True), encoding="utf-8"
    )
    authority = catalog.CanonicalAcquisitionAuthority.from_provision(
        repo_root=repo_root, baseline_path=authority.baseline_path
    )
    return authority, tuple(
        catalog.persist_acquisition_supplier_declaration(store, authority, entry_id=entry.entry_id)
        for entry in entries
    )


@pytest.mark.asyncio
async def test_costed_n7_offers_require_distinct_catalog_fetches_and_current_scope_price(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(generation_cycle, "_N7_SOURCE_SEMANTIC_EMISSION_ENABLED", True)
    install_fixture_wdi_cost_basis(monkeypatch)
    substrate = tmp_path / "substrate"
    _write_substrate_catalog_fixture(substrate)
    store = artifacts.FileSystemCAS(tmp_path / "cas")
    control = _build_control_service(tmp_path / "control", artifact_store=store)
    try:
        route, _ = await persist_wdi_route(control, generation_cycle_repo_root=substrate)
        assert _require_live_variable_route(route) == _VARIABLE
        record = route.planner_record
        gap = route.source_cycle.value_port.acquisition_requirement
        plan_ref = route.source_cycle.acquisition_routing_report_ref
        job = control._control_store.get_job(route.source_job_id)
        assert job is not None
        assert gap is not None and plan_ref is not None and record.compiled_requirement_ref
        with tenant_scope(None, tenant_id=route.tenant_id, cell_id=route.cell_id):
            # The ordinary compiled cycle stores the legacy default pointer.
            selected_plan_ref = artifacts.artifact_ref_for_manifest(store.get_manifest(plan_ref))
        scope = OrdinaryAcquisitionOfferScope(
            tenant_id=route.tenant_id,
            cell_id=route.cell_id,
            run_id=route.run_id,
            source_job_id=route.source_job_id,
            design_problem_ref=route.design_problem_ref,
            candidate_id=route.source_cycle.selected_candidate_ref,
            compiled_ref=artifacts.ArtifactRef.model_validate(
                job.progress["compiled_recursive_generation_cycle_artifact_ref"]
            ),
            scenario_id=route.design_problem.design_problem_id,
            planner_report_ref=selected_plan_ref,
            planner_record_id=record.acquisition_id,
            compiled_requirement_ref=record.compiled_requirement_ref,
            source_gap_id=gap.requirement_gap_id,
            canonical_variable_id=_VARIABLE,
            canonical_unit="percent_gdp",
            country_code=route.design_problem.jurisdiction_time.region,
            year=int(route.design_problem.jurisdiction_time.data_time),
        )
        constraints = LiveCatalogExecutionConstraints(
            country_code=scope.country_code,
            start_year=scope.year,
            end_year=scope.year,
            page_size=1_000,
            max_response_bytes=65_536,
            max_decompressed_bytes=65_536,
            timeout_cap_seconds=15.0,
            heartbeat_cap_seconds=5.0,
        )
        now = datetime(2026, 11, 19, tzinfo=UTC)
        with tenant_scope(None, tenant_id=scope.tenant_id, cell_id=scope.cell_id):
            authority, refs = _controlled_supplier_refs(tmp_path / "offers", store)
            original, alternative, alias, foreign_supplier = (
                OrdinaryAcquisitionOffer(
                    scope=scope,
                    supplier_ref=ref,
                    cost_basis_hash=route.cost_basis_hash,
                    effective_at=now - timedelta(days=1),
                    expires_at=now + timedelta(days=1 + index),
                )
                for index, ref in enumerate(refs)
            )

            def verify(*offers: OrdinaryAcquisitionOffer, time: datetime = now) -> tuple[str, ...]:
                reopened = verify_ordinary_acquisition_offers(
                    store,
                    authority=authority,
                    scope=scope,
                    planner_report=route.planner_report,
                    cost_basis=route.cost_basis_record,
                    constraints=constraints,
                    offers=offers,
                    now=time,
                )
                assert all(result.cost_basis == route.cost_basis_record for result in reopened)
                return tuple(result.source.registration.request_dataset_id for result in reopened)

            assert verify(original, alternative) == (_ORIGINAL_DATASET, _ALTERNATE_DATASET)
            assert verify(alias) == (_ORIGINAL_DATASET,)
            assert original.supplier_ref != alias.supplier_ref
            assert original.content_hash != alias.content_hash
            with pytest.raises(ValueError, match="ordinary_acquisition_offer_source_not_distinct"):
                verify(original, alias)
            with pytest.raises(ValueError, match="ordinary_acquisition_offer_scope_mismatch"):
                verify(
                    original,
                    alternative.model_copy(
                        update={"scope": scope.model_copy(update={"candidate_id": "foreign"})}
                    ),
                )
            with pytest.raises(
                LiveAcquisitionExecutionError, match="live_request_outside_authority_countries"
            ):
                verify(original, foreign_supplier)
            with pytest.raises(ValueError, match="ordinary_acquisition_offer_not_current"):
                verify(original, alternative.model_copy(update={"expires_at": now}))
            with pytest.raises(ValueError, match="ordinary_acquisition_offer_cost_mismatch"):
                verify(
                    original,
                    alternative.model_copy(update={"cost_basis_hash": "sha256:" + "0" * 64}),
                )
            target_digest = MeasurementVOIRankingBinding.target_digest(
                run_id=f"{scope.run_id}.measurement",
                gap=gap.to_acquisition_gap(),
                strategy=AcquisitionStrategy.PUBLIC_REGISTRY,
                objective_id="loss",
            )
            recommendation = MeasurementAcquisitionHandoff(
                report_ref=_prospective_measurement_report(
                    store,
                    scope,
                    original.supplier_ref,
                    now,
                    acquisition_target_digest=target_digest,
                ),
                objective_id="loss",
                acquisition_target_digest=target_digest,
                maximum_connector_cost_usd=Decimal(str(route.cost_basis_record.total_amount)),
                observation_rule=MeasurementObservationRule(
                    threshold=Decimal("1.15"), at_or_above="+", below="-"
                ),
            )
            proposal = original.model_copy(update={"measurement_handoff": recommendation})
            assert verify(proposal) == (_ORIGINAL_DATASET,)
            assert proposal.content_hash != original.content_hash
            assert "measurement_handoff" not in original.model_dump(mode="json")
            rule = recommendation.observation_rule
            assert rule is not None
            forged = recommendation.model_copy(
                update={"observation_rule": rule.model_copy(update={"at_or_above": "manual"})}
            )
            with pytest.raises(ValueError, match="measurement_acquisition_signal_basis_mismatch"):
                verify(proposal.model_copy(update={"measurement_handoff": forged}))
            supplier = catalog.load_acquisition_supplier_declaration(store, original.supplier_ref)
            measurement = reopen_measurement_acquisition_handoff(
                store,
                handoff=recommendation,
                scope=scope,
                supplier_ref=original.supplier_ref,
                supplier=supplier,
                cost_basis=route.cost_basis_record,
                at=now,
            )
            assert measurement.request is not None
            assert measurement.request.acquisition_target_digest == target_digest
            row = catalog.CanonicalAcquisitionObservation(
                observation_id="fiscal-ukr-2024",
                dataset_id=supplier.entry.landing_dataset_id,
                raw_variable=supplier.entry.catalog_raw_variable,
                canonical_var=scope.canonical_variable_id,
                country_code=scope.country_code,
                year=scope.year,
                value=1.2,
                acquisition_method="controlled",
                source_watermark="same-supplier-fixture",
                dataset_version="fiscal-control-v1",
                observation_class=catalog.ObservationProvenanceClass.OBSERVED,
            )
            assert measurement.current_options == ("keep",)
            assert resolve_measurement_observation_signal(
                rule=rule,
                comparison=measurement,
                scope=scope,
                observation=row,
                world_value=Decimal("1.2"),
            ) == ("+", ("act",))
            assert resolve_measurement_observation_signal(
                rule=rule,
                comparison=measurement,
                scope=scope,
                observation=row.model_copy(update={"value": 1.1}),
                world_value=Decimal("1.1"),
            ) == ("-", ("keep",))
            with pytest.raises(
                ValueError, match="measurement_acquisition_world_observation_mismatch"
            ):
                resolve_measurement_observation_signal(
                    rule=rule,
                    comparison=measurement,
                    scope=scope,
                    observation=row,
                    world_value=Decimal("1.1"),
                )
            with pytest.raises(ValueError, match="measurement_acquisition_request_not_current"):
                verify(proposal, time=now + timedelta(hours=13))
            with pytest.raises(ValueError, match="measurement_acquisition_supplier_mismatch"):
                verify(alternative.model_copy(update={"measurement_handoff": recommendation}))
            with pytest.raises(ValueError, match="measurement_acquisition_monetary_cap_exceeded"):
                verify(
                    proposal.model_copy(
                        update={
                            "measurement_handoff": recommendation.model_copy(
                                update={"maximum_connector_cost_usd": Decimal("4")}
                            )
                        }
                    )
                )
            for values, explanation in (
                (
                    {"population": "all_residents"},
                    "measurement_acquisition_target_binding_mismatch",
                ),
                (
                    {"case_revision": "sha256:" + "2" * 64},
                    "measurement_acquisition_case_revision_mismatch",
                ),
            ):
                sibling = recommendation.model_copy(
                    update={
                        "report_ref": _prospective_measurement_report(
                            store, scope, original.supplier_ref, now, **values
                        )
                    }
                )
                with pytest.raises(ValueError, match=explanation):
                    verify(proposal.model_copy(update={"measurement_handoff": sibling}))
    finally:
        control.close()
