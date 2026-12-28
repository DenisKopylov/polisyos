"""Exercise a persisted three-region program over exact native packages."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    FileSystemCAS,
    PutOptions,
    load_core_json_artifact,
    validate_core_model_json_artifact,
)
from polisyos.foundry.execute import admit_execution_source
from polisyos.ir.governance import InterventionSpec, ScheduleSpec
from polisyos.ir.trinity import ModelSpec
from polisyos.runtime.quality.candidate_mechanism_registry import (
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    DesignSearchProgram,
    DesignSearchRequest,
    execute_design_search_portfolio,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActionTarget,
    execute_legal_action_applicability,
    read_legal_action_applicability,
)
from polisyos.runtime.quality.multi_region_program import (
    _PRODUCER,
    _PROGRAM_SCHEMA,
    _RESULT_CANON,
    _RESULT_PRODUCER,
    _RESULT_SCHEMA,
    CrossRegionMemberOverlap,
    MultiRegionLocalCalculation,
    MultiRegionProgramDeclaration,
    _program_inputs,
    _ProgramReceipt,
    _read_program,
    _result_inputs,
    _ResultReceipt,
    execute_multi_region_program,
    persist_multi_region_program,
    read_multi_region_program,
)
from polisyos.runtime.quality.policy_delivery_incidence import (
    DeliveryCapacityBucket,
    OperatorCapacityPool,
    PolicyDeliveryCapacity,
    persist_policy_delivery_capacity,
)
from polisyos.runtime.quality.policy_package import (
    PolicyPackageRequest,
    PolicyPackageTrust,
    execute_policy_package,
    read_policy_package,
)
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design import FiniteProgramAxis, FiniteProgramBudget
from tests._helpers import current_policy as current_policy_helper
from tests._helpers import design_search_portfolio as design_search_helper
from tests._helpers.candidate_mechanism_registry import build_candidate_mechanism_case
from tests._helpers.current_policy import (
    DistrictAccessFixture,
    DistrictAccessRules,
)
from tests._helpers.current_policy import (
    persist_district_access_fixture as _persist_base_district_access_fixture,
)
from tests._helpers.design_search_portfolio import (
    ACCESS,
    FLOOR,
    _compile_program,
    _decision,
    _measurement,
    _policy,
)
from tests._helpers.legal_action_applicability import (
    LEGAL_AS_OF,
    LEGAL_KNOWN_AT,
    LEGAL_SCOPE,
    build_legal_action_fixture,
)
from tests._helpers.legal_corpus_review import make_legal_corpus_fixture
from tests.integration.runtime_quality import test_temporal_policy_baseline as temporal_fixture

if TYPE_CHECKING:
    from pathlib import Path

    from _pytest.monkeypatch import MonkeyPatch

    from polisyos.core.artifacts import ArtifactRef


pytestmark = pytest.mark.integration

_REGIONS = ("north", "south", "east")
_SAMPLE_IDS = {
    "north": tuple(range(40)),
    "south": tuple(range(30, 70)),
    "east": tuple(range(70, 110)),
}
_POOL = "district-wide-staff-pool"


def _add_third_region_population(
    store: FileSystemCAS, fixture: DistrictAccessFixture
) -> DistrictAccessFixture:
    """Add a controlled third roster while retaining the owner's input schemas."""
    from polisyos.scientist.policy_design.current_policy_inputs import (
        PolicyDeliveryRecord,
        PolicyPopulationCase,
        PolicySlice,
        persist_current_policy_input,
    )

    population = fixture.population
    journal = fixture.journal
    scope = PolicySlice(district="east", group="resident", channel="counter")
    start = date(2026, 1, 1)
    cases = tuple(
        PolicyPopulationCase(
            case_id=f"east-resident-counter-{index:03}", scope=scope, arrived_on=start
        )
        for index in range(96)
    )
    records = tuple(
        PolicyDeliveryRecord(
            case_id=f"east-resident-counter-{index:03}",
            registered_on=start + timedelta(days=2),
            admitted_on=start + timedelta(days=3) if index < 78 else None,
            completed_on=start + timedelta(days=12) if index < 78 else None,
        )
        for index in range(96)
    )
    population = population.model_copy(
        update={"revision": "roster-with-east-control", "cases": (*population.cases, *cases)}
    )
    journal = journal.model_copy(
        update={"revision": "delivery-with-east-control", "records": (*journal.records, *records)}
    )
    population_ref = persist_current_policy_input(store, population)
    journal_ref = persist_current_policy_input(store, journal)
    request = fixture.request.model_copy(
        update={"population_ref": population_ref, "journal_ref": journal_ref}
    )
    return replace(fixture, population=population, journal=journal, request=request)


