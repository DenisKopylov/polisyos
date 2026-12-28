"""Exercise seven real actions under a bounded, separately selected work profile."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from itertools import combinations
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    CoreJsonReadLimits,
    Ed25519Signer,
    KeyPair,
    PutOptions,
    SchemaInfo,
    load_core_json_artifact,
)
from polisyos.core.contracts.resource_policy import resolve_limit
from polisyos.foundry.execute import admit_execution_source
from polisyos.ir.trinity import ModelSpec
from polisyos.runtime.quality import policy_package as package_owner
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
from polisyos.runtime.quality.legal_action_applicability import LegalActionTarget
from polisyos.runtime.quality.policy_delivery_incidence import (
    DeliveryCapacityBucket,
    PolicyDeliveryCapacity,
    persist_policy_delivery_capacity,
)
from polisyos.runtime.quality.policy_package import (
    PackageMandateProfile,
    PackageMandateSigner,
    PolicyPackageChoiceRequest,
    PolicyPackageMandate,
    PolicyPackageMandateRequest,
    PolicyPackageRequest,
    PolicyPackageTrust,
    execute_policy_package,
    persist_mandated_policy_package,
    persist_policy_package_mandate,
    persist_policy_package_mandate_profile,
    read_mandated_policy_package,
    read_policy_package,
    read_restricted_policy_package_choice,
)
from polisyos.runtime.quality.policy_package_work import PACKAGE_WORK_OPERATION, PACKAGE_WORK_UNIT
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design import FiniteProgramAxis, FiniteProgramBudget
from tests._helpers.candidate_mechanism_registry import build_candidate_mechanism_case
from tests._helpers.design_search_portfolio import (
    ACCESS,
    BURDEN,
    FLOOR,
    _compile_program,
    _decision,
    _measurement,
    _policy,
)
from tests._helpers.legal_action_applicability import (
    LEGAL_AS_OF,
    LEGAL_KNOWN_AT,
    build_legal_action_fixture,
)
from tests._helpers.policy_package import _PACKAGE_LEGAL_SCOPE, _action

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration


def test_seven_actions_require_profile_and_keep_real_selected_residue(tmp_path: Path) -> None:
    case = build_candidate_mechanism_case(
        tmp_path,
        incomes=(8.0, 16.0),
        additional_objectives=(
            {
                "objective_id": "burden",
                "description": "Limit burden.",
                "metric_id": BURDEN,
                "direction": "minimize",
            },
        ),
    )
    store = case.store
    baseline = read_temporal_policy_baseline(store, case.request.baseline_ref, trust=case.trust)
    world_ref = baseline.request.world_ref
    world = load_world_model_record(store, world_ref)
    views = world_model_artifact_views(world)
    model = ModelSpec.model_validate(load_core_json_artifact(store, views.model_spec_ref))
    ids = tuple("abcdefg")
    target = {"kind": "predicate", "field": "id", "operator": "==", "value": 0}
    policy = _policy(
        "seven_actions",
        *(_action(name, i, target, ".25" if name == "a" else ".01") for i, name in enumerate(ids)),
    )
    grammar_ref = case.persist_grammar(policy)
    registry_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            store,
            case.request.model_copy(update={"grammar_refs": (grammar_ref,)}),
            trust=case.trust,
        )
    )
    registry = read_candidate_mechanism_registry(store, registry_ref, trust=case.trust)
    assert len(registry.candidates) == 1
    candidate = registry.candidates[0]
    definitions = {
        metric: _measurement(store, metric, baseline.measurement_version)
        for metric in (ACCESS, BURDEN, FLOOR)
    }
    decision_ref = _decision(case, definitions, scenario_worlds=(world_ref,))
    binding = world.slot_binding("agents.income")
    assert binding is not None
    metrics = tuple(
        DesignSearchMetric(
            metric_id=metric,
            definition_ref=definitions[metric],
            slot_id="agents.income",
            slot_unit=binding.unit,
            population_ref="resident",
            population_positions=positions,
            threshold=threshold,
        )
        for metric, positions, threshold in (
            (ACCESS, (), 10.8),
            (BURDEN, (0,), 10.8),
            (FLOOR, (0,), 9.6),
        )
    )
    search_request = DesignSearchRequest(
        registry_ref=registry_ref,
        world_ref=world_ref,
        decision_ref=decision_ref,
        model_worlds={"controlled": world_ref},
        axes=(
            FiniteProgramAxis(metric_id=ACCESS, unit="ratio", direction="maximize"),
            FiniteProgramAxis(metric_id=BURDEN, unit="ratio", direction="minimize"),
        ),
        metrics=metrics,
        programs=(
            DesignSearchProgram(
                candidate_id=candidate.candidate_id,
                compile_reports={
                    "controlled": _compile_program(case, candidate.policy, views, model)
                },
            ),
        ),
        budget=FiniteProgramBudget(joint_trials=1, work_units=1),
    )
    search_ref = execute_design_search_portfolio(store, search_request, trust=case.trust)
    search = read_design_search_portfolio(store, search_ref, trust=case.trust)
    native = admit_execution_source(
        store, search.native_result_refs[candidate.candidate_id]["controlled"]
    )
    assert native.basis is not None
    targets = tuple(
        LegalActionTarget(
            step_id=identifier,
            policy_ref=native.basis.trinity_bundle_ref,
            requirement_id="notice_rule",
            scope=_PACKAGE_LEGAL_SCOPE,
        )
        for identifier in ids
    )
    legal = build_legal_action_fixture(store, tmp_path=tmp_path / "lex", targets=targets)
    capacity_ref = persist_policy_delivery_capacity(
        store,
        PolicyDeliveryCapacity(
            case_id=case.problem.design_problem_id,
            district="north",
            revision="seven-actions-capacity-r1",
            buckets=(
                DeliveryCapacityBucket(
                    start_on=date(2026, 7, 1),
                    until_on=date(2026, 8, 1),
                    channel="counter",
                    slots=100,
                    incumbent_slots=0,
                ),
            ),
        ),
    )
    base_trust = PolicyPackageTrust(search_trust=case.trust, legal_trust=legal.trust)
    request = PolicyPackageRequest(
        search_ref=search_ref,
        candidate_id=candidate.candidate_id,
        model_id="controlled",
        legal_refs=dict.fromkeys(ids, legal.ref),
        legal_scope=_PACKAGE_LEGAL_SCOPE,
        capacity_ref=capacity_ref,
        channel="counter",
        resource_metric_id=ACCESS,
        as_of=LEGAL_AS_OF,
        known_at=LEGAL_KNOWN_AT,
        removed_measures=("c", "d", "e", "f", "g"),
    )
    with pytest.raises(ValueError, match="package_extended_work_profile_required"):
        execute_policy_package(store, request, trust=base_trust)
    narrow = resolve_limit(
        operation=PACKAGE_WORK_OPERATION,
        unit=PACKAGE_WORK_UNIT,
        constraints={"executor": 37},
        profile_version="seven-actions-test.v1",
    )
    with pytest.raises(ValueError, match="package_extended_work_budget_exceeded"):
        execute_policy_package(
            store, request, trust=base_trust.model_copy(update={"package_work": narrow})
        )
    selected = resolve_limit(
        operation=PACKAGE_WORK_OPERATION,
        unit=PACKAGE_WORK_UNIT,
        constraints={"executor": 38},
        profile_version="seven-actions-test.v1",
    )
    direct_limits = CoreJsonReadLimits(
        max_bytes=8_000_000,
        max_depth=128,
        max_elements=1_000_000,
        max_manifest_bytes=256_000,
    )
    trust = base_trust.model_copy(
        update={"package_work": selected, "composition_direct_read_limits": direct_limits}
    )
    assert PolicyPackageTrust.model_validate_json(trust.model_dump_json()) == trust
    ref = execute_policy_package(store, request, trust=trust)
    result = read_policy_package(store, ref, trust=trust)
    assert result.rule_version == "local_selected_package.v3"
    assert result.full.measures == ids
    assert result.residual.measures == ("a", "b")
    assert len(result.pairs) == 21
    assert result.triple_interaction is None
    assert result.work_profile == selected
    assert result.higher_order_coverage == "not_established"
    assert result.full.composition_ref is not None and result.residual.composition_ref is not None
    selected_arms = (*result.singletons, *result.pairs)
    expected_measures = {
        tuple(sorted(selection)) for size in (1, 2) for selection in combinations(ids, size)
    }
    assert len(selected_arms) == 28
    assert {row.measures for row in selected_arms} == expected_measures
    expected_statuses = {}
    for row in selected_arms:
        numerator, denominator = row.measurement_counts[FLOOR]
        assert denominator > 0
        assert row.service_slots_used is not None and row.service_slots_used <= 100
        floor_satisfied = numerator * 2 >= denominator  # Fixture constraint is floor share >= 0.5.
        expected_status = "limited" if floor_satisfied else "blocked"
        expected_statuses[row.measures] = expected_status
        assert row.status == expected_status, (
            row.measures,
            row.status,
            (numerator, denominator),
            row.service_slots_used,
            row.reasons,
        )
        assert row.modeled_status == ("admissible" if floor_satisfied else "blocked")
    assert "blocked" in expected_statuses.values()
    assert "limited" in expected_statuses.values()
    for row in (result.full, result.residual):
        numerator, denominator = row.measurement_counts[FLOOR]
        assert denominator > 0
        assert row.service_slots_used is not None and row.service_slots_used <= 100
        floor_satisfied = numerator * 2 >= denominator
        expected_status = "limited" if floor_satisfied else "blocked"
        expected_statuses[row.measures] = expected_status
        assert row.status == expected_status, (
            row.measures,
            row.status,
            (numerator, denominator),
            row.reasons,
        )
        assert row.modeled_status == ("admissible" if floor_satisfied else "blocked")
    assert result.authority_guard_rule == "native_scope_guard.v1"
    assert result.full.composition_evidence is not None
    assert result.full.composition_evidence.selected_rows_status == "consumer_asserted"
    assert result.full.composition_evidence.interaction_coverage == "not_established"
    assert result.full.composition_evidence.dependent_source_reads == "not_established"
    assert result.full.composition_evidence.structural_gate == "valid"
    assert result.full.composition_evidence.certificate_verdict == "not_composable"
    assert "native_selected_rows_consumer_asserted" in result.full.reasons
    assert "native_causal_interaction_coverage_not_established" in result.full.reasons
    assert "native_composition_authority:not_composable" in result.full.reasons

    # Rebind a genuinely persisted receipt to a composition with an altered
    # observer mask. Even with valid CAS lineage, it cannot gain authority.
    full_ref = result.full.composition_ref
    payload = load_core_json_artifact(store, full_ref)
    assert payload["participants"][0]["selected_rows"] != [1]
    payload["participants"][0]["selected_rows"] = [1]
    manifest = store.get_manifest(full_ref)
    forged_composition = store.put_json(
        payload,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=manifest.inputs,
        ),
        return_selected_profile=True,
    )
    receipt = package_owner._Receipt.model_validate_json(
        json.dumps(load_core_json_artifact(store, ref), allow_nan=False)
    )
    forged_receipt = receipt.model_copy(
        update={
            "arms": tuple(
                arm.model_copy(update={"composition_ref": forged_composition})
                if arm.measures == ids
                else arm
                for arm in receipt.arms
            )
        }
    )
    receipt_manifest = store.get_manifest(ref)
    forged_ref = store.put_json(
        forged_receipt.model_dump(mode="json"),
        PutOptions(
            kind=receipt_manifest.kind,
            media_type=receipt_manifest.media_type,
            schema=receipt_manifest.artifact_schema,
            producer=receipt_manifest.producer,
            inputs=package_owner._inputs(forged_receipt),
        ),
        return_selected_profile=True,
    )
    spoofed = read_policy_package(store, forged_ref, trust=trust)
    assert spoofed.full.status == expected_statuses[result.full.measures]
    assert spoofed.full.modeled_status == result.full.modeled_status
    assert spoofed.full.service_slots_used == result.full.service_slots_used
    assert spoofed.full.composition_evidence == result.full.composition_evidence
    assert "native_selected_rows_consumer_asserted" in spoofed.full.reasons
    with pytest.raises(ValueError, match="package_extended_work_profile_mismatch"):
        read_policy_package(store, ref, trust=base_trust)
    choice_request = PolicyPackageChoiceRequest(search_ref=search_ref, package_refs=(ref,))
    with pytest.raises(ValueError, match="package_extended_work_profile_mismatch"):
        read_restricted_policy_package_choice(store, choice_request, trust=base_trust)
    choice = read_restricted_policy_package_choice(store, choice_request, trust=trust)
    assert choice.status == "abstain_research"
    assert choice.selected_candidate_id is None
    assert choice.missing_candidate_model_pairs == ()
    (choice_candidate,) = choice.candidates
    assert choice_candidate.status in {"limited", "contested"}
    (choice_model,) = choice_candidate.model_readings
    assert choice_model.package_ref == ref
    assert choice_model.work_profile == selected
    assert choice_model.higher_order_coverage == "not_established"
    assert choice_model.residual.status in {"limited", "contested"}
    incomplete_choice = read_restricted_policy_package_choice(
        store,
        choice_request.model_copy(update={"package_refs": ()}),
        trust=trust,
    )
    assert incomplete_choice.status == "abstain_research"
    assert incomplete_choice.selected_candidate_id is None
    assert incomplete_choice.missing_candidate_model_pairs == (
        f"{candidate.candidate_id}@controlled:package_readback_missing",
    )

    # Signed mandate material reads the same exact v3 package under the executor profile.
    now = datetime.now(UTC).replace(microsecond=0)
    until = now.date() + timedelta(days=30)
    registrar, first, second = KeyPair.generate(), KeyPair.generate(), KeyPair.generate()
    mandate_profile = PackageMandateProfile(
        profile_id="seven-measure-mandate-test",
        appointments=(
            PackageMandateSigner(
                party_id="party-a",
                signer_identity="party-a-signer",
                public_key_pem=first.public_pem().decode("ascii"),
                scope=request.legal_scope,
                measures=("a", "c", "e", "g"),
                valid_from=now.date(),
                valid_until=until,
                max_service_slots=100,
            ),
            PackageMandateSigner(
                party_id="party-b",
                signer_identity="party-b-signer",
                public_key_pem=second.public_pem().decode("ascii"),
                scope=request.legal_scope,
                measures=("b", "d", "f"),
                valid_from=now.date(),
                valid_until=until,
                max_service_slots=100,
            ),
        ),
    )
    mandate_profile_ref = persist_policy_package_mandate_profile(store, mandate_profile)
    store.sign_artifact(
        mandate_profile_ref,
        Ed25519Signer(registrar.private_key),
        signer_identity="seven-measure-registrar",
    )
    mandate_trust = PolicyPackageTrust.model_validate(
        {
            **trust.model_dump(mode="python"),
            "mandate_profile_ref": mandate_profile_ref,
            "mandate_profile_identity": "seven-measure-registrar",
            "mandate_profile_public_key_pem": registrar.public_pem().decode("ascii"),
        }
    )
    grant_a_ref = persist_policy_package_mandate(
        store,
        PolicyPackageMandate(
            record_type="grant",
            mandate_id="seven-measure-grant-a",
            party_id="party-a",
            package_ref=ref,
            policy_ref=result.policy_ref,
            scope=request.legal_scope,
            measures=("a", "c", "e", "g"),
            valid_from=now.date(),
            valid_until=until,
            max_service_slots=100,
            basis_refs=(legal.ref,),
            issued_at=now,
            effective_from=now.date(),
        ),
    )
    store.sign_artifact(
        grant_a_ref, Ed25519Signer(first.private_key), signer_identity="party-a-signer"
    )
    grant_b_ref = persist_policy_package_mandate(
        store,
        PolicyPackageMandate(
            record_type="grant",
            mandate_id="seven-measure-grant-b",
            party_id="party-b",
            package_ref=ref,
            policy_ref=result.policy_ref,
            scope=request.legal_scope,
            measures=("b", "d", "f"),
            valid_from=now.date(),
            valid_until=until,
            max_service_slots=100,
            basis_refs=(legal.ref,),
            issued_at=now,
            effective_from=now.date(),
        ),
    )
    store.sign_artifact(
        grant_b_ref, Ed25519Signer(second.private_key), signer_identity="party-b-signer"
    )
    mandate_request = PolicyPackageMandateRequest(
        source_package_ref=ref, mandate_refs=(grant_a_ref,), evaluated_at=now
    )
    missing_work_trust = mandate_trust.model_copy(update={"package_work": None})
    with pytest.raises(ValueError, match="package_extended_work_profile_mismatch"):
        persist_mandated_policy_package(store, mandate_request, trust=missing_work_trust)
    first_mandated_ref = persist_mandated_policy_package(
        store, mandate_request, trust=mandate_trust
    )
    first_mandated = read_mandated_policy_package(store, first_mandated_ref, trust=mandate_trust)
    assert first_mandated.package == result
    assert first_mandated.package.work_profile == selected
    assert first_mandated.mandate_review.parties[0].status == "active"
    assert first_mandated.mandate_review.joint_status == "limited"
    assert first_mandated.mandate_review.joint_service_slots is None
    wrong_profile = resolve_limit(
        operation=PACKAGE_WORK_OPERATION,
        unit=PACKAGE_WORK_UNIT,
        constraints={"executor": 39},
        profile_version="seven-actions-test.other-profile",
    )
    with pytest.raises(ValueError, match="package_extended_work_profile_mismatch"):
        read_mandated_policy_package(
            store,
            first_mandated_ref,
            trust=mandate_trust.model_copy(update={"package_work": wrong_profile}),
        )
    appended_ref = persist_mandated_policy_package(
        store,
        PolicyPackageMandateRequest(
            source_package_ref=first_mandated_ref,
            mandate_refs=(grant_b_ref,),
            evaluated_at=now + timedelta(seconds=1),
        ),
        trust=mandate_trust,
    )
    appended = read_mandated_policy_package(store, appended_ref, trust=mandate_trust)
    assert appended.package.work_profile == selected
    assert {party.party_id for party in appended.mandate_review.parties} == {"party-a", "party-b"}
    assert {party.status for party in appended.mandate_review.parties} == {"active"}
    assert appended.mandate_review.joint_status == "limited"
    assert appended.mandate_review.joint_stage == ()
    assert appended.mandate_review.joint_service_slots is None
    assert "native_arm_party_capacity_prefix_not_established" in appended.mandate_review.reasons

    forged = package_owner._MandatedReceipt(
        source_package_ref=ref,
        mandate_profile_ref=mandate_profile_ref,
        mandate_refs=(grant_a_ref, grant_b_ref),
        evaluated_at=now,
    )
    forged_ref = store.put_json(
        forged.model_dump(mode="json"),
        PutOptions(
            kind=forged.ARTIFACT_KIND,
            media_type=forged.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=forged.ARTIFACT_SCHEMA_NAME, version="1.0"),
            producer=package_owner._PRODUCER,
            inputs=package_owner._mandated_inputs(forged),
        ),
        return_selected_profile=True,
    )
    forged_read = read_mandated_policy_package(store, forged_ref, trust=mandate_trust)
    assert forged_read.package.work_profile == selected
    assert forged_read.mandate_review.joint_status == "limited"
    assert forged_read.mandate_review.joint_stage == ()
    assert forged_read.mandate_review.joint_service_slots is None