def _set_local_practice_rate(
    store: FileSystemCAS, fixture: DistrictAccessFixture, region: str
) -> DistrictAccessFixture:
    """Keep each controlled regional replay at the same exact 13/16 rate."""
    from polisyos.scientist.policy_design.current_policy_inputs import (
        persist_current_policy_input,
    )

    prefix = f"{region}-resident-counter-"
    records = []
    for row in fixture.journal.records:
        if row.case_id.startswith(prefix):
            index = int(row.case_id.removeprefix(prefix))
            if index in (180, 181):
                row = row.model_copy(
                    update={
                        "admitted_on": date(2026, 1, 25),
                        "completed_on": date(2026, 1, 25),
                    }
                )
            elif 220 <= index < 224:
                row = row.model_copy(update={"registered_on": date(2026, 1, 25)})
        records.append(row)
    journal = fixture.journal.model_copy(
        update={
            "revision": f"{fixture.journal.revision}-{region}-practice",
            "records": tuple(records),
        }
    )
    journal_ref = persist_current_policy_input(store, journal)
    request = fixture.request.model_copy(update={"journal_ref": journal_ref})
    return replace(fixture, journal=journal, request=request)


def _action(region: str, name: str, member_ids: tuple[int, ...], rate: str) -> InterventionSpec:
    return InterventionSpec.model_validate(
        {
            "intervention_id": name,
            "kind": "tax_subsidy",
            "target": {
                "kind": "predicate",
                "field": "id",
                "operator": "in",
                "value": list(member_ids),
            },
            "target_population_type": "resident",
            "target_region_ids": [region],
            "schedule": ScheduleSpec(start_step=0, duration_steps=1),
            "priority": 0,
            "params": {"rate": Decimal(rate), "target_world_slot": "agents.income"},
            "lex_provision_ref": "notice_rule",
        }
    )


def _regional_package(
    region: str,
    root: Path,
    store: FileSystemCAS,
    monkeypatch: MonkeyPatch,
    fixture_state: dict[str, DistrictAccessRules | None],
) -> tuple[ArtifactRef, PolicyPackageTrust]:
    from polisyos.scientist.policy_design.current_policy_inputs import PolicySlice

    monkeypatch.setattr(
        temporal_fixture,
        "_SCOPE",
        PolicySlice(district=region, group="resident", channel="counter"),
    )

    def persist_scoped_fixture(
        selected_store: FileSystemCAS, **kwargs: object
    ) -> DistrictAccessFixture:
        fixture = _persist_base_district_access_fixture(
            selected_store, rules=fixture_state.get("rules"), **kwargs
        )
        fixture_state["rules"] = fixture.rules
        fixture = (
            _add_third_region_population(selected_store, fixture) if region == "east" else fixture
        )
        if region != "north":
            fixture = _set_local_practice_rate(selected_store, fixture, region)
        return fixture

    monkeypatch.setattr(
        current_policy_helper, "persist_district_access_fixture", persist_scoped_fixture
    )
    fixture = build_candidate_mechanism_case(
        root,
        store=store,
        incomes=(10.5, *((8.0,) * 109)),
    )
    baseline = read_temporal_policy_baseline(
        store, fixture.request.baseline_ref, trust=fixture.trust
    )
    world_ref = baseline.request.world_ref
    world = load_world_model_record(store, world_ref)
    views = world_model_artifact_views(world)
    model = ModelSpec.model_validate(load_core_json_artifact(store, views.model_spec_ref))
    policy = _policy(
        f"{region}_bounded_delivery",
        _action(region, "deliver_primary", _SAMPLE_IDS[region], ".25"),
        _action(region, "deliver_companion", _SAMPLE_IDS[region], ".10"),
    )
    monkeypatch.setattr(design_search_helper, "_arms", lambda: (policy,))
    registry_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            store,
            fixture.request.model_copy(update={"grammar_refs": (fixture.persist_grammar(policy),)}),
            trust=fixture.trust,
        )
    )
    registry = read_candidate_mechanism_registry(store, registry_ref, trust=fixture.trust)
    assert len(registry.candidates) == 1, registry.excluded
    candidate = registry.candidates[0]
    definitions = {
        metric: _measurement(store, metric, baseline.measurement_version)
        for metric in (ACCESS, FLOOR)
    }
    decision_ref = _decision(fixture, definitions, scenario_worlds=(world_ref,))
    slot = world.slot_binding("agents.income")
    assert slot is not None
    metrics = (
        DesignSearchMetric(
            metric_id=ACCESS,
            definition_ref=definitions[ACCESS],
            slot_id="agents.income",
            slot_unit=slot.unit,
            population_ref="resident",
            threshold=10.8,
        ),
        DesignSearchMetric(
            metric_id=FLOOR,
            definition_ref=definitions[FLOOR],
            slot_id="agents.income",
            slot_unit=slot.unit,
            population_ref="resident",
            population_positions=(0,),
            threshold=9.6,
        ),
    )
    search_ref = execute_design_search_portfolio(
        store,
        DesignSearchRequest(
            registry_ref=registry_ref,
            world_ref=world_ref,
            decision_ref=decision_ref,
            model_worlds={"local": world_ref},
            axes=(FiniteProgramAxis(metric_id=ACCESS, unit="ratio", direction="maximize"),),
            metrics=metrics,
            programs=(
                DesignSearchProgram(
                    candidate_id=candidate.candidate_id,
                    compile_reports={
                        "local": _compile_program(fixture, candidate.policy, views, model)
                    },
                ),
            ),
            budget=FiniteProgramBudget(joint_trials=1, work_units=1, protected_trials=1),
        ),
        trust=fixture.trust,
    )
    search = read_design_search_portfolio(store, search_ref, trust=fixture.trust)
    native_ref = search.native_result_refs[candidate.candidate_id]["local"]
    native = admit_execution_source(store, native_ref)
    assert native.basis is not None
    legal_scope = LEGAL_SCOPE.model_copy(update={"territory": region, "population": "resident"})
    legal_targets = tuple(
        LegalActionTarget(
            step_id=action_id,
            policy_ref=native.basis.trinity_bundle_ref,
            requirement_id="notice_rule",
            scope=legal_scope,
        )
        for action_id in ("deliver_primary", "deliver_companion")
    )
    legal_corpus = make_legal_corpus_fixture(
        root / "legal-corpus",
        store=store,
        territory=region,
        population=legal_scope.population,
        purpose=legal_scope.purpose,
    )
    legal = build_legal_action_fixture(
        store,
        targets=legal_targets,
        as_of=LEGAL_AS_OF,
        known_at=LEGAL_KNOWN_AT,
        tmp_path=root / "lex",
        corpus=legal_corpus,
    )
    if region == "south":
        mismatched_target = legal_targets[0].model_copy(
            update={
                "scope": legal_scope.model_copy(update={"territory": "north"}),
            }
        )
        mismatched_ref = execute_legal_action_applicability(
            store,
            legal.request.model_copy(update={"targets": (mismatched_target,)}),
            trust=legal.trust,
        )
        mismatched = read_legal_action_applicability(store, mismatched_ref, trust=legal.trust)
        assert (
            mismatched.actions[0].status,
            mismatched.actions[0].reason,
        ) == ("conditional", "legal_action_corpus_scope_mismatch")
    trust = PolicyPackageTrust(search_trust=fixture.trust, legal_trust=legal.trust)
    legal_refs = {
        target.step_id: execute_legal_action_applicability(
            store,
            legal.request.model_copy(update={"targets": (target,)}),
            trust=legal.trust,
        )
        for target in legal_targets
    }
    start = LEGAL_AS_OF.replace(day=1)
    until = date(start.year, start.month + 1, 1)
    capacity_ref = persist_policy_delivery_capacity(
        store,
        PolicyDeliveryCapacity(
            case_id=fixture.problem.design_problem_id,
            district=region,
            revision=f"{region}-shared-capacity-v1",
            buckets=(
                DeliveryCapacityBucket(
                    start_on=start,
                    until_on=until,
                    channel="counter",
                    slots=40,
                    operator_pool_id=_POOL,
                ),
            ),
            operator_pools=(
                OperatorCapacityPool(
                    pool_id=_POOL,
                    start_on=start,
                    until_on=until,
                    available_minutes=100,
                ),
            ),
        ),
    )
    package_ref = execute_policy_package(
        store,
        PolicyPackageRequest(
            search_ref=search_ref,
            candidate_id=candidate.candidate_id,
            model_id="local",
            legal_refs=legal_refs,
            legal_scope=legal_scope,
            capacity_ref=capacity_ref,
            channel="counter",
            resource_metric_id=ACCESS,
            as_of=LEGAL_AS_OF,
            known_at=LEGAL_KNOWN_AT,
        ),
        trust=trust,
    )
    return package_ref, trust


def test_three_region_joint_composition_reconciles_ids_and_shared_pool(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    # `build_candidate_mechanism_case` reads this model data once per regional WMR.
    import tests._helpers.world_model_record as world_fixture

    monkeypatch.setattr(
        world_fixture,
        "FABRIC_PAYLOAD",
        {
            **world_fixture.FABRIC_PAYLOAD,
            "agents": {
                **world_fixture.FABRIC_PAYLOAD["agents"],
                "agent_id": list(range(110)),
                "age": [18 + (index % 31) for index in range(110)],
            },
        },
    )
    roots = {region: tmp_path / region for region in _REGIONS}
    package_refs: dict[str, ArtifactRef] = {}
    trusts: dict[str, PolicyPackageTrust] = {}
    fixture_state: dict[str, DistrictAccessRules | None] = {"rules": None}
    for region in _REGIONS:
        package_refs[region], trusts[region] = _regional_package(
            region, roots[region], store, monkeypatch, fixture_state
        )
    local_before = read_policy_package(store, package_refs["north"], trust=trusts["north"])
    assert [local_before.full.service_slots_used] == [40]
    assert [local_before.capacity_limit, local_before.capacity_limitation] == [40, None]

    def run_program(regions: tuple[str, ...]):
        declaration = MultiRegionProgramDeclaration(
            world_program_id=f"program-{'-'.join(regions)}",
            member_identity_namespace="controlled-district-resident-roster-v1",
            shared_resource_concept="completed counter service slots",
            shared_operator_pool_id=_POOL,
            local_calculations=tuple(
                MultiRegionLocalCalculation(
                    region_id=region,
                    package_ref=package_refs[region],
                    member_identity_state_path="agents.agent_id",
                )
                for region in regions
            ),
        )
        program_ref = persist_multi_region_program(store, declaration)
        result_ref = execute_multi_region_program(
            store, program_ref, trusts={region: trusts[region] for region in regions}
        )
        reading = read_multi_region_program(
            store, result_ref, trusts={region: trusts[region] for region in regions}
        )
        return reading, result_ref

    one_region, one_region_result_ref = run_program(("north",))
    assert one_region.unique_new_member_count == 40
    assert one_region.raw_local_new_member_count == 40
    assert one_region.cross_region_overlaps == ()
    assert one_region.whole_program_resource_state == "within_limit"
    assert one_region.local_calculations[0].region_id == "north"
    assert read_policy_package(store, package_refs["north"], trust=trusts["north"]) == local_before

    receipt = validate_core_model_json_artifact(_ResultReceipt, store, one_region_result_ref)
    program_receipt = validate_core_model_json_artifact(_ProgramReceipt, store, receipt.program_ref)
    program_without_authority = program_receipt.model_dump(mode="json")
    program_without_authority["declaration"].pop("authority_purpose")
    unbound_program_ref = store.put_json(
        program_without_authority,
        PutOptions(
            kind=_ProgramReceipt.ARTIFACT_KIND,
            media_type=_ProgramReceipt.ARTIFACT_MEDIA_TYPE,
            schema=_PROGRAM_SCHEMA,
            producer=_PRODUCER,
            inputs=_program_inputs(program_receipt),
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="multi_region_program_authority_purpose_mismatch"):
        _read_program(store, unbound_program_ref)

    result_without_authority = receipt.model_dump(mode="json")
    result_without_authority["reading"].pop("authority_purpose")
    unbound_result_ref = store.put_json(
        result_without_authority,
        PutOptions(
            kind=_ResultReceipt.ARTIFACT_KIND,
            media_type=_ResultReceipt.ARTIFACT_MEDIA_TYPE,
            schema=_RESULT_SCHEMA,
            producer=_RESULT_PRODUCER,
            inputs=_result_inputs(receipt),
        ),
        canon_spec=_RESULT_CANON,
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="multi_region_result_authority_purpose_mismatch"):
        read_multi_region_program(store, unbound_result_ref, trusts={"north": trusts["north"]})

    tampered_receipt = receipt.model_copy(
        update={
            "reading": receipt.reading.model_copy(
                update={
                    "unique_population_member_count": (
                        receipt.reading.unique_population_member_count or 0
                    )
                    + 1
                }
            )
        }
    )
    tampered_ref = store.put_json(
        tampered_receipt.model_dump(mode="json"),
        PutOptions(
            kind=_ResultReceipt.ARTIFACT_KIND,
            media_type=_ResultReceipt.ARTIFACT_MEDIA_TYPE,
            schema=_RESULT_SCHEMA,
            producer=_RESULT_PRODUCER,
            inputs=_result_inputs(tampered_receipt),
        ),
        canon_spec=_RESULT_CANON,
        return_selected_profile=True,
    )
    with pytest.raises(
        ValueError,
        match=r"multi_region_result_replay_mismatch:reading\.unique_population_member_count\.value",
    ):
        read_multi_region_program(store, tampered_ref, trusts={"north": trusts["north"]})

    joint, _joint_result_ref = run_program(_REGIONS)
    assert joint.status == "blocked"
    assert joint.raw_local_new_member_count == 120
    assert joint.unique_new_member_count == 110
    assert joint.duplicated_local_assignments == 10
    assert joint.raw_local_roster_count == 330
    assert joint.unique_population_member_count == 110
    assert joint.duplicated_local_roster_rows == 220
    assert joint.cross_region_sample_overlaps == (
        CrossRegionMemberOverlap(region_ids=tuple(sorted(_REGIONS)), member_count=110),
    )
    assert joint.shared_pool_minutes == 100
    assert joint.shared_pool_service_limit == 100
    assert joint.whole_program_resource_state == "exceeded"
    assert "whole_program_shared_operator_pool_exceeded" in joint.reasons
    assert tuple(row.newly_completed_member_count for row in joint.local_calculations) == (
        40,
        40,
        40,
    )
    assert {row.resource_metric_id for row in joint.local_calculations} == {ACCESS}
    assert {row.resource_metric_slot_id for row in joint.local_calculations} == {"agents.income"}
    assert {row.resource_metric_threshold for row in joint.local_calculations} == {10.8}
    assert joint.cross_region_overlaps[0].region_ids == ("north", "south")
    assert joint.cross_region_overlaps[0].member_count == 10
    assert all(
        row.local_constraint_status == "locally_consistent" for row in joint.local_calculations
    ), tuple(
        (
            row.region_id,
            row.local_constraint_status,
            row.local_package_status,
            row.local_physical_resource_state,
            row.local_physical_slot_limit,
            row.newly_completed_member_count,
            tuple(
                (legal.measure_id, legal.status, legal.reason) for legal in row.local_legal_readings
            ),
            tuple(
                (bound.constraint_id, bound.status, bound.reason) for bound in row.local_hard_bounds
            ),
            row.reasons,
        )
        for row in joint.local_calculations
    )
    assert all(
        row.local_physical_resource_state == "within_limit" and row.local_physical_slot_limit == 40
        for row in joint.local_calculations
    )
    assert all(
        bound.status == "compliant"
        for row in joint.local_calculations
        for bound in row.local_hard_bounds
    )
    assert all(
        {legal.status for legal in row.local_legal_readings} == {"admissible"}
        for row in joint.local_calculations
    )
    assert read_policy_package(store, package_refs["north"], trust=trusts["north"]) == local_before
